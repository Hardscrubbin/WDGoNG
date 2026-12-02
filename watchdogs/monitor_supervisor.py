"""Multi-card monitor SUPERVISOR - a separate root process that owns the host
Wi-Fi cards for the duration of a passive multi-card session.

Why a separate process: the game changes the player's network state (interface
types, NetworkManager), so the clean-up must survive the game dying. The game
talks to this process over stdin/stdout (one JSON object per line). When stdin
closes (the game exited or was killed), or on SIGTERM/SIGINT/SIGHUP, every card
is put back exactly as it was found and the process exits.

For ALL cards of a session, before the first change (in phy order):
  * a system-wide flock on /run/watchdogs-ng/radio/<phy>.lock (the same lock
    every other game function takes before touching that radio). Every tool
    the supervisor runs INHERITS that lock, so a recovery can never start while
    a command of a dead supervisor still runs;
  * no unfinished restore journal for that card;
  * the channel list re-checked against what the kernel reports now;
  * a preflight: the card must be an idle dedicated card - no address, route,
    connection, bridge/bond, access point, no NetworkManager activation, and no
    standalone wpa_supplicant/hostapd/iwd on it. A state that cannot be read is
    a refusal.
Then per card: a snapshot of every interface of that phy (every field must be
readable), a journal written atomically BEFORE each step ("intent") and after
it ("done"), NetworkManager autoconnect switched off first and the preflight
repeated after NetworkManager let go of the card. A crash at any point is undone
by recover_orphans() on the next game start (or `--recover`, e.g. from a
systemd ExecStopPost=).

Restoring runs in two recorded phases: first the radio itself (interface types,
our monitor interface, UP/DOWN), then - only when that is verified - the hand-
back to NetworkManager. A repeated restore after the hand-back never touches the
link layer again, so it cannot cut a connection NetworkManager made meanwhile.

M2 scope: cards go to monitor mode and hop the planned channels (tuning only).
Nothing is received or transmitted - no capture socket exists in M2.

The game starts it as root with a trusted bootstrap (see monitor_cards.py).
"""
import errno
import fcntl
import json
import os
import queue
import re
import signal
import stat
import subprocess
import sys
import threading
import time

from watchdogs import monitor_recv

RUN_DIR = "/run/watchdogs-ng/radio"
PIPE_BUF = 4096                                # atomic pipe write size on Linux (POSIX min: 512)
IMPORTANT_WAIT_S = 3.0                         # how long a control line waits for a slow game
MIDLINE_WAIT_S = 3.0                           # ...and a line already half written
OBS_PENDING_MAX = 256                          # observation items waiting per card
JOURNAL_VERSION = 4
VIF_PREFIX = "wdgm"                   # our monitor interfaces: wdgm + 4 random hex
# driver -> how monitor mode is entered. Unknown/other drivers change the type of
# the card's own interface (creates nothing, needs no interface combinations).
PROFILE_BY_DRIVER = {"mt7921u": "vif"}
TUNE_TIMEOUT_S = 3.0
MAX_TUNE_TIMEOUTS = 3
MAX_EBUSY = 5                         # in a row: the card is stuck
ISOLATE_MIN_S = 6.0                   # no successful tune for this long = the card is gone
NM_SETTLE_S = 5.0
NM_QUIET_S = 1.0                      # after autoconnect off, before re-checking the card
WATCH_EVERY_S = 2.0
# NetworkManager device states (nm-dbus-types): only these mean "idle"
NM_IDLE = {10, 20, 30}                # unmanaged, unavailable, disconnected
TRUSTED_BIN = ("/usr/sbin", "/usr/bin", "/sbin", "/bin")
TOOL_KILL_GRACE_S = 3.0               # our own deadline past timeout(1)'s TERM + 1 s KILL
UNPLUG_SETTLE_S = 1.5                 # a failed restore: does the phy vanish (USB unplug)?
RECOVER_BUSY_WAIT_S = 10.0           # --recover: a dead supervisor's last tool ends <= 5 s + 1 s KILL
# processes that manage Wi-Fi cards on their own (not through NetworkManager)
FOREIGN_MANAGERS = ("iwd", "connmand", "wicd")
_CHAN_RE = re.compile(r"\*\s*([\d.]+)\s*MHz\s*\[(\d+)\]\s*(?:\(([^)]*dBm[^)]*)\))?(.*)$")


# --------------------------------------------------------------------------- #
# system access - everything that touches the OS goes through one object, so the
# whole supervisor can be exercised against a fake machine in tests
# --------------------------------------------------------------------------- #
class Sys:
    """Real system. run() never raises: (rc, stdout, stderr); rc 127 = tool not
    found, 124 = timeout. Tools come ONLY from the trusted system dirs. The
    lock fds bound to the calling thread are inherited by the tool."""

    def __init__(self):
        self._tl = threading.local()

    def bind(self, fds) -> None:
        """Every tool this thread runs from now on keeps `fds` (our flocks) open."""
        self._tl.fds = tuple(fd for fd in fds if fd is not None)

    def _resolve(self, tool: str) -> str:
        for d in TRUSTED_BIN:
            p = os.path.join(d, tool)
            if os.access(p, os.X_OK):
                return p
        return ""

    def run(self, argv, timeout=5.0):
        exe = self._resolve(argv[0])
        if not exe:
            return 127, "", "%s: not found" % argv[0]
        env = {"PATH": ":".join(TRUSTED_BIN), "LC_ALL": "C", "LANG": "C"}
        cmd, wall = [exe] + list(argv[1:]), timeout
        # The tool inherits our flocks. If THIS process is SIGKILLed, nobody would
        # end the tool any more (busctl waits up to 25 s, nmcli has no limit) and the
        # card would stay locked = a recovery sees "busy". coreutils timeout(1) bounds
        # it on its own: TERM at `timeout`, KILL one second later.
        guard = self._resolve("timeout")
        if guard:
            cmd = [guard, "-k", "1", "%g" % timeout] + cmd
            wall = timeout + TOOL_KILL_GRACE_S      # timeout(1) is normally the one that fires
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=wall, env=env, stdin=subprocess.DEVNULL,
                               pass_fds=getattr(self._tl, "fds", ()))
        except subprocess.TimeoutExpired:
            return 124, "", "timeout"
        except OSError as e:
            return 126, "", str(e)
        if guard and r.returncode in (124, 128 + signal.SIGKILL):
            return 124, "", "timeout"           # timeout(1): TERM worked / KILL was needed
        if guard and r.returncode == 125:
            return 126, "", "timeout(1) failed: %s" % r.stderr.strip()[:60]
        return r.returncode, r.stdout, r.stderr

    def read(self, path: str):
        """File text, or None when it cannot be read (absent / error)."""
        try:
            with open(path) as f:
                return f.read()
        except OSError:
            return None

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def listdir(self, path: str) -> list:
        try:
            return sorted(os.listdir(path))
        except OSError:
            return []

    def realpath(self, path: str) -> str:
        """Resolved symlink target, '' when it does not exist."""
        return os.path.realpath(path) if os.path.exists(path) else ""

    def proc_cmdlines(self) -> list:
        """[(pid, [argv...])] of every process. Raises ReadError when that cannot be
        decided (no /proc listing, an unreadable or over-long command line) - the
        caller then counts the card as in use (fail closed)."""
        out = []
        try:
            pids = sorted(os.listdir("/proc"))
        except OSError as e:
            raise ReadError("cannot list processes (%s)" % (e.strerror or e))
        for d in pids:
            if not d.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % d, "rb") as f:
                    raw = f.read(4 << 20)
            except (FileNotFoundError, ProcessLookupError):
                continue                         # it ended meanwhile: nothing to decide
            except OSError as e:
                raise ReadError("cannot read process %s (%s)" % (d, e.strerror or e))
            if len(raw) >= 4 << 20:
                raise ReadError("process %s has a command line too long to check" % d)
            raw = raw.decode("utf-8", "replace")
            if raw:
                out.append((int(d), [a for a in raw.split("\0") if a]))
        return out

    def proc_stat(self, pid: int) -> tuple:
        """('ok', text) | ('gone', '') when the process CERTAINLY does not exist |
        ('unknown', '') on any other error (EACCES, EIO ...)."""
        try:
            with open("/proc/%d/stat" % pid) as f:
                return "ok", f.read()
        except (FileNotFoundError, ProcessLookupError):
            return "gone", ""
        except (OSError, ValueError):
            return "unknown", ""

    def proc_uid(self, pid: int) -> int:
        """Owner of a process, -1 when unknown."""
        try:
            return os.stat("/proc/%d" % pid).st_uid
        except OSError:
            return -1

    def read_conf(self, path: str, limit: int = 65536):
        """A small REGULAR file's text (never a FIFO / device / symlink, never more
        than `limit` bytes), None otherwise - for config paths other processes name."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_NOCTTY", 0))
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                return None
            return os.read(fd, limit).decode("utf-8", "replace")
        except OSError:
            return None
        finally:
            os.close(fd)

    def sleep(self, s: float) -> None:
        time.sleep(s)

    # -- changes addressed by kernel INDEX (netlink): no name can redirect them --
    def _nl(self):
        """One netlink client per thread: a card waiting for the kernel never
        holds up another card."""
        if getattr(self._tl, "nl", None) is None:
            from watchdogs.netlink import Netlink
            self._tl.nl = Netlink(timeout=TUNE_TIMEOUT_S)
        return self._tl.nl

    def wifi_ifaces(self) -> list:
        return self._nl().interfaces()

    def rx_socket(self, ifindex: int):
        """M3: the filtered receive socket of a monitor interface (by index)."""
        return monitor_recv.RxSocket(ifindex)

    def rx_clock(self):
        return monitor_recv.ClockWatch()

    def rx_harden(self) -> str:
        return monitor_recv.harden()

    def link_set(self, ifindex: int, up: bool) -> None:
        self._nl().set_up(ifindex, up)

    def nl_new_monitor(self, wiphy_index: int, name: str) -> int:
        return self._nl().new_monitor(wiphy_index, name)

    def nl_del(self, ifindex: int) -> None:
        self._nl().del_iface(ifindex)

    def nl_set_type(self, ifindex: int, iftype: str) -> None:
        self._nl().set_type(ifindex, iftype)

    def nl_set_freq(self, ifindex: int, mhz: int) -> None:
        self._nl().set_freq(ifindex, mhz)

    # -- NetworkManager over D-Bus, addressed to ONE running instance: its unique
    #    bus name. A restarted NetworkManager has another one (and may number its
    #    device objects differently), so a call meant for the old one fails.
    def nm_owner(self):
        """Unique bus name of the running NetworkManager, or None if none runs."""
        rc, out, err = self.run(["busctl", "--json=short", "call", "org.freedesktop.DBus",
                                 "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner",
                                 "s", "org.freedesktop.NetworkManager"])
        if rc != 0:
            if rc == 127 or "NameHasNoOwner" in err or "not activatable" in err or "No such name" in err \
                    or "does not have an owner" in err or "Could not get owner" in err:
                return None
            raise OSError(errno.EIO, "D-Bus query failed: %s" % err.strip()[:60])
        try:
            return json.loads(out)["data"][0]
        except (ValueError, KeyError, IndexError):
            raise OSError(errno.EIO, "D-Bus reply unreadable")

    def nm_device(self, iface: str, dest: str):
        """Object path of the device now called `iface` in NM instance `dest`;
        '' when it does not know it. Raises OSError otherwise."""
        rc, out, err = self.run(["busctl", "--json=short", "call", dest,
                                 "/org/freedesktop/NetworkManager", "org.freedesktop.NetworkManager",
                                 "GetDeviceByIpIface", "s", iface])
        if rc != 0:
            if "UnknownDevice" in err or "No device found" in err:
                return ""
            raise OSError(errno.EIO, "NetworkManager lookup failed: %s" % err.strip()[:60])
        try:
            return json.loads(out)["data"][0]
        except (ValueError, KeyError, IndexError):
            raise OSError(errno.EIO, "NetworkManager reply unreadable")

    def nm_props(self, path: str, dest: str) -> dict:
        out = {}
        for prop in ("Interface", "Path", "Udi", "Managed", "Autoconnect"):
            rc, o, err = self.run(["busctl", "--json=short", "get-property", dest,
                                   path, "org.freedesktop.NetworkManager.Device", prop])
            if rc != 0:
                raise OSError(errno.EIO, "NetworkManager property %s unreadable" % prop)
            try:
                out[prop] = json.loads(o)["data"]
            except (ValueError, KeyError):
                raise OSError(errno.EIO, "NetworkManager property %s unreadable" % prop)
        return out

    def nm_set(self, path: str, prop: str, value: bool, dest: str) -> None:
        rc, _o, err = self.run(["busctl", "set-property", dest, path,
                                "org.freedesktop.NetworkManager.Device", prop, "b",
                                "true" if value else "false"])
        if rc != 0:
            raise OSError(errno.EIO, "NetworkManager refused %s: %s" % (prop, err.strip()[:60]))


def _txt(s: Sys, path: str) -> str:
    v = s.read(path)
    return v.strip() if v else ""


def boot_id(s: Sys) -> str:
    return _txt(s, "/proc/sys/kernel/random/boot_id")


def proc_start(s: Sys, pid: int) -> str:
    """Process start time (clock ticks since boot) - with the pid it identifies a
    process; a recycled pid has a different start time."""
    raw = s.read("/proc/%d/stat" % pid) or ""
    if ")" not in raw:
        return ""
    fields = raw.rsplit(")", 1)[1].split()
    return fields[19] if len(fields) > 19 else ""


# --------------------------------------------------------------------------- #
# reading the card state
# --------------------------------------------------------------------------- #
class ReadError(Exception):
    """A state read failed - never taken as 'nothing there'."""


def phy_mac(s: Sys, phy: str) -> str:
    return _txt(s, "/sys/class/ieee80211/%s/macaddress" % phy).lower()


def phy_exists(s: Sys, phy: str) -> bool:
    return s.exists("/sys/class/ieee80211/%s" % phy)


def phy_index(s: Sys, phy: str) -> str:
    return _txt(s, "/sys/class/ieee80211/%s/index" % phy)


def iface_phy(s: Sys, iface: str) -> str:
    return _txt(s, "/sys/class/net/%s/phy80211/name" % iface)


def phy_ifaces(s: Sys, phy: str) -> list:
    """Every netdev of `phy` (base + any added vif)."""
    return [n for n in s.listdir("/sys/class/net") if iface_phy(s, n) == phy]


def iface_up(s: Sys, iface: str):
    """Administrative UP (IFF_UP): True / False, or None when unreadable."""
    try:
        return bool(int(_txt(s, "/sys/class/net/%s/flags" % iface), 16) & 0x1)
    except ValueError:
        return None


def iface_ifindex(s: Sys, iface: str) -> int:
    try:
        return int(_txt(s, "/sys/class/net/%s/ifindex" % iface))
    except ValueError:
        return 0


def iface_type(s: Sys, iface: str) -> str:
    rc, out, _e = s.run(["iw", "dev", iface, "info"])
    m = re.search(r"^\s*type\s+(\S+)", out, re.M) if rc == 0 else None
    return m.group(1).lower() if m else ""


def ident(s: Sys, phy: str, name: str, ifindex: int) -> str:
    """Is `name` still the very interface we recorded?
    'same' | 'gone' (no such interface) | 'other' (a different one now has that
    name) | 'unknown' (cannot be read: NOT proof of anything)."""
    if not name:
        return "gone"
    if not s.exists("/sys/class/net/" + name):
        return "gone"
    p = s.read("/sys/class/net/%s/phy80211/name" % name)
    if p is None:
        return "unknown"
    if p.strip() != phy:
        return "other"
    if ifindex:
        i = iface_ifindex(s, name)
        if not i:
            return "unknown"
        if i != ifindex:
            return "other"
    return "same"


def locate(s: Sys, phy: str, name: str, ifindex: int):
    """(status, current_name): like ident(), but an interface renamed meanwhile
    (same phy + ifindex, other name) is found again: ('same', new_name)."""
    who = ident(s, phy, name, ifindex)
    if who == "same" or not ifindex:
        return who, name
    for n in s.listdir("/sys/class/net"):      # also when the old name reads 'unknown'
        if n != name and iface_phy(s, n) == phy and iface_ifindex(s, n) == ifindex:
            return "same", n
    return who, name


def foreign_ll6(s: Sys, iface: str) -> str:
    """Any link-local IPv6 address on the interface, or ''. A DOWN removes it, and
    an UP of a station that is not connected does NOT bring it back (the kernel
    makes it only once the link has a carrier, i.e. on the next connection) - so
    the game could not hand the card back as it was: such a card is refused."""
    for a in _ip_json(s, ["address", "show", "dev", iface]):
        for ai in a.get("addr_info", []):
            if ai.get("family") == "inet6" and ai.get("scope") == "link":
                return str(ai.get("local", "?"))
    return ""


def phy_wdevs(s: Sys, phy: str) -> list:
    """Every wireless device of the phy from `iw dev`, including ones WITHOUT a
    netdev (e.g. a P2P-device). [{name ('' if none), type}]. Raises ReadError."""
    idx = phy_index(s, phy)
    rc, out, err = s.run(["iw", "dev"])
    if rc != 0 or not idx:
        raise ReadError("could not list wireless devices (%s)" % (err or "no phy index").strip()[:60])
    res, cur_phy, cur = [], None, None
    for ln in out.splitlines():
        m = re.match(r"^phy#(\d+)", ln)
        if m:
            cur_phy, cur = m.group(1), None
            continue
        t = ln.strip()
        if t.startswith("Interface ") or t.startswith("Unnamed"):
            cur = {"name": t.split(None, 1)[1] if t.startswith("Interface ") else "", "type": ""}
            if cur_phy == idx:
                res.append(cur)
            continue
        if cur is not None and t.startswith("type "):
            cur["type"] = t.split(None, 1)[1].strip().lower()
    return res


def _yesno(v: str, what: str) -> bool:
    v = (v or "").strip().lower()
    if v not in ("yes", "no"):
        raise ReadError("NetworkManager %s unreadable" % what)
    return v == "yes"


def nm_info(s: Sys, iface: str) -> dict:
    """NetworkManager's view of a device:
    {nm: 'none'|'unknown'|'ok', managed, autoconnect, state, connection}.
    'none' = NetworkManager not installed / not running (nothing manages it),
    'unknown' = NM runs but does not know the device. Raises ReadError otherwise."""
    rc, out, err = s.run(["nmcli", "-t", "-f",
                          "GENERAL.STATE,GENERAL.NM-MANAGED,GENERAL.AUTOCONNECT,GENERAL.CONNECTION",
                          "device", "show", iface])
    if rc == 127 or (rc == 8 and "not running" in (err + out).lower()):
        return {"nm": "none", "managed": False, "autoconnect": False, "state": 0, "connection": ""}
    if rc == 10:
        return {"nm": "unknown", "managed": False, "autoconnect": False, "state": 0, "connection": ""}
    if rc != 0:
        raise ReadError("NetworkManager query failed: %s" % (err or out).strip()[:80])
    f = {}
    for ln in out.splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            f[k.strip()] = v.strip()
    try:
        state = int(re.match(r"\s*(\d+)", f.get("GENERAL.STATE", "")).group(1))
    except (AttributeError, ValueError):
        raise ReadError("NetworkManager state unreadable for %s" % iface)
    conn = f.get("GENERAL.CONNECTION", "")
    return {"nm": "ok", "state": state,
            "managed": _yesno(f.get("GENERAL.NM-MANAGED"), "managed flag"),
            "autoconnect": _yesno(f.get("GENERAL.AUTOCONNECT"), "autoconnect flag"),
            "connection": "" if conn in ("", "--") else conn}


def _ip_json(s: Sys, argv):
    rc, out, err = s.run(["ip", "-j"] + argv)
    if rc != 0:
        raise ReadError("ip %s failed: %s" % (" ".join(argv[:2]), (err or "").strip()[:60]))
    try:
        return json.loads(out or "[]")
    except ValueError:
        raise ReadError("ip %s: unreadable output" % " ".join(argv[:2]))


def iface_in_use(s: Sys, iface: str, ll_route_ok: bool = True) -> str:
    """Why `iface` carries traffic of its own ('' = idle). Raises ReadError."""
    if s.exists("/sys/class/net/%s/master" % iface):
        return "%s is part of a bridge/bond" % iface
    for a in _ip_json(s, ["address", "show", "dev", iface]):
        for ai in a.get("addr_info", []):
            if ai.get("family") == "inet" or (ai.get("family") == "inet6" and ai.get("scope") != "link"):
                return "%s has an IP address (in use)" % iface
    routes = []
    for fam in ("-4", "-6"):
        routes += _ip_json(s, [fam, "route", "show", "table", "all"])
    nh = None
    if any("nhid" in r for r in routes):          # nexthop objects: resolve them (fail closed)
        nh = {}
        objs = _ip_json(s, ["nexthop", "show"])
        by_id = {n.get("id"): n for n in objs}
        for n in objs:
            devs = {n.get("dev", "")}
            for g in n.get("group", []):          # a group: the devices of its members
                devs.add(by_id.get(g.get("id"), {}).get("dev", ""))
            nh[n.get("id")] = devs
    for r in routes:
        if r.get("type", "unicast") != "unicast":
            continue                              # local / broadcast / multicast entries
        if ll_route_ok and r.get("dst") == "fe80::/64" and r.get("protocol") == "kernel" and r.get("metric", 256) == 256 \
                and r.get("table", "main") == "main" and set(r.get("flags") or []) <= {"linkdown"} \
                and r.get("pref", "medium") == "medium" \
                and set(r) <= {"dst", "dev", "protocol", "metric", "flags", "pref", "table", "type"}:
            continue                              # EXACTLY the kernel's own link-local route (no mtu/metrics/...)
        devs = {r.get("dev", "")} | {h.get("dev", "") for h in r.get("nexthops", [])}
        if "nhid" in r:
            if r["nhid"] not in nh:
                raise ReadError("route nexthop %s unknown" % r["nhid"])
            devs |= nh[r["nhid"]]
        if iface in devs:
            if r.get("dst") == "fe80::/64" and r.get("protocol") == "kernel":
                return "%s still has an IPv6 link-local route the game could not put back" % iface
            return "%s has a network route (in use)" % iface
    rc, out, _e = s.run(["iw", "dev", iface, "link"])
    if rc != 0:
        raise ReadError("could not read the link state of %s" % iface)
    if "Connected to" in out:
        return "%s is connected to a network" % iface
    return ""


def _daemon_on(s: Sys, iface: str) -> str:
    """A process that manages `iface` outside NetworkManager, or ''."""
    for pid, argv in s.proc_cmdlines():
        prog = os.path.basename(argv[0]) if argv else ""
        if prog in FOREIGN_MANAGERS:
            return prog
        if prog not in ("wpa_supplicant", "hostapd"):
            continue
        for i, a in enumerate(argv):
            if a == "-i" + iface or (a == "-i" and i + 1 < len(argv) and argv[i + 1] == iface):
                return prog
        if prog != "hostapd":
            continue
        # hostapd's configuration files are its positional arguments (any name). Only
        # a ROOT hostapd's config is read, only as a small regular file at an
        # absolute path; whatever cannot be decided counts as "in use" (fail closed)
        confs, nxt = [], None
        for a in argv[1:]:
            if nxt is not None:                  # the value of the previous option
                if nxt == "-b":
                    confs.append(a.split(":", 1)[1] if ":" in a else "")   # -b phy:config
                elif nxt == "-i" and iface in a.split(","):
                    return prog                  # -i wlan0,wlan1 overrides the config's interfaces
                nxt = None
                continue
            if a.startswith("-") and len(a) >= 2 and not a.startswith("--"):
                # getopt style: flags may be grouped (-Bd), a value option takes the
                # rest of this argument (-bphy0:/x.conf) or the next one (-b phy0:/x)
                for k, ch in enumerate(a[1:], 1):
                    opt = "-" + ch
                    if opt in _HOSTAPD_VALUE_OPTS:
                        rest = a[k + 1:]
                        if rest:
                            if opt == "-b":
                                confs.append(rest.split(":", 1)[1] if ":" in rest else "")
                            elif opt == "-i" and iface in rest.split(","):
                                return prog
                        else:
                            nxt = opt
                        break
                continue
            confs.append(a)                      # a positional = a configuration file
        if nxt == "-b":
            confs.append("")                     # -b without its value: undecidable -> in use
        for a in confs:
            conf = (s.read_conf(a) if a and os.path.isabs(a) and s.proc_uid(pid) == 0 else None)
            if conf is None:
                return "%s (config %s not readable)" % (prog, os.path.basename(a))
            if re.search(r"^\s*(interface|bridge|bss)\s*=\s*%s\s*$" % re.escape(iface), conf, re.M):
                return prog
    return ""


# hostapd options that take a value (the value is not a config file)
_HOSTAPD_VALUE_OPTS = {"-P", "-f", "-e", "-g", "-G", "-i", "-b", "-u", "-r", "-z"}


def _rfkill_blocked(s: Sys, phy: str) -> bool:
    base = "/sys/class/ieee80211/%s" % phy
    for d in s.listdir(base):
        if d.startswith("rfkill"):
            if _txt(s, "%s/%s/soft" % (base, d)) == "1" or _txt(s, "%s/%s/hard" % (base, d)) == "1":
                return True
    return False


def _phy_info(s: Sys, phy: str) -> str:
    rc, out, _e = s.run(["iw", "phy", phy, "info"])
    if rc != 0:
        raise ReadError("could not read %s capabilities" % phy)
    return out


def _phy_has_monitor(info: str) -> bool:
    m = re.search(r"Supported interface modes:\n((?:\s+\* .*\n?)+)", info)
    return bool(m and re.search(r"\*\s+monitor\b", m.group(1)))


def tunable_now(info: str) -> set:
    """Integer MHz the kernel offers RIGHT NOW for a passive 20 MHz monitor: listed,
    not disabled, 20 MHz allowed. Radar (DFS) / no-IR / passive-scan channels are
    kept: the monitor only receives, and the kernel lets a monitor tune them."""
    ok = set()
    for ln in info.splitlines():
        m = _CHAN_RE.search(ln)
        if not m:
            continue
        rest = ((m.group(3) or "") + " " + (m.group(4) or "")).lower()
        if any(f in rest for f in ("disabled", "no 20mhz")):
            continue
        try:
            ok.add(int(round(float(m.group(1)))))
        except ValueError:
            pass
    return ok


def _ll_hint(why: str, iface: str, nm_owned: bool) -> str:
    """What the player can do about a leftover of the card's last connection."""
    if "link-local" not in why and "route" not in why:
        return why
    return why + (" - disconnect it first (nmcli device disconnect %s)" % iface if nm_owned
                  else " - bring it down first (ip link set %s down)" % iface)


def preflight(s: Sys, card: dict, nm_released=()) -> str:
    """'' when the card may be taken, else the human reason it may not. Any state
    that cannot be read is a refusal. `nm_released` = interfaces we already took
    from NetworkManager (they are expected to show as unmanaged)."""
    phy = card.get("phy", "")
    try:
        if not phy or not phy_exists(s, phy):
            return "card is gone (unplugged?)"
        mac = phy_mac(s, phy)
        if not mac:
            return "card identity unreadable"
        if card.get("mac") and mac != card["mac"].lower():
            return "a different card now sits on %s (re-plugged?) - re-detect" % phy
        if _rfkill_blocked(s, phy):
            return "blocked by rfkill"
        if not _phy_has_monitor(_phy_info(s, phy)):
            return "driver offers no monitor mode"
        wdevs = phy_wdevs(s, phy)
        if not wdevs:
            return "no interface on the card"
        for w in wdevs:
            if not w["name"]:
                return "the card has a %s device (in use by something else)" % (w["type"] or "hidden")
            if w["type"] not in ("managed", "station"):
                return "%s is in %s mode (in use by something else)" % (w["name"], w["type"] or "unknown")
        for w in wdevs:
            i = w["name"]
            nm = nm_info(s, i)
            nm_owned = (nm["nm"] == "ok" and nm["managed"]) or i in nm_released
            why = iface_in_use(s, i, ll_route_ok=nm_owned)
            if why:
                return _ll_hint(why, i, nm_owned)
            d = _daemon_on(s, i)
            if d:
                return "%s is managed by %s" % (i, d)
            ll = foreign_ll6(s, i)
            if ll:
                return _ll_hint("%s still has an IPv6 link-local address (%s) the game could not put back"
                                % (i, ll), i, nm_owned)
            nm = nm_info(s, i)               # fresh, after the slow ip/iw/proc checks
            if ((nm["nm"] == "ok" and nm["managed"]) or i in nm_released) != nm_owned:
                return "NetworkManager changed its hold on %s - try again" % i
            if nm["nm"] == "ok" and nm["managed"]:
                if i in nm_released:
                    return "NetworkManager took %s back" % i
                if iface_up(s, i) is not True:
                    return ("%s is down while NetworkManager manages it - if a test just ended, try "
                            "again in a moment; else bring it up" % i)
                if nm["state"] not in NM_IDLE:
                    return "NetworkManager is using %s (state %d)" % (i, nm["state"])
                if nm["connection"]:
                    return "NetworkManager has %s on %s" % (nm["connection"][:24], i)
    except ReadError as e:
        return str(e)
    return ""


def snapshot(s: Sys, card: dict) -> dict:
    """The state to restore. Every field must be readable (ReadError otherwise):
    without a full snapshot nothing may be changed."""
    phy = card["phy"]
    vifs = []
    for i in phy_ifaces(s, phy):
        nm = nm_info(s, i)
        v = {"name": i, "ifindex": iface_ifindex(s, i), "type": iface_type(s, i),
             "up": iface_up(s, i), "addr": _txt(s, "/sys/class/net/%s/address" % i),
             "nm_managed": nm["nm"] == "ok" and nm["managed"],
             "nm_autoconnect": nm["autoconnect"], "usb_if": usb_if(s, i)}
        if not v["ifindex"] or not v["type"] or v["up"] is None:
            raise ReadError("state of %s unreadable" % i)
        vifs.append(v)
    snap = {"phy": phy, "mac": phy_mac(s, phy), "index": phy_index(s, phy),
            "driver": card.get("driver", ""), "usb_port": card.get("usb_port", ""), "vifs": vifs}
    if not snap["mac"] or not snap["index"] or not vifs:
        raise ReadError("identity of %s unreadable" % phy)
    return snap


# --------------------------------------------------------------------------- #
# journal + locks
# --------------------------------------------------------------------------- #
def ensure_run_dir(run_dir: str = RUN_DIR) -> None:
    """Create the radio state directory (0700) and make sure it can be trusted:
    raises OSError when it (or its parent) is a symlink, belongs to someone else
    or can be written by others."""
    parent = os.path.dirname(run_dir.rstrip("/"))
    os.makedirs(parent, mode=0o755, exist_ok=True)
    _check_parent(parent)                    # before anything is created inside it
    try:
        os.mkdir(run_dir, 0o700)
    except FileExistsError:
        pass
    check_run_dir(run_dir)


_REAL_EUID = os.geteuid                  # the real call (tests may stub os.geteuid to fake root)


def check_run_dir(run_dir: str = RUN_DIR) -> None:
    """Raise OSError unless `run_dir` is a real directory (not a symlink) owned by
    us and closed to group / others, inside a parent that is a real directory
    owned by us or root and not writable by others (sticky root dirs allowed)."""
    me = _REAL_EUID()
    _check_parent(os.path.dirname(run_dir.rstrip("/")) or "/")
    st = os.lstat(run_dir)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ENOTDIR, "%s is not a plain directory" % run_dir)
    if st.st_uid != me:
        raise OSError(errno.EPERM, "%s belongs to another user" % run_dir)
    if st.st_mode & 0o077:                   # was ever open to others: its content is not ours
        raise OSError(errno.EPERM, "%s is open to other users (mode %o) - remove it"
                      % (run_dir, stat.S_IMODE(st.st_mode)))


def _check_parent(parent: str) -> None:
    me = _REAL_EUID()
    pst = os.lstat(parent)
    if not stat.S_ISDIR(pst.st_mode):
        raise OSError(errno.ENOTDIR, "%s is not a plain directory" % parent)
    if pst.st_uid not in (me, 0):
        raise OSError(errno.EPERM, "%s belongs to another user" % parent)
    if pst.st_mode & 0o022 and not (pst.st_mode & stat.S_ISVTX and pst.st_uid == 0):
        raise OSError(errno.EPERM, "%s can be written by others" % parent)


def _safe_phy(phy: str) -> str:
    if not re.fullmatch(r"phy\d{1,6}", phy or ""):
        raise ValueError("bad phy name %r" % phy)
    return phy


def journal_path(run_dir: str, phy: str) -> str:
    return os.path.join(run_dir, _safe_phy(phy) + ".json")


def lock_path(run_dir: str, phy: str) -> str:
    return os.path.join(run_dir, _safe_phy(phy) + ".lock")


def pending_restore(run_dir: str, phy: str) -> bool:
    """True when a journal for this card exists (a session holds it, or a restore
    is unfinished) - no game function may touch the card then."""
    try:
        return os.path.exists(journal_path(run_dir, phy))
    except ValueError:
        return False


def journal_valid(d) -> bool:
    return (isinstance(d, dict) and isinstance(d.get("v"), int) and 3 <= d["v"] <= JOURNAL_VERSION
            and isinstance(d.get("phy"), str)
            and bool(d.get("boot_id")) and isinstance(d.get("snapshot"), dict)
            and isinstance(d["snapshot"].get("vifs"), list) and isinstance(d.get("steps"), list))


class Journal:
    """The undo record of one card, rewritten atomically after every change."""

    def __init__(self, path: str, data: dict):
        self.path = path
        self.data = data

    def write(self) -> None:
        """Whole file or an exception - a short write never replaces the journal."""
        raw = json.dumps(self.data, sort_keys=True).encode()
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(raw)
            while view:
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError(errno.EIO, "short journal write")
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)
        try:
            dfd = os.open(os.path.dirname(self.path), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    def step(self, op: str, **arg) -> dict:
        """Record the intent BEFORE the change. If that record cannot be written,
        the change is not made - and the step is taken back out of memory too, so
        no undo ever acts on it."""
        st = {"op": op, "arg": arg, "state": "intent"}
        self.data["steps"].append(st)
        try:
            self.write()
        except BaseException:
            self.data["steps"] = [x for x in self.data["steps"] if x is not st]
            raise
        return st

    def drop(self, st: dict) -> None:
        """The step was refused BEFORE anything was sent: it has nothing to undo
        (an intent left after a crash is still treated as 'maybe happened')."""
        self.data["steps"] = [x for x in self.data["steps"] if x is not st]
        self.write()

    def done(self, st: dict, **more) -> None:
        st["state"] = "done"
        st["arg"].update(more)
        self.write()

    def remove(self) -> None:
        for p in (self.path, self.path + ".tmp"):
            try:
                os.unlink(p)
            except OSError:
                pass


def take_lock(path: str):
    """Non-blocking exclusive flock; the open fd (keep it!) or None if held. The
    .lock file is never deleted, so every process locks the same inode."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def drop_lock(fd) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# changing the card (each step journaled) and undoing it
# --------------------------------------------------------------------------- #
class StepError(Exception):
    def __init__(self, msg: str, code: int = 0):
        super().__init__(msg)
        self.code = code


class NotSent(StepError):
    """Refused before the change was sent: nothing happened, nothing to undo."""


def _idle_for_takeover(s: Sys, iface: str, want_autoconnect_off: bool, nm_held: bool = False,
                       nm_free: bool = False) -> str:
    """Last check of ONE interface right before NetworkManager is told to let go
    of it: no traffic of its own, NM idle with no connection, and (once we turned
    it off) autoconnect really off. `nm_held`: NM managed it in the snapshot and
    the game has not taken it yet - if NM let go of it meanwhile, that was someone
    else (the player): refused, so the undo never 'gives back' their decision.
    `nm_free`: a link-layer change follows - the interface must NOT be under
    NetworkManager now (it was not in the snapshot, or the game released it);
    NM taking it over meanwhile refuses the start. '' = go."""
    try:
        first = nm_info(s, iface)            # only decides whether NM owns the IPv6 setup
        owned = first["nm"] == "ok" and first["managed"]
        why = iface_in_use(s, iface, ll_route_ok=owned)
        if why:
            return why
        d = _daemon_on(s, iface)             # a hostapd / wpa_supplicant started since the preflight
        if d:
            return "%s is managed by %s" % (iface, d)
        if foreign_ll6(s, iface):
            return "%s got an IPv6 link-local address" % iface
        # NM's state is read AGAIN after the slow ip/iw checks: a connection the
        # player started meanwhile (activating, no address yet) must stop us
        nm = nm_info(s, iface)
        if (nm["nm"] == "ok" and nm["managed"]) != owned:
            return "NetworkManager changed its hold on %s" % iface
        if nm_held and not (nm["nm"] == "ok" and nm["managed"]):
            return "NetworkManager let go of %s by itself - not taken" % iface
        if nm_free and nm["nm"] == "ok" and nm["managed"]:
            return "NetworkManager took %s over meanwhile - not changed" % iface
        if nm["nm"] == "ok" and nm["managed"]:
            if nm["state"] not in NM_IDLE or nm["connection"]:
                return "NetworkManager started using %s" % iface
            if want_autoconnect_off and nm["autoconnect"]:
                return "autoconnect of %s is still on" % iface
    except ReadError as e:
        return str(e)
    return ""


def _nl(what: str, fn, *args):
    """Run an index-addressed netlink change; errors become StepError(errno)."""
    try:
        return fn(*args)
    except OSError as e:
        raise StepError("%s failed: %s" % (what, e.strerror or e), e.errno or 0)


def usb_if(s: Sys, iface: str) -> str:
    """'1.2:1.3' for an interface on USB interface 1-1.2:1.3 (port chain +
    interface) - NetworkManager's device Path ends with it."""
    base = os.path.basename(s.realpath("/sys/class/net/%s/device" % iface))
    m = re.fullmatch(r"\d+-([\d.]+:\d+\.\d+)", base)
    return m.group(1) if m else ""


def id_path(s: Sys, iface: str) -> str:
    """udev's ID_PATH of the interface's device - what NetworkManager reports as
    the device Path (the WHOLE path: controller + port chain + interface)."""
    rc, out, _e = s.run(["udevadm", "info", "--query=property", "--path=/sys/class/net/%s" % iface])
    for ln in out.splitlines() if rc == 0 else ():
        if ln.startswith("ID_PATH="):
            return ln.split("=", 1)[1].strip()
    return ""


def nm_target(s: Sys, phy: str, iface: str, ifindex: int, uif: str):
    """(bus name, object) of exactly THIS card's interface in the running
    NetworkManager, or None when none runs. Looked up by name, then proven to be
    this kernel device: NM's Udi equals the interface's own sysfs path, or (where
    udev gives one) NM's Path equals udev's ID_PATH and ends with the card's USB
    port + interface. Another device under our name is refused."""
    if ident(s, phy, iface, ifindex) != "same":
        raise StepError("%s changed under us (re-plugged?)" % iface)
    uif = uif or usb_if(s, iface)             # a version-3 journal did not record usb_if
    try:
        dest = s.nm_owner()
        if dest is None:
            return None
        path = s.nm_device(iface, dest)
        if not path:
            raise StepError("NetworkManager does not know %s" % iface)
        pr = s.nm_props(path, dest)
    except OSError as e:
        raise StepError(str(e.strerror or e))
    want = id_path(s, iface)
    # Some systems (seen on Parrot OS) give network devices no udev ID_PATH while
    # NM still reports its Udi = the device's sysfs path, which names the exact
    # kernel device (USB port chain included) - an even stricter proof.
    sysdev = s.realpath("/sys/class/net/%s" % iface)
    udi_ok = (bool(sysdev) and pr.get("Udi") == sysdev and sysdev.endswith("/net/" + iface)
              and bool(uif) and ("-" + uif + "/net/") in sysdev)
    path_ok = bool(want) and pr.get("Path") == want and bool(uif) and want.endswith(":" + uif)
    if pr.get("Interface") != iface or not (udi_ok or path_ok):
        raise StepError("NetworkManager's %s is another device - not touched" % iface)
    if ident(s, phy, iface, ifindex) != "same":      # still ours after the D-Bus round trip
        raise StepError("%s changed under us (re-plugged?)" % iface)
    return dest, path


def nm_change(s: Sys, phy: str, iface: str, ifindex: int, uif: str, prop: str, value: bool,
              recheck=None) -> bool:
    """Set Managed/Autoconnect on this card's NM device. False = NM not running.
    `recheck()` runs right before the change ('' = go, else the refusal).
    NotSent = refused before anything was sent; StepError = outcome unknown."""
    try:
        tgt = nm_target(s, phy, iface, ifindex, uif)
    except NotSent:
        raise
    except StepError as e:
        raise NotSent(str(e), e.code)
    if tgt is None:
        return False
    if recheck is not None:
        why = recheck()
        if why:
            raise NotSent(why)
    try:
        s.nm_set(tgt[1], prop, value, tgt[0])
    except OSError as e:
        raise StepError(str(e.strerror or e))
    return True


def _nm_step(s: Sys, j: Journal, op: str, phy: str, iface: str, ifindex: int, uif: str,
             prop: str, value: bool, recheck=None) -> None:
    """One journaled NetworkManager change. A refusal before sending (re-check,
    NM gone, device not found) removes the step again: a later undo must never
    'restore' something the game did not do - e.g. a 'managed=no' the player set."""
    st = j.step(op, iface=iface, ifindex=ifindex)
    try:
        sent = nm_change(s, phy, iface, ifindex, uif, prop, value, recheck=recheck)
    except NotSent:
        j.drop(st)
        raise
    if not sent:
        j.drop(st)
        raise NotSent("NetworkManager stopped meanwhile")
    j.done(st)


def new_vif_name(s: Sys) -> str:
    for _ in range(20):
        name = VIF_PREFIX + os.urandom(2).hex()
        if not s.exists("/sys/class/net/" + name):
            return name
    raise StepError("no free interface name")


def prepare(s: Sys, j: Journal, card: dict, stop: threading.Event = None) -> str:
    """Put the card into monitor mode; returns the monitor interface name. Every
    change is journaled first. Raises StepError (the caller rolls back)."""
    snap = j.data["snapshot"]
    phy = card["phy"]
    byname = {v["name"]: v for v in snap["vifs"]}
    base = card.get("iface") if card.get("iface") in byname else snap["vifs"][0]["name"]

    def check(name):                         # identity before every mutation
        if stop is not None and stop.is_set():
            raise StepError("stopped")
        v = byname.get(name)
        if v and ident(s, phy, name, v["ifindex"]) != "same":
            raise StepError("%s changed under us (re-plugged?)" % name)

    # 0) the card may have changed since claim() (e.g. the player connected it
    #    while another card of the session was being prepared)
    why = preflight(s, card)
    if why:
        raise StepError(why)
    # 1) no NEW NetworkManager activation from here on, then let the card settle
    quiet = False
    for v in snap["vifs"]:
        if v["nm_managed"] and v["nm_autoconnect"]:
            check(v["name"])
            why = _idle_for_takeover(s, v["name"], False, nm_held=True)
            if why:
                raise StepError(why)
            _nm_step(s, j, "nm_autoconnect_off", phy, v["name"], v["ifindex"], v["usb_if"],
                     "Autoconnect", False,
                     recheck=lambda n=v["name"]: _idle_for_takeover(s, n, False, nm_held=True))
            quiet = True
    if quiet:
        s.sleep(NM_QUIET_S)
        why = preflight(s, card)             # an activation that began just before shows now
        if why:
            raise StepError(why)
    # 2) NetworkManager lets go of every interface of the card
    released = []
    for v in snap["vifs"]:
        if v["nm_managed"]:
            check(v["name"])
            why = _idle_for_takeover(s, v["name"], True, nm_held=True)
            if why:
                raise StepError(why)
            _nm_step(s, j, "nm_unmanage", phy, v["name"], v["ifindex"], v["usb_if"],
                     "Managed", False,
                     recheck=lambda n=v["name"]: _idle_for_takeover(s, n, True, nm_held=True))
            released.append(v["name"])
    if released:
        why = preflight(s, card, nm_released=released)
        if why:
            raise StepError(why)
    # 3) right before the first link-layer change: EVERY interface of the card
    #    (also those that were not NetworkManager's) is still idle
    for v in snap["vifs"]:
        check(v["name"])
        why = _idle_for_takeover(s, v["name"], False, nm_free=True)
        if why:
            raise StepError(why)
    # 4) monitor mode
    if j.data["profile"] == "vif":
        for v in snap["vifs"]:               # the card's own interface must not run beside ours
            if iface_up(s, v["name"]):
                check(v["name"])
                why = _idle_for_takeover(s, v["name"], False, nm_free=True)   # right before ITS change
                if why:
                    raise StepError(why)
                st = j.step("down", iface=v["name"], ifindex=v["ifindex"])
                _nl("link down", s.link_set, v["ifindex"], False)
                j.done(st)
        name = new_vif_name(s)
        check(None)
        st = j.step("add_vif", iface=name)
        # the kernel's reply carries the new interface's index: its identity is
        # known before anything else could rename, delete or replace it
        mon_idx = _nl("add monitor interface", s.nl_new_monitor, int(snap["index"]), name)
        j.done(st, ifindex=mon_idx)
        who, name = locate(s, phy, name, mon_idx)
        if who != "same":
            raise StepError("monitor interface vanished at once")
        nm = nm_info(s, name)
        if nm["nm"] == "ok" and nm["managed"]:
            _nm_step(s, j, "nm_unmanage", phy, name, mon_idx, usb_if(s, name), "Managed", False)
        mon = name
    else:
        mon, mon_idx = base, byname[base]["ifindex"]
        if iface_up(s, base):
            check(base)
            why = _idle_for_takeover(s, base, False, nm_free=True)
            if why:
                raise StepError(why)
            st = j.step("down", iface=base, ifindex=mon_idx)
            _nl("link down", s.link_set, mon_idx, False)
            j.done(st)
        check(base)
        # the very last look before the type change - ALSO when the base was already
        # DOWN (then the check above did not run): an outside manager or NetworkManager
        # that took it meanwhile stops the start. Only these two: link reads of a DOWN
        # interface fail on some drivers and would block cards that are fine.
        try:
            d = _daemon_on(s, base)
            nm = nm_info(s, base)
        except ReadError as e:
            raise StepError(str(e))
        if d:
            raise StepError("%s is managed by %s" % (base, d))
        if nm["nm"] == "ok" and nm["managed"]:
            raise StepError("NetworkManager took %s over meanwhile - not changed" % base)
        check(base)                          # the reads above went by NAME: still the same interface?
        st = j.step("set_type", iface=base, ifindex=mon_idx, type="monitor")
        _nl("set monitor type", s.nl_set_type, mon_idx, "monitor")
        j.done(st)
    if ident(s, phy, mon, mon_idx) != "same":
        raise StepError("%s changed under us" % mon)
    _still_free(s, snap, check, mon)         # creating the monitor took a while
    st = j.step("up", iface=mon, ifindex=mon_idx)
    _nl("link up", s.link_set, mon_idx, True)
    j.done(st)
    if iface_type(s, mon) != "monitor":
        raise StepError("%s did not enter monitor mode" % mon)
    _still_free(s, snap, check, mon)         # ...and once more before the first tune
    j.data["mon"], j.data["mon_ifindex"] = mon, mon_idx
    j.write()
    return mon


def _still_free(s: Sys, snap: dict, check, mon: str) -> None:
    """No interface of the card was taken over by NetworkManager (or put to use)
    while the monitor was being set up; else StepError (the caller undoes all).
    The card's own interface that IS our monitor now (type profile) is only
    checked for NetworkManager: link/route reads of a monitor interface say
    nothing about the player's use, and some drivers fail them."""
    for v in snap["vifs"]:
        check(v["name"])
        if v["name"] == mon:
            try:
                nm = nm_info(s, mon)
            except ReadError as e:
                raise StepError(str(e))
            if nm["nm"] == "ok" and nm["managed"]:
                raise StepError("NetworkManager took %s over meanwhile - not changed" % mon)
            continue
        why = _idle_for_takeover(s, v["name"], False, nm_free=True)
        if why:
            raise StepError(why)


def tune(s: Sys, mon_idx: int, mhz: int):
    """Tune the monitor interface (by index) to the 20 MHz channel at `mhz`.
    Raises StepError(code=errno)."""
    _nl("tune %d MHz" % mhz, s.nl_set_freq, mon_idx, int(mhz))


def _nm_settle(s: Sys, iface: str, want_managed: bool) -> dict:
    """NetworkManager's view once it has taken the requested state (or the
    deadline passed). nm='none' (NM not running) ends the wait at once."""
    end = time.monotonic() + NM_SETTLE_S
    nm = None
    while True:
        try:
            nm = nm_info(s, iface)
        except ReadError:
            nm = {"nm": "error", "managed": None, "autoconnect": None}
        if nm["nm"] == "none" or (nm["nm"] == "ok" and nm["managed"] == want_managed):
            return nm
        if time.monotonic() >= end:
            return nm
        s.sleep(0.25)


def _rollback_l2(s: Sys, data: dict, phy: str, vifs: dict) -> list:
    """Phase 1: the radio itself - our monitor interface, types, UP/DOWN, the
    IPv6 link-local addresses a DOWN removed."""
    problems = []
    for st in reversed(data.get("steps", [])):
        op, a = st.get("op"), st.get("arg", {})
        iface, idx = a.get("iface", ""), a.get("ifindex", 0)
        if op in ("nm_unmanage", "nm_autoconnect_off"):
            continue                         # phase 2
        who, cur = locate(s, phy, iface, idx)
        if who == "unknown":
            problems.append("cannot verify %s - left for a later restore" % iface)
            continue
        if op == "add_vif" and not idx and phy_exists(s, phy):
            # crashed between the create and the record: one kernel dump tells
            # name + radio + type together - only that exact entry is ours
            try:
                dump = s.wifi_ifaces()
            except OSError as e:
                problems.append("cannot list interfaces (%s) - left for a later restore" % e)
                continue
            widx = int((data.get("snapshot") or {}).get("index") or -1)
            mine = [d for d in dump if d["wiphy"] == widx and d["name"] == iface and d["iftype"] == 6]
            if mine:
                try:
                    _nl("delete %s" % iface, s.nl_del, mine[0]["ifindex"])
                except StepError as e:
                    problems.append(str(e))
                    continue
                if any(d["ifindex"] == mine[0]["ifindex"] for d in s.wifi_ifaces()):
                    problems.append("monitor interface %s still exists" % iface)
                continue
            extra = [d["name"] for d in dump if d["wiphy"] == widx and d["name"] not in vifs]
            if extra:
                problems.append("unknown extra interface %s on the card - left for review"
                                % ", ".join(extra))
            continue
        if who != "same":
            continue                         # gone with the card / not the one we changed
        snapv = vifs.get(iface) or {}
        try:
            if op == "add_vif":                 # recorded index (from the kernel's reply)
                _nl("delete %s" % cur, s.nl_del, idx)  # verified below: must be gone
            elif op == "up":
                if not snapv.get("up") and iface_type(s, cur) == "monitor":
                    _nl("link down %s" % cur, s.link_set, idx, False)
            elif op == "set_type":
                want = snapv.get("type") or "managed"
                now = iface_type(s, cur)
                if now == "monitor":         # still ours to undo
                    _nl("link down %s" % cur, s.link_set, idx, False)
                    _nl("restore type of %s" % cur, s.nl_set_type, idx, want)
                elif now != want:            # unreadable or something else: never guess
                    problems.append("type of %s is %s - left for a later restore" % (cur, now or "unreadable"))
            # op "down" needs no own undo: the pass below raises every interface
            # of the card that was UP
        except StepError as e:
            problems.append(str(e))
    # an interface that was UP goes back UP before NetworkManager gets it - but
    # ONLY one the game may have lowered: by its own "down", by changing its type,
    # or by taking it from NM (NM lowers the link on 'unmanaged', and does not
    # raise it on a repeated 'managed'). Anything else is not ours to change.
    steps = data.get("steps", [])
    lowered = {st.get("arg", {}).get("iface") for st in steps
               if st.get("op") in ("down", "set_type", "nm_unmanage")}
    changed = lowered | {st.get("arg", {}).get("iface") for st in steps if st.get("op") == "up"}
    for name, v in vifs.items():
        if not v.get("up") or name not in lowered:
            continue
        who, cur = locate(s, phy, name, v["ifindex"])
        if who != "same":
            continue                         # verified (or reported) below
        try:
            if iface_type(s, cur) == v["type"] and iface_up(s, cur) is False:
                _nl("bring %s back up" % cur, s.link_set, v["ifindex"], True)
        except StepError as e:
            problems.append(str(e))
    # verify the link layer before anything is handed back
    for name, v in vifs.items():
        who, cur = locate(s, phy, name, v["ifindex"])
        if who == "unknown":
            problems.append("cannot verify %s" % name)
            continue
        if who != "same":
            continue                         # unplugged meanwhile: nothing left to fix
        if name not in changed:
            continue                         # never touched by the game: the player may change it
        t = iface_type(s, cur)
        if t != v["type"]:
            problems.append("%s is %s, was %s" % (cur, t or "unknown", v["type"]))
        up = iface_up(s, cur)
        if up is None:
            problems.append("cannot read UP/DOWN of %s" % cur)
        elif up != v["up"]:
            problems.append("%s is %s, was %s" % (cur, "up" if up else "down",
                                                 "up" if v["up"] else "down"))
    for st in data.get("steps", []):
        a = st.get("arg", {})
        if st.get("op") == "add_vif" and a.get("ifindex") \
                and locate(s, phy, a.get("iface", ""), a["ifindex"])[0] == "same":
            problems.append("monitor interface %s still exists" % a["iface"])
    return problems


def _rollback_nm(s: Sys, data: dict, phy: str, vifs: dict) -> list:
    """Phase 2: give NetworkManager back what we took (managed, then autoconnect)."""
    problems = []
    steps = data.get("steps", [])
    unmanaged = {st["arg"].get("iface") for st in steps if st.get("op") == "nm_unmanage"}
    ac_off = {st["arg"].get("iface") for st in steps if st.get("op") == "nm_autoconnect_off"}
    for name, v in vifs.items():
        if not v.get("nm_managed") or name not in (unmanaged | ac_off):
            continue
        who, name = locate(s, phy, name, v["ifindex"])
        if who == "unknown":
            problems.append("cannot verify %s" % v["name"])
            continue
        if who != "same":
            continue
        took = v["name"] in unmanaged        # only what the GAME took is given back
        if took:
            err = _hand_back(s, phy, name, v)
            if err:
                problems.append("give %s back to NetworkManager failed: %s" % (name, err))
                continue
            nm = _nm_settle(s, name, True)
        else:
            try:
                nm = nm_info(s, name)
            except ReadError:
                nm = {"nm": "error", "managed": None, "autoconnect": None}
        if nm["nm"] == "none":
            # NetworkManager is stopped: it may keep our 'unmanaged' in its saved
            # state, so the hand-back is only done once a running NM confirms it
            problems.append("NetworkManager is not running - %s is handed back when it is" % name)
            continue
        if nm["nm"] != "ok" or (took and not nm["managed"]):
            problems.append("%s not handed back to NetworkManager" % name
                            if nm["nm"] == "ok" else "cannot read NetworkManager's view of %s" % name)
            continue
        if nm["autoconnect"] != v["nm_autoconnect"]:
            try:
                nm_change(s, phy, name, v["ifindex"], v.get("usb_if", ""), "Autoconnect", v["nm_autoconnect"])
            except StepError as e:
                problems.append("autoconnect of %s: %s" % (name, e))
                continue
            try:
                again = nm_info(s, name)
            except ReadError:
                again = {"nm": "error"}
            if again.get("nm") == "ok" and again["autoconnect"] != v["nm_autoconnect"]:
                problems.append("autoconnect of %s not restored" % name)
                continue
            elif again.get("nm") != "ok":
                problems.append("autoconnect of %s unverified" % name)
                continue
        if not took:
            continue                         # its UP/DOWN was never ours (e.g. the player's 'unmanaged')
        # the card is only back when it is really UP again (else retried later)
        up = _settle_up(s, name, v["up"])
        if up is False and v["up"]:
            up = _raise_idle(s, phy, name, v, problems)
        if up is None:
            problems.append("cannot read UP/DOWN of %s" % name)
        elif up != v["up"]:
            problems.append("NetworkManager has %s back but it is still %s (was %s)"
                            % (name, "up" if up else "down", "up" if v["up"] else "down"))
    return problems


def _raise_idle(s: Sys, phy: str, name: str, v: dict, problems: list):
    """NetworkManager has the card back but left it DOWN (its own UP failed once,
    or an older journal): put back ONLY the UP flag - when it is still this very
    interface and NM is idle on it. Returns the UP state afterwards (None = unknown)."""
    if ident(s, phy, name, v["ifindex"]) != "same":
        return iface_up(s, name)
    try:
        nm = nm_info(s, name)
    except ReadError:
        return False
    if nm["nm"] != "ok" or not nm["managed"] or nm["state"] not in NM_IDLE or nm["connection"]:
        return False                         # NM is busy with it: leave it to NM
    try:
        _nl("bring %s back up" % name, s.link_set, v["ifindex"], True)
    except StepError as e:
        problems.append(str(e))
        return False
    return _settle_up(s, name, True)


def _settle_up(s: Sys, iface: str, want: bool):
    """UP/DOWN of the interface once it matches `want` (or the deadline passed)."""
    end = time.monotonic() + NM_SETTLE_S
    while True:
        up = iface_up(s, iface)
        if up == want or time.monotonic() >= end:
            return up
        s.sleep(0.25)


def _hand_back(s: Sys, phy: str, name: str, v: dict) -> str:
    """Give the device back to NetworkManager: autoconnect off FIRST when it was
    off (a restarted NM gives a new device autoconnect on), then Managed - both
    writes to the SAME NM instance and object. If NM restarted in between, the
    whole hand-back starts again against the new instance. '' = done."""
    last = ""
    for _attempt in range(3):
        try:
            tgt = nm_target(s, phy, name, v["ifindex"], v.get("usb_if", ""))
        except StepError as e:
            return str(e)
        if tgt is None:
            return ""                        # NM not running: verified (and reported) by the caller
        dest, path = tgt
        try:
            if not v["nm_autoconnect"]:
                s.nm_set(path, "Autoconnect", False, dest)
            s.nm_set(path, "Managed", True, dest)
            return ""
        except OSError as e:
            last = str(e.strerror or e)
            try:
                if s.nm_owner() == dest:
                    return last              # same NM refused: a real error
            except OSError:
                return last
            # another NM instance now (restart): redo from autoconnect off
    return last or "NetworkManager kept restarting"


def rollback(s: Sys, data: dict, save=None) -> list:
    """Undo a journal in two recorded phases. `save()` persists data['rb'] after a
    phase so a repeated restore resumes there (never redoing the link layer after
    NetworkManager got the card back). Returns the problems ([] = as found)."""
    snap = data.get("snapshot") or {}
    phy = snap.get("phy") or data.get("phy", "")
    vifs = {v["name"]: v for v in snap.get("vifs", [])}
    if data.get("rb") not in ("l2_done", "nm_done"):
        problems = _rollback_l2(s, data, phy, vifs)
        if problems:
            return problems                  # never hand a half-restored card to NetworkManager
        data["rb"] = "l2_done"
        if save:
            save()
    if data.get("rb") == "l2_done":
        problems = _rollback_nm(s, data, phy, vifs)
        if problems:
            return problems
        data["rb"] = "nm_done"
        if save:
            save()
    return []


# --------------------------------------------------------------------------- #
# crash recovery (runs in the game process at start-up, or via --recover)
# --------------------------------------------------------------------------- #
def recover_orphans(s: Sys = None, run_dir: str = RUN_DIR, results: dict = None) -> list:
    """Undo what a dead supervisor left behind. Returns human-readable notes;
    `results` (if given) gets phy -> restored | gone (unplugged / another card
    there now) | needs_restore | busy (its lock is held). One card's trouble never
    stops the others from being recovered."""
    s = s or Sys()
    notes = []
    res = results if results is not None else {}
    if not os.path.isdir(run_dir):
        return notes
    try:
        check_run_dir(run_dir)
    except OSError as e:                     # never act on a directory others could fill
        return ["radio state directory not trusted (%s) - recovery skipped" % (e.strerror or e)]
    bid = boot_id(s)
    if not bid:
        return ["boot id unreadable - radio recovery postponed"]
    for fn in sorted(os.listdir(run_dir)):
        if not re.fullmatch(r"phy\d{1,6}\.json", fn):
            continue
        phy = fn[:-5]
        try:
            lfd = take_lock(lock_path(run_dir, phy))
        except OSError as e:                 # e.g. the lock path is not a file: keep the journal
            res[phy] = "needs_restore"
            notes.append("lock of %s unusable (%s) - %s stays blocked" % (phy, e.strerror or e, phy))
            continue
        if lfd is None:
            res[phy] = "busy"
            continue                         # a live supervisor (or its last tool) still holds it
        try:
            _recover_one(s, run_dir, fn, phy, bid, lfd, notes, res)
        except Exception as e:               # never let one card stop the next one
            res[phy] = "needs_restore"
            notes.append("%s: restore error: %s" % (phy, e))
        finally:
            s.bind([])
            drop_lock(lfd)
    return notes


def _recover_one(s: Sys, run_dir: str, fn: str, phy: str, bid: str, lfd: int,
                 notes: list, res: dict) -> None:
    """recover_orphans() for one journal; the caller holds its lock and unbinds."""
    s.bind([lfd])                            # our own tools keep the lock too
    path = journal_path(run_dir, phy)
    try:
        with open(path) as f:                # read UNDER the lock
            data = json.load(f)
    except FileNotFoundError:
        return                               # nothing (left) to do for this card
    except (OSError, ValueError):
        data = None
    if not journal_valid(data):
        res[phy] = "needs_restore"
        notes.append("radio journal %s unreadable - %s stays blocked" % (fn, phy))
        return
    j = Journal(path, data)
    if data["boot_id"] != bid:
        j.remove()                           # rebooted since: the kernel state is gone
        res[phy] = "restored"
        return
    pid = int(data.get("sup_pid") or 0)
    if pid and pid != os.getpid() and proc_start(s, pid) == data.get("sup_start"):
        res[phy] = "busy"
        return                               # its supervisor still runs (belt and braces)
    if not data.get("steps"):
        j.remove()                           # died after the snapshot, before any change
        res[phy] = "untouched"
        notes.append("%s was not changed before the unclean exit" % phy)
        return
    if not phy_exists(s, phy):
        j.remove()
        res[phy] = "gone"
        notes.append("%s was unplugged while in use - nothing to restore" % phy)
        return
    mac = phy_mac(s, phy)
    if not mac:
        res[phy] = "needs_restore"
        notes.append("%s identity unreadable - restore postponed" % phy)
        return
    if data.get("mac") and mac != data["mac"]:
        j.remove()                           # phy names are not reused in a boot: be safe anyway
        res[phy] = "gone"
        notes.append("%s is a different card now - left untouched" % phy)
        return
    try:
        problems = rollback(s, data, save=j.write)
    except Exception as e:                   # this card stays journaled
        problems = ["restore error: %s" % e]
    if problems and not phy_exists(s, phy):
        j.remove()                           # unplugged DURING the restore: nothing left to fix
        res[phy] = "gone"
        notes.append("%s was unplugged while being restored" % phy)
        return
    if problems:
        data["state"] = "needs_restore"
        data["problems"] = problems
        try:
            j.write()                        # the old journal stays if this fails
        except OSError:
            pass
        res[phy] = "needs_restore"
        notes.append("%s could not be fully restored: %s" % (phy, "; ".join(problems)))
    else:
        j.remove()
        # rollback() skips an interface that vanished meanwhile: say so, never 'restored'
        res[phy] = "restored" if phy_exists(s, phy) else "gone"
        notes.append("%s restored after an unclean exit" % phy if res[phy] == "restored"
                     else "%s was unplugged while being restored" % phy)


def reap_orphans(s: Sys = None, run_dir: str = RUN_DIR, grace_s: float = 30.0) -> list:
    """A supervisor whose game is gone normally restores and exits in seconds.
    One still holding a card after `grace_s` is wedged: end it, so the journal
    can be restored (call recover_orphans() afterwards). Returns notes."""
    s = s or Sys()
    notes, end = [], time.monotonic() + grace_s
    try:
        if os.path.isdir(run_dir):
            check_run_dir(run_dir)
    except OSError as e:
        return ["radio state directory not trusted (%s) - nothing ended" % (e.strerror or e)]
    while True:
        wedged = []
        for phy in pending_journals(run_dir):
            try:
                with open(journal_path(run_dir, phy)) as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            bid = boot_id(s)
            if not isinstance(d, dict) or not bid or d.get("boot_id") != bid:
                continue                     # not this boot / not a journal: never signal from it
            try:
                pid, gpid = int(d.get("sup_pid") or 0), int(d.get("game_pid") or 0)
            except (TypeError, ValueError):
                continue
            start, gstart = str(d.get("sup_start") or ""), str(d.get("game_start") or "")
            if pid <= 1 or gpid <= 1 or not start or not gstart:
                continue                     # incomplete identity: leave it, signal nothing
            alive = pid != os.getpid() and _proc_is(s, pid, start) == "same"
            game_gone = _proc_is(s, gpid, gstart) == "gone"     # "unknown" never counts as gone
            if alive and game_gone:
                wedged.append((phy, pid, start))
        if not wedged:
            return notes
        if time.monotonic() >= end:
            for phy, pid, start in wedged:
                if _kill_exact(s, pid, start):
                    notes.append("%s: ended a hung radio supervisor (pid %d)" % (phy, pid))
            return notes
        time.sleep(1.0)


def _proc_is(s: Sys, pid: int, start: str) -> str:
    """'same' (that very process runs), 'gone' (CONFIRMED: no such process, or the
    pid is another process now) or 'unknown' (any read error - never taken as gone)."""
    state, raw = s.proc_stat(pid)
    if state == "gone":
        return "gone"
    if state != "ok" or ")" not in raw:
        return "unknown"
    fields = raw.rsplit(")", 1)[1].split()
    now = fields[19] if len(fields) > 19 else ""
    if not now:
        return "unknown"
    return "same" if now == start else "gone"


def _kill_exact(s: Sys, pid: int, start: str) -> bool:
    """SIGKILL exactly the process (pid, start time): through a pidfd when the
    system has one (no pid-reuse race), re-checking the start time first."""
    if pid <= 1 or not start:
        return False
    pidfd_open = getattr(os, "pidfd_open", None)
    send = getattr(signal, "pidfd_send_signal", None)
    if pidfd_open and send:
        try:
            fd = pidfd_open(pid)
        except OSError:
            return False
        try:
            if proc_start(s, pid) != start:      # the pid now names another process
                return False
            send(fd, signal.SIGKILL)
            return True
        except OSError:
            return False
        finally:
            os.close(fd)
    return False                             # no pidfd: never risk signalling a reused pid


def pending_journals(run_dir: str = RUN_DIR) -> list:
    """phys that still have a journal (restore not finished)."""
    try:
        return sorted(fn[:-5] for fn in os.listdir(run_dir) if re.fullmatch(r"phy\d{1,6}\.json", fn))
    except OSError:
        return []


# --------------------------------------------------------------------------- #
# the supervisor process
# --------------------------------------------------------------------------- #
class CardWorker:
    """Owns one phy: lock/checks -> prepare -> hop -> restore. Only one thread at
    a time changes the card: the session thread until hopping starts, then the
    card's own thread (which also restores it when it isolates the card)."""

    def __init__(self, s: Sys, card: dict, run_dir: str, session: str, stop: threading.Event):
        self.s = s
        self.card = card
        self.run_dir = run_dir
        self.session = session
        self.stop_ev = stop
        self.state = "idle"
        self.mon = ""
        self.freq = 0
        self.hops = 0
        self.errors = 0
        self.last_error = ""
        self.reason = ""                     # why hopping ended (kept apart from restore results)
        self.freqs = []
        for f in card.get("freqs", []):
            try:
                f = int(f)
            except (TypeError, ValueError):
                continue
            if (2400 <= f <= 2500 or 5150 <= f <= 5895) and f not in self.freqs:
                self.freqs.append(f)
        try:
            self.dwell = max(0.1, min(2.0, float(card.get("dwell_ms", 250)) / 1000.0))
        except (TypeError, ValueError):
            self.dwell = 0.25
        self.journal = None
        self.mon_idx = 0
        self._lock_fd = None
        self.thread = None
        self.restore_problems = None
        self._watch = []                     # (name, ifindex) of every interface to keep watching
        self._lock = threading.Lock()        # one restore at a time
        self.rx_wanted = False               # M3: receive AP announcements (frozen per session)
        self.on_obs = None                   # where a flush of observations goes (the IPC)
        self.rx = None                       # the Receiver while hopping
        self.rx_last = None                  # its final status after it closed
        self._end_why = ""

    def status(self) -> dict:
        st = {"state": self.state, "mon": self.mon, "freq": self.freq, "hops": self.hops,
              "errors": self.errors, "last_error": self.last_error, "reason": self.reason,
              "freqs": list(self.freqs)}
        rx = self.rx
        if rx is not None:
            st["rx"] = rx.status()
        elif self.rx_last is not None:
            st["rx"] = self.rx_last
        return st

    def _fail(self, msg: str) -> bool:
        self.last_error = msg
        self.state = "error"
        return False

    def claim(self) -> bool:
        """Lock + checks, NO change yet."""
        c = self.card
        self.state = "checking"
        try:
            self._lock_fd = take_lock(lock_path(self.run_dir, c["phy"]))
        except (OSError, ValueError) as e:
            return self._fail("lock: %s" % e)
        if self._lock_fd is None:
            return self._fail("held by another WatchDogs process")
        if pending_restore(self.run_dir, c["phy"]):
            return self._fail("an unfinished restore is pending for this card")
        why = preflight(self.s, c)
        if why:
            return self._fail(why)
        try:
            now = tunable_now(_phy_info(self.s, c["phy"]))
        except ReadError as e:
            return self._fail(str(e))
        self.freqs = [f for f in self.freqs if f in now]       # what the kernel allows NOW
        if not self.freqs:
            return self._fail("no channel to tune (none allowed right now)")
        return True

    def prepare(self) -> bool:
        s, c = self.s, self.card
        self.state = "preparing"
        s.bind([self._lock_fd])
        try:
            bid = boot_id(s)
            if not bid:
                raise ReadError("boot id unreadable")
            snap = snapshot(s, c)
            prof = PROFILE_BY_DRIVER.get((c.get("driver") or "").lower(), "type")
            me, game = os.getpid(), os.getppid()
            self.journal = Journal(journal_path(self.run_dir, c["phy"]),
                                   {"v": JOURNAL_VERSION, "boot_id": bid, "sup_pid": me,
                                    "sup_start": proc_start(s, me), "game_pid": game,
                                    "game_start": proc_start(s, game), "session": self.session,
                                    "phy": c["phy"], "mac": snap["mac"], "profile": prof,
                                    "snapshot": snap, "steps": [], "state": "active"})
            self.journal.write()
            self.mon = prepare(s, self.journal, c, self.stop_ev)
            self.mon_idx = self.journal.data["mon_ifindex"]
            self._watch = [(v["name"], v["ifindex"]) for v in snap["vifs"]]
            self._watch.append((self.mon, self.journal.data["mon_ifindex"]))
            self._tune_first()
            self.state = "ready"
            return True
        except (StepError, ReadError, OSError, ValueError) as e:
            return self._fail(str(e))
        finally:
            s.bind([])

    def _tune_first(self):
        """The first tune must succeed on at least one channel for a valid start."""
        for f in list(self.freqs):
            for attempt in range(3):
                if self.stop_ev.is_set():
                    raise StepError("stopped")
                try:
                    tune(self.s, self.mon_idx, f)
                    self.freq = f
                    return
                except StepError as e:
                    self.errors += 1
                    self.last_error = str(e)
                    if e.code == errno.EBUSY and attempt < 2:
                        self.s.sleep(0.1)    # a transient busy right after UP
                        continue
                    if e.code in (errno.EINVAL, errno.EOPNOTSUPP, errno.ERANGE):
                        self.freqs.remove(f)
                        break
                    raise
        raise StepError("the card accepted none of its channels")

    def _still_ours(self, unreadable: list) -> str:
        """Periodic check while hopping: '' or why the card must be given up."""
        s, phy = self.s, self.card["phy"]
        if not phy_exists(s, phy):
            return "card disappeared"
        for name, idx in self._watch:
            who = ident(s, phy, name, idx)
            if who == "unknown":
                unreadable[0] += 1
                return "" if unreadable[0] < 2 else "card state unreadable"
            if who != "same":
                return "%s vanished or changed" % name
        try:
            names = sorted(w["name"] for w in phy_wdevs(s, phy))
            for name, _idx in self._watch:
                nm = nm_info(s, name)
                if nm["nm"] == "ok" and nm["managed"]:
                    return "NetworkManager took %s back (restarted?)" % name
        except ReadError:
            unreadable[0] += 1
            return "" if unreadable[0] < 2 else "card state unreadable"
        if names != sorted({n for n, _i in self._watch}):
            return "another interface appeared on the card"
        who, cur = locate(s, phy, self.mon, self.mon_idx)
        if who != "same":
            return "monitor interface vanished"
        if iface_type(s, cur) != "monitor" or iface_up(s, cur) is not True:
            return "%s left monitor mode / went down (changed outside the game)" % cur
        unreadable[0] = 0
        return ""

    def run(self):
        """Hop until stop; on any failure the card is given up AND restored right
        here (this thread is the only one touching it until it returns)."""
        self.s.bind([self._lock_fd])
        try:
            self._rx_start()
            why = self._hop()
        except Exception as e:               # never let this thread die with the card held
            self.errors += 1
            why = "internal error while hopping (%s: %s)" % (type(e).__name__, e)
            self.last_error = why
        finally:
            self._rx_stop()                  # the receive socket is gone BEFORE any restore
            self.s.bind([])
        if why and not self.stop_ev.is_set():
            self.reason = why
            self.restore()                   # isolate: put this card back now

    def _rx_start(self) -> None:
        """Open the receive side; any trouble only leaves receive OFF for this
        card - the monitor test itself (and its restore) goes on unchanged."""
        if not self.rx_wanted or not self.mon_idx:
            return
        phy = self.card["phy"]
        try:
            clock = self.s.rx_clock()        # armed before the socket is bound
        except Exception as e:
            self.rx_last = {"state": "failed", "why": "no clock watch: %s" % e}
            return
        rx = monitor_recv.Receiver(self.mon_idx, self.s.rx_socket,
                                   lambda items: self.on_obs(phy, items) if self.on_obs else None,
                                   clock=clock)
        try:
            rx.open()
        except Exception as e:               # open() handles OSError itself; anything else too
            rx.state, rx.why = "failed", "receive not started: %s" % e
        if rx.sock is None:
            rx.close()
            self.rx_last = rx.status()
            return
        self.rx = rx

    def _rx_stop(self) -> None:
        rx, self.rx = self.rx, None
        if rx is not None:
            try:
                rx.flush()                   # what was heard so far still counts
            except Exception:
                pass
            rx.close()
            self.rx_last = rx.status()

    def _dwell(self) -> bool:
        """Wait one dwell - receiving meanwhile when M3 is on. True = end hopping
        (a stop, or the interface vanished under the receive socket)."""
        rx = self.rx
        if rx is None or rx.sock is None:
            return self.stop_ev.wait(self.dwell)
        try:
            rx.pump(time.monotonic() + self.dwell, self.stop_ev)
        except monitor_recv.RxGone as e:
            rx.close()
            self._end_why = ("card disappeared" if not phy_exists(self.s, self.card["phy"])
                             else "monitor interface went down under the receiver (%s)" % e)
            return True
        return self.stop_ev.is_set()

    def _hop(self) -> str:
        self.state = "hopping"
        idx = self.freqs.index(self.freq) if self.freq in self.freqs else 0
        per_freq, first_to = {}, {}          # timeouts per channel, time of its first one
        last_ok = time.monotonic()
        ebusy = 0
        unreadable = [0]
        next_watch = time.monotonic() + WATCH_EVERY_S
        while not self._dwell():
            if time.monotonic() >= next_watch:
                why = self._still_ours(unreadable)
                next_watch = time.monotonic() + WATCH_EVERY_S
                if why:
                    return why
                if self.stop_ev.is_set():
                    return ""
            if len(self.freqs) <= 1:
                if self.freqs and self.freq != self.freqs[0]:
                    try:                     # reduced to one channel: really sit on it
                        tune(self.s, self.mon_idx, self.freqs[0])
                        self.freq = self.freqs[0]
                    except StepError as e:
                        return "could not tune the last channel (%s)" % e
                continue                     # one channel: tuned, nothing to hop
            idx = (idx + 1) % len(self.freqs)
            f = self.freqs[idx]
            if self.stop_ev.is_set():
                return ""
            try:
                tune(self.s, self.mon_idx, f)
                self.freq, last_ok, ebusy = f, time.monotonic(), 0
                self.hops += 1
            except StepError as e:
                self.errors += 1
                self.last_error = str(e)
                if e.code in (errno.EINVAL, errno.EOPNOTSUPP, errno.ERANGE):
                    self.freqs.remove(f)
                    idx -= 1
                    if not self.freqs:
                        return "no channel left"
                    continue
                if e.code in (errno.ENODEV, errno.ENOENT) or not phy_exists(self.s, self.card["phy"]):
                    return "card disappeared"
                if e.code == errno.EBUSY:
                    ebusy += 1
                    if ebusy >= MAX_EBUSY:
                        return "card stays busy (%s)" % e
                    continue
                # no clean answer (timeout / I/O error): the radio may or may not be
                # on f now - the channel is unknown until a tune is confirmed again
                self.freq = 0
                now = time.monotonic()
                per_freq[f] = per_freq.get(f, 0) + 1
                first = first_to.setdefault(f, now)
                iso_after = max(ISOLATE_MIN_S, MAX_TUNE_TIMEOUTS * len(self.freqs)
                                * (self.dwell + TUNE_TIMEOUT_S))
                if now - last_ok > iso_after:
                    return "card stopped responding (%s)" % e
                if per_freq[f] >= MAX_TUNE_TIMEOUTS and len(self.freqs) > 1 and last_ok > first:
                    self.freqs.remove(f)     # only this channel hangs (others tune): leave it out
                    idx -= 1
        return "" if self.stop_ev.is_set() else self._end_why

    def result(self) -> str:
        """For the game: restored | gone (unplugged) | needs_restore | untouched."""
        if self.restore_problems:
            return "needs_restore"
        if self.journal is None or not self.journal.data.get("steps"):
            return "untouched"               # refused before the first change
        if self.reason == "card disappeared" or not phy_exists(self.s, self.card["phy"]):
            return "gone"
        return "restored"

    def _unplugging(self) -> bool:
        """The phy vanishes now or within UNPLUG_SETTLE_S (a USB unplug removes the
        interfaces first, the phy a moment later)."""
        end = time.monotonic() + UNPLUG_SETTLE_S
        while phy_exists(self.s, self.card["phy"]):
            if time.monotonic() >= end:
                return False
            time.sleep(0.1)
        return True

    def restore(self) -> list:
        """Undo this card (idempotent). Returns problems; [] = restored (or the
        card was unplugged: state 'gone')."""
        with self._lock:
            if self.restore_problems is not None:
                return self.restore_problems
            problems = []
            if self.journal is not None:
                self.state = "restoring"
                self.s.bind([self._lock_fd])
                try:
                    problems = rollback(self.s, self.journal.data, save=self.journal.write)
                except OSError as e:
                    problems = ["journal write failed: %s" % e]
                finally:
                    self.s.bind([])
                # pulled out WHILE we restored (USB tears the netdev down before the
                # phy): nothing is left to put back - like recover_orphans() does. A
                # card that dropped out mid-test (reason set) is checked even when the
                # restore found nothing to do (a vif card's monitor is simply gone).
                gone = bool(problems or self.reason) and self._unplugging()
                if gone:
                    problems = []
                    self.reason = self.reason and "card disappeared"
                if problems:
                    self.journal.data["state"] = "needs_restore"
                    self.journal.data["problems"] = problems
                    try:
                        self.journal.write()
                    except OSError:
                        pass
                else:
                    self.journal.remove()
                self.state = "needs_restore" if problems else (
                    "restored" if not gone and phy_exists(self.s, self.card["phy"]) else "gone")
                if problems:
                    self.last_error = "; ".join(problems)
            drop_lock(self._lock_fd)
            self._lock_fd = None
            self.restore_problems = problems
            return problems


class Supervisor:
    def __init__(self, s: Sys = None, run_dir: str = RUN_DIR, out=None, inp=None):
        self.s = s or Sys()
        self.run_dir = run_dir
        self.out = out or sys.stdout
        self.inp = inp or sys.stdin
        self.stop = threading.Event()
        self.cancel_asked = False            # the game asked to stop (not an error)
        self.workers = []
        self.session = ""
        self._q = queue.Queue()
        self._requests = queue.Queue()
        self._latest_state = None
        self._state_lock = threading.Lock()
        self.rx_wanted = False               # M3, from the start request (frozen for the session)
        self.obs_wanted = True               # hand observations to the app (False = count only)
        self.rx_note = ""                    # why receive is off although it was asked for
        self._obs = {}                       # phy -> pending observation items (coalesced)
        self._obs_lock = threading.Lock()
        self.obs_dropped = 0
        try:
            self._out_fd = self.out.fileno()
            os.set_blocking(self._out_fd, False)  # a full pipe must never stall us
        except (AttributeError, OSError, ValueError):
            self._out_fd = None
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer.start()

    # -- IPC out: a writer thread, so a slow/blocked reader can never stall restoring
    def _send(self, line: str, important: bool) -> bool:
        if self._out_fd is None:
            self.out.write(line)
            self.out.flush()
            return True
        data = line.encode()
        # a pipe takes a write of at most PIPE_BUF bytes whole or not at all: a
        # droppable line that fits is either sent complete or dropped complete;
        # a longer one is never dropped half-way (a fragment would glue itself to
        # the next line, e.g. 'stopped', and break it)
        if len(data) > PIPE_BUF:
            important = True
        end = time.monotonic() + (IMPORTANT_WAIT_S if important else 0.0)
        started = False
        while data:
            try:
                n = os.write(self._out_fd, data)
                data = data[n:]
                if n and not started:
                    started = True
                    end = max(end, time.monotonic() + MIDLINE_WAIT_S)   # a started line is finished
            except BlockingIOError:
                if time.monotonic() >= end:
                    if started:
                        raise OSError(errno.EPIPE, "the game stopped reading mid-line")
                    return False             # the game does not read: drop it
                time.sleep(0.05)
        return True

    def _write_loop(self):
        while True:
            obj = self._q.get()
            if obj is None:
                return
            if obj == "OBS":
                try:
                    for ln in self._obs_lines():
                        if not self._send(ln, False):
                            self.obs_dropped += 1    # the game is slow: observations only are lost
                except (OSError, ValueError):
                    self.stop.set()
                    return
                continue
            if obj == "STATE":
                with self._state_lock:
                    obj, self._latest_state = self._latest_state, None
                if obj is None:
                    continue
            try:
                self._send(json.dumps(obj) + "\n", obj.get("ev") != "state")
            except (OSError, ValueError):
                # the game is gone - or a line was torn half-way: nothing more may be
                # written (it would glue itself to the fragment). Restore and leave;
                # the game, seeing no clean 'stopped', restores from the journal.
                self.stop.set()
                return

    def emit(self, obj: dict) -> None:
        obj["session"] = self.session
        self._q.put(obj)

    def emit_obs(self, phy: str, items: list) -> None:
        """Telemetry: observations of one card. Coalesced and droppable - it never
        delays a control message, and a full pipe only loses observations."""
        with self._obs_lock:
            fresh = not self._obs
            pend = self._obs.setdefault(phy, [])
            room = OBS_PENDING_MAX - len(pend)
            if room < len(items):
                self.obs_dropped += len(items) - max(0, room)
            pend.extend(items[:max(0, room)])
        if fresh:
            self._q.put("OBS")

    def _obs_lines(self) -> list:
        """The pending observations as lines that each fit PIPE_BUF."""
        with self._obs_lock:
            pend, self._obs = self._obs, {}
        lines = []
        for phy, items in pend.items():
            head = '{"ev": "obs", "session": %s, "card": %s, "items": [' % (
                json.dumps(self.session), json.dumps(phy))
            cur = []
            size = len(head) + 3
            for it in items:
                enc = json.dumps(it, separators=(",", ":"))
                if len(head) + len(enc) + 3 > PIPE_BUF:
                    self.obs_dropped += 1    # one item larger than a line: never sent
                    continue
                if cur and size + len(enc) + 1 > PIPE_BUF:
                    lines.append(head + ",".join(cur) + "]}\n")
                    cur, size = [], len(head) + 3
                cur.append(enc)
                size += len(enc) + 1
            if cur:
                lines.append(head + ",".join(cur) + "]}\n")
        return lines

    def emit_state(self) -> None:
        st = {"ev": "state", "session": self.session,
              "cards": {w.card["phy"]: w.status() for w in self.workers}}
        if self.rx_wanted or self.rx_note:
            st["rx"] = {"on": self.rx_wanted, "note": self.rx_note, "obs_dropped": self.obs_dropped}
        with self._state_lock:
            fresh = self._latest_state is None
            self._latest_state = st          # coalesce: only the newest state is written
        if fresh:
            self._q.put("STATE")

    def _reader(self):
        """The ONLY reader of stdin: the first line is the start request, then
        'stop'. EOF (the game died) means stop."""
        first = True
        try:
            for ln in self.inp:
                try:
                    msg = json.loads(ln)
                except ValueError:
                    continue
                if first:
                    first = False
                    self._requests.put(msg)
                    continue
                if msg.get("op") == "stop":
                    self.cancel_asked = True
                    break
        except (OSError, ValueError):
            pass
        if first:
            self._requests.put({})
        self.stop.set()

    def _finish(self, rc: int) -> int:
        self._q.put(None)
        self._writer.join(5.0)
        return rc

    def serve(self) -> int:
        threading.Thread(target=self._reader, daemon=True).start()
        self.emit({"ev": "hello", "pid": os.getpid()})
        req = None
        while req is None:                   # a signal before the request ends us too
            try:
                req = self._requests.get(timeout=0.2)
            except queue.Empty:
                if self.stop.is_set():
                    req = {}
        self.session = str(req.get("session", ""))[:40]
        cards = req.get("cards") if isinstance(req.get("cards"), list) else []
        phys = [c.get("phy") for c in cards if isinstance(c, dict)]
        valid = req.get("op") == "start" and cards and len(set(phys)) == len(phys)
        if valid and self.stop.is_set():
            # a valid start, stopped before any card was looked at: the player's
            # cancel, not a failure - and nothing was touched
            self.emit({"ev": "stopped", "restored": [], "failed": [], "error": "", "reason": "",
                       "cancelled": True, "started": False,
                       "results": {p: "untouched" for p in phys if isinstance(p, str)}})
            return self._finish(0)
        if not valid or self.stop.is_set():
            self.emit({"ev": "stopped", "restored": [], "failed": [], "error": "no start", "reason": ""})
            return self._finish(2)
        try:
            ensure_run_dir(self.run_dir)
            for p in phys:
                _safe_phy(p)
        except (OSError, ValueError) as e:
            self.emit({"ev": "stopped", "restored": [], "failed": [], "error": str(e), "reason": ""})
            return self._finish(2)
        self.workers = [CardWorker(self.s, c, self.run_dir, self.session, self.stop)
                        for c in sorted(cards, key=lambda c: int(c["phy"][3:]))]
        self.rx_wanted = req.get("rx") is True
        self.obs_wanted = req.get("obs") is not False   # absent = the old protocol: send them
        ok = True
        try:
            for w in self.workers:           # phase 1: every lock + check, nothing changed
                if self.stop.is_set() or not w.claim():
                    ok = False
                    break
                self.emit_state()
            if ok:
                for w in self.workers:       # phase 2: change the cards
                    w.state = "preparing"
                    self.emit_state()
                    if self.stop.is_set() or not w.prepare():
                        ok = False
                        break
                    self.emit_state()
            if ok and not self.stop.is_set():
                if self.rx_wanted:
                    # before ANY receive socket exists: no core dumps, memory locked
                    # if swap is on disk - else receive stays off (the test runs on)
                    why = self.s.rx_harden()
                    if why:
                        self.rx_wanted, self.rx_note = False, why
                for w in self.workers:
                    w.rx_wanted = self.rx_wanted
                    w.on_obs = self.emit_obs if self.obs_wanted else None   # None: tally only
                self.emit({"ev": "ready"})
                for w in self.workers:
                    w.thread = threading.Thread(target=w.run, daemon=True)
                    w.thread.start()
                while not self.stop.wait(0.5):
                    self.emit_state()
                    if all(not w.thread.is_alive() for w in self.workers):
                        break                # every card given up: nothing left to run
        finally:
            self.stop.set()
            for w in self.workers:           # every card thread must be gone before restoring
                while w.thread is not None and w.thread.is_alive():
                    w.thread.join(1.0)       # each of its commands has its own timeout
            cancelled = not ok and self.cancel_asked and not any(
                w.state == "error" and w.last_error != "stopped" for w in self.workers)
            err = "" if (ok or cancelled) else next(("%s: %s" % (w.card["phy"], w.last_error)
                                                     for w in self.workers if w.state == "error"), "stopped")
            reason = "; ".join("%s: %s" % (w.card["phy"], w.reason) for w in self.workers if w.reason)
            for w in reversed(self.workers):
                w.restore()
                if cancelled and w.last_error == "stopped":
                    w.last_error = ""            # the player's stop is not an error of the card
            results = {w.card["phy"]: w.result() for w in self.workers}
            restored = [p for p, r in results.items() if r == "restored"]
            failed = [p for p, r in results.items() if r == "needs_restore"]
            self.emit_state()
            self.emit({"ev": "stopped", "restored": restored, "failed": failed, "error": err,
                       "reason": reason, "results": results, "cancelled": cancelled,
                       "started": ok})
        return self._finish(1 if failed else 0)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if os.geteuid() != 0:
        print(json.dumps({"ev": "stopped", "restored": [], "failed": [], "error": "needs root"}), flush=True)
        return 2
    if argv[:1] == ["--recover"]:
        # A card is "busy" while the last tool of a just-killed supervisor still
        # holds its lock (bounded by timeout(1), see Sys.run): wait for it a little
        # instead of leaving the card changed (e.g. when run from ExecStopPost=).
        end = time.monotonic() + RECOVER_BUSY_WAIT_S
        while True:
            res = {}
            for n in recover_orphans(results=res):
                print(n, flush=True)
            if "busy" not in res.values() or time.monotonic() >= end:
                break
            time.sleep(0.5)
        left = pending_journals()
        if left:
            print("not restored yet: %s" % ", ".join(left), flush=True)
        return 1 if left else 0
    sup = Supervisor()

    def _sig(_n, _f):
        sup.stop.set()
    for sg in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sg, _sig)
    rc = sup.serve()
    os._exit(rc)                             # no interpreter flush that could block on a full pipe


if __name__ == "__main__":
    sys.exit(main())

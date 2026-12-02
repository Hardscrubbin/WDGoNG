"""What radios are on this machine: the ESP32-C5 (firmware over serial) and/or a
host Wi-Fi card that can do monitor mode (e.g. an AC1200 USB adapter, RTL88xx).

Pure detection, no side effects: reads `iw`, `lsusb` and the serial ports. The game
uses it in the boot splash to decide which backend drives Wi-Fi, and offers a choice
when both are present.
"""
import glob
import os
import re
import subprocess

# USB Wi-Fi chipsets that do monitor + injection on Linux (mac80211 drivers).
# Matched on lsusb "ID vvvv:pppp" and on the chipset name. AC1200 cards are
# usually RTL8812AU/8811AU; a few common friends are listed too.
_MONITOR_USB_IDS = {
    "0bda:8812", "0bda:881a", "0bda:8813", "2357:0101", "2357:0103", "0e66:0023",  # RTL8812AU
    "0bda:a811", "0bda:0811", "0bda:8811",                                          # RTL8811AU
    "148f:5572", "0bda:8187", "148f:3070", "0cf3:9271",                             # older monitor cards
    "0e8d:7961", "0846:9060",                                                       # MediaTek MT7921AU (AC1200/AX)
    "0e8d:7612", "0846:9053", "0e8d:7610", "148f:7601",                             # MT7612U, MT7610U, MT7601U
}
_MONITOR_NAME_RE = re.compile(r"rtl88(12|11|14)|8812au|8811au|awus036ac|mt79\d\d|mt76\d\d|mediatek", re.I)


_SYS_DIRS = ("/usr/sbin", "/usr/bin", "/sbin", "/bin")


def _run(argv, timeout=4):
    # the game may run as root: system tools come from the system directories only
    # (never a bare name that a user-writable directory early in $PATH could supply);
    # a missing tool gives a path that fails to run -> '' like any other failure
    if argv and "/" not in argv[0]:
        argv = [next((d + "/" + argv[0] for d in _SYS_DIRS if os.access(d + "/" + argv[0], os.X_OK)),
                     "/usr/sbin/" + argv[0])] + list(argv[1:])
    env = {"PATH": ":".join(_SYS_DIRS), "LC_ALL": "C", "LANG": "C"}   # stable, untranslated output
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def esp32_present() -> str:
    """The ESP32 serial port if one is detected, else ''. Honours WDGO_PORT."""
    port = os.environ.get("WDGO_PORT")
    if port and os.path.exists(port):
        return port
    try:
        from watchdogs.serial_manager import detect_esp32_port
        return detect_esp32_port() or ""
    except Exception:
        return ""


def _iface_driver(iface: str) -> str:
    link = "/sys/class/net/%s/device/driver" % iface
    try:
        return os.path.basename(os.path.realpath(link))
    except OSError:
        return ""


def _iface_is_usb(iface: str) -> bool:
    """True when the interface's device sits on a USB bus (any chipset): the sysfs
    device path of a USB adapter runs through .../usbN/... ."""
    try:
        return "/usb" in os.path.realpath("/sys/class/net/%s/device" % iface)
    except OSError:
        return False


def _iface_phy(iface: str) -> str:
    try:
        return open("/sys/class/net/%s/phy80211/name" % iface).read().strip()
    except OSError:
        return ""


def _phy_monitor_capable(phy: str) -> bool:
    """True if `iw phy <phy> info` lists the 'monitor' interface mode."""
    out = _run(["iw", "phy", phy, "info"])
    if "* monitor" in out:
        return True
    # fall back: a chunk after "Supported interface modes" that contains monitor
    m = re.search(r"Supported interface modes:(.*?)(?:\n\s*\n|\Z)", out, re.S)
    return bool(m and "monitor" in m.group(1))


def _usb_monitor_ids() -> set:
    """IDs from lsusb that look like monitor-capable Wi-Fi adapters."""
    ids = set()
    for ln in _run(["lsusb"]).splitlines():
        m = re.search(r"ID ([0-9a-f]{4}:[0-9a-f]{4})\s+(.*)", ln, re.I)
        if not m:
            continue
        vid, name = m.group(1).lower(), m.group(2)
        if vid in _MONITOR_USB_IDS or _MONITOR_NAME_RE.search(name):
            ids.add(vid)
    return ids


def host_wifi_ifaces() -> list:
    """Monitor-capable host Wi-Fi interfaces: [{iface, driver, phy, usb, monitor, up}].
    `monitor` True = the phy advertises monitor mode (or it is already in it)."""
    out = []
    usb = _usb_monitor_ids()
    for path in sorted(glob.glob("/sys/class/net/*")):
        iface = os.path.basename(path)
        if iface.startswith("wdgm"):
            continue                    # the multi-card monitor's own interface, not a card
        if iface == "lo" or not os.path.isdir(os.path.join(path, "wireless")) \
                and not os.path.exists(os.path.join(path, "phy80211")):
            continue
        driver = _iface_driver(iface)
        phy = _iface_phy(iface)
        # is it a USB adapter whose id we flagged?
        try:
            uevent = open(os.path.join(path, "device", "uevent")).read().lower()
        except OSError:
            uevent = ""
        is_usb = _iface_is_usb(iface) or (
            bool(usb) and any(u.replace(":", "/") in uevent or u in uevent for u in usb))
        monitor = _phy_monitor_capable(phy) if phy else False
        try:
            up = "up" in open(os.path.join(path, "operstate")).read()
        except OSError:
            up = False
        # only surface cards that can actually do monitor - a plain built-in
        # managed-only adapter is not useful here
        if monitor:
            out.append({"iface": iface, "driver": driver, "phy": phy,
                        "usb": is_usb, "monitor": True, "up": up})
    return out


def detect() -> dict:
    """{'esp32': '<port>'|'', 'host_wifi': [iface dicts], 'both': bool}."""
    esp = esp32_present()
    host = host_wifi_ifaces()
    return {"esp32": esp, "host_wifi": host, "both": bool(esp and host)}


def summary(d=None) -> str:
    """One short line for the boot splash / logs."""
    d = d or detect()
    bits = []
    if d["esp32"]:
        bits.append("ESP32 " + os.path.basename(d["esp32"]))
    for h in d["host_wifi"]:
        bits.append("host-WiFi %s%s" % (h["iface"], "" if h["up"] else " (down)"))
    return "  ".join(bits) if bits else "no radio detected"


# --------------------------------------------------------------------------- #
# M1: monitor-card inventory with per-card channel plans (read-only).
# Reads sysfs + `iw phy info` only; never changes a radio or emits anything.
# --------------------------------------------------------------------------- #

def _phy_sysfs(phy: str, leaf: str) -> str:
    try:
        return open("/sys/class/ieee80211/%s/device/%s" % (phy, leaf)).read().strip()
    except OSError:
        return ""


def _phy_usb_port(phy: str) -> str:
    """Stable USB port path of a phy (e.g. '1-1.2'), so two identical adapters
    can be told apart. '' for a built-in (non-USB) radio."""
    try:
        real = os.path.realpath("/sys/class/ieee80211/%s/device" % phy)
    except OSError:
        return ""
    # the DEEPEST port segment: behind a hub the path is .../usb1/1-1/1-1.2/1-1.2:1.3
    # and "1-1" would be the hub itself, the same for every card plugged into it
    ports = re.findall(r"/(\d+-[\d.]+)(?=/|:|$)", real.split("/usb", 1)[-1]) if "/usb" in real else []
    return ports[-1] if ports else ""


def _phy_mac(phy: str) -> str:
    """The phy's permanent MAC - with the phy name it identifies the card."""
    try:
        return open("/sys/class/ieee80211/%s/macaddress" % phy).read().strip().lower()
    except OSError:
        return ""


def _phy_usb_id(phy: str) -> str:
    """'vvvv:pppp' of the phy's USB device, lower-case; '' when not on USB."""
    v, p = _phy_sysfs(phy, "idVendor"), _phy_sysfs(phy, "idProduct")
    if not (v and p):                  # device/ is the USB interface (1-1.2:1.3): ids are one up
        v, p = _phy_sysfs(phy, "../idVendor"), _phy_sysfs(phy, "../idProduct")
    return ("%s:%s" % (v, p)).lower() if v and p else ""


def _phy_usb_serial(phy: str) -> str:
    """The USB device's `serial` string ('' when none). Cheap clones often share one,
    so it is never an identity on its own (see radio_arbiter.match_host)."""
    v = _phy_sysfs(phy, "serial") or _phy_sysfs(phy, "../serial")
    return "".join(ch for ch in v if ch.isprintable())[:64]


# one channel line of `iw phy info`, e.g. "* 5180 MHz [36] (23.0 dBm) (radar detection)"
_CHAN_RE = re.compile(r"\*\s*([\d.]+)\s*MHz\s*\[(\d+)\]\s*(?:\(([^)]*dBm[^)]*)\))?(.*)$")
# driver -> qualified profile name (others stay "candidate")
# Supported profiles. RTL8812AU works on either driver: the out-of-tree 88XXau or
# the in-kernel rtw88 one (what a current kernel ships; 88XXau often is not built).
# rt2800usb = the classic in-kernel mac80211 driver of RT2870 / RT3070 / RT5370 /
# RT5572 sticks (e.g. Alfa AWUS036NH); monitor by changing the interface type.
_QUALIFIED = {"mt7921u": "MT7921AU",
              "88xxau": "RTL8812AU", "8812au": "RTL8812AU", "rtl88xxau": "RTL8812AU",
              "rtw88_8812au": "RTL8812AU", "rtw_8812au": "RTL8812AU",
              "rt2800usb": "RT2800USB"}
# USB id -> (model, in-kernel module that drives it), for cards plugged in with no
# driver bound, so the screen can say why instead of not showing them at all
_RTL8812AU_IDS = (   # Realtek reference ids + OEM boards built on the RTL8812AU
    "0bda:8812", "0bda:881a", "0bda:881b", "0bda:881c", "0bda:a812",
    "2357:0101", "2357:0103", "2357:010d", "2357:010e", "2357:010f", "2357:0122",
    "0846:9051", "2001:330e", "2001:3313", "2001:3315", "2001:3316", "0b05:17d2",
    "13b1:003f", "7392:a822", "050d:1106", "0411:025d", "0411:029b", "2019:ab30",
    "2019:ab32", "07b8:8812", "0789:016e", "0df6:0074", "2604:0012", "20f4:805b",
    "0e66:0022", "0e66:0023", "1058:0632", "1740:0100", "0586:3426", "148f:9097",
    "04bb:0952", "056e:4007", "056e:400b", "056e:400d")
# [D] is offered only for models the test can then use (they are in _QUALIFIED)
_LOADABLE_MODELS = {"RTL8812AU", "MT7921AU"}
_DRIVERLESS_HINT = {
    **{i: ("RTL8812AU", "rtw88_8812au") for i in _RTL8812AU_IDS},
    "0bda:a811": ("RTL8811AU", "rtw88_8821au"), "0bda:0811": ("RTL8811AU", "rtw88_8821au"),
    "0bda:8811": ("RTL8811AU", "rtw88_8821au"),
    "0e8d:7961": ("MT7921AU", "mt7921u"), "0846:9060": ("MT7921AU", "mt7921u"),
    "0bda:c820": ("RTL8821CU", "rtw88_8821cu"), "0bda:c811": ("RTL8821CU", "rtw88_8821cu"),
}


def iw_available() -> bool:
    """True when the `iw` tool can be run (needed to list a card's channels)."""
    return any(os.access(d + "/iw", os.X_OK) for d in _SYS_DIRS)   # the same place _run takes it from


def _default_route_ifaces() -> set:
    """Interfaces carrying a default route (the player's internet), from
    /proc/net/route. A card that does is never put into a monitor plan."""
    out = set()
    try:
        with open("/proc/net/route") as f:
            next(f, None)                                  # header
            for ln in f:
                cols = ln.split()
                if len(cols) > 2 and cols[1] == "00000000":
                    out.add(cols[0])
    except OSError:
        pass
    # every routing table, not just main (policy routing can put the default
    # route in another table) - `ip` prints "default ... dev <iface> ..."
    for fam in ([], ["-6"]):
        for ln in _run(["ip"] + fam + ["-o", "route", "show", "table", "all"]).splitlines():
            tok = ln.replace("\\", " ").split()
            if "default" in tok[:2]:
                # every "dev X": a multipath default lists one nexthop per path
                for i, t in enumerate(tok[:-1]):
                    if t == "dev" and tok[i + 1] != "lo":
                        out.add(tok[i + 1])
    try:                                                   # IPv6: ::/0 is the default route
        with open("/proc/net/ipv6_route") as f:
            for ln in f:
                cols = ln.split()
                if len(cols) >= 10 and cols[0] == "0" * 32 and cols[1] == "00" and cols[9] != "lo":
                    out.add(cols[9])
    except OSError:
        pass
    return out


def _phy_channels(phy: str) -> list:
    """Channels the kernel reports for a phy, grouped per band. Each:
    {band, freq_mhz, number, max_dbm, disabled, no_ir, dfs, usable, reason}.
    `usable` = not disabled (DFS / no-IR are fine for passive RX-only monitor)."""
    out, band = [], 0
    for ln in _run(["iw", "phy", phy, "info"]).splitlines():
        bm = re.match(r"\s*Band (\d+):", ln)
        if bm:
            band = int(bm.group(1)); continue
        cm = _CHAN_RE.search(ln)
        if not cm:
            continue
        rest = ((cm.group(3) or "") + " " + (cm.group(4) or "")).lower()
        disabled, dfs = "disabled" in rest, "radar" in rest
        no_ir = "no ir" in rest or "passive scan" in rest or "no-ir" in rest
        reason = ",".join(r for r, f in (("disabled", disabled), ("no-IR", no_ir),
                                         ("DFS", dfs)) if f)
        try:
            dbm = float(re.search(r"([\d.]+)\s*dbm", rest).group(1))
        except (AttributeError, ValueError):
            dbm = None                                     # not reported (not 0 dBm)
        out.append({"band": band, "freq_mhz": float(cm.group(1)),
                    "number": int(cm.group(2)), "max_dbm": dbm,
                    "disabled": disabled, "no_ir": no_ir, "dfs": dfs,
                    "usable": not disabled, "reason": reason})
    return out


def reg_country() -> str:
    """The kernel's GLOBAL regulatory country ("00" = world, "PL", ...), '' if unknown.
    Under "00" every 5 GHz channel is no-IR (listen-only) until a country is set."""
    for ln in _run(["iw", "reg", "get"]).splitlines():
        m = re.match(r"\s*country\s+([0-9A-Z]{2})\s*:", ln)
        if m:                              # the first country block is the global one
            return m.group(1)
        if ln.strip().startswith("phy#"):  # per-phy (self-managed) blocks come after it
            break
    return ""


def _blacklisted(module: str, confdir: str = "/etc/modprobe.d") -> str:
    """The modprobe.d file that blacklists `module`, or ''."""
    for path in sorted(glob.glob(os.path.join(confdir, "*.conf"))):
        try:
            with open(path) as f:
                for ln in f:
                    t = ln.split("#", 1)[0].split()
                    if len(t) >= 2 and t[0] == "blacklist" and t[1] == module:
                        return path
        except OSError:
            pass
    return ""


def driverless_cards(usbdir: str = "/sys/bus/usb/devices", confdir: str = "/etc/modprobe.d") -> list:
    """Known Wi-Fi USB adapters that are plugged in but have NO driver bound (so
    they have no phy and never show up as a card). Read-only: sysfs + modprobe.d.
    Each: {usb_port, usb_id, model, module, excluded} - `excluded` says why and
    how to load the in-kernel driver for this session."""
    out = []
    for dev in sorted(glob.glob(os.path.join(usbdir, "*"))):
        base = os.path.basename(dev)
        if ":" in base:
            continue                                       # an interface, not a device
        try:
            vid = open(os.path.join(dev, "idVendor")).read().strip().lower()
            pid = open(os.path.join(dev, "idProduct")).read().strip().lower()
        except OSError:
            continue
        hint = _DRIVERLESS_HINT.get("%s:%s" % (vid, pid))
        if not hint:
            continue
        if any(os.path.exists(os.path.join(i, "driver")) for i in glob.glob(dev + "/" + base + ":*")):
            continue                                       # a driver has it -> it is a normal card
        model, module = hint
        bl = _blacklisted(module, confdir)
        can_load = model in _LOADABLE_MODELS        # the test can use it once it has a driver
        why = ("no driver (%s%s) - press [D] to load it" % (module, ", blacklisted" if bl else "")
               if can_load else
               "no driver (%s) - this model is not supported by the test yet" % module)
        out.append({"phy": "usb:" + base, "iface": "-", "ifaces": [], "driver": "",
                    "driver_module": module, "can_load": can_load,
                    "usb": True, "usb_port": base, "usb_id": "%s:%s" % (vid, pid),
                    "model": model, "qualified": False, "monitor": False, "up": False,
                    "internet": False, "excluded": why, "channels": [], "band24": [], "band5": []})
    return out


def monitor_cards() -> list:
    """Full read-only inventory of monitor-capable host cards for the multi-card
    planner: ONE entry per physical radio (phy), even when it has several
    interfaces. Each card: {phy, iface, ifaces, driver, usb, usb_port, usb_id,
    model, qualified, monitor, up, internet, excluded, channels, band24, band5}.
    A card carrying the default route (your internet) is listed but `excluded`
    with the reason, and offers no channels to the plan."""
    inet = _default_route_ifaces()
    by_phy = {}
    for h in host_wifi_ifaces():
        phy = h["phy"]
        if not phy:
            continue
        card = by_phy.get(phy)
        if card is None:
            qual = _QUALIFIED.get((h["driver"] or "").lower(), "")
            card = by_phy[phy] = {
                "phy": phy, "iface": h["iface"], "ifaces": [], "driver": h["driver"],
                "mac": _phy_mac(phy),
                "usb": h["usb"], "usb_port": _phy_usb_port(phy), "usb_id": _phy_usb_id(phy),
                "usb_serial": _phy_usb_serial(phy),
                "model": qual or (h["driver"] or "unknown"), "qualified": bool(qual),
                "monitor": True, "up": False, "internet": False, "excluded": ""}
        card["ifaces"].append(h["iface"])
        card["up"] = card["up"] or h["up"]
        if h["iface"] in inet:
            card["internet"] = True
            card["iface"] = h["iface"]                     # show the busy interface
    cards = []
    for phy, card in by_phy.items():
        chans = _phy_channels(phy)
        if card["internet"]:
            card["excluded"] = "carries your internet (%s)" % card["iface"]
        elif not any(c["usable"] and c["band"] in (1, 2) for c in chans):
            card["excluded"] = ("no usable 2.4/5 GHz channel reported" if chans
                                else "no channel list from iw (missing tool or driver?)")
        ok = not card["excluded"]
        card.update(channels=chans,
                    band24=[c for c in chans if ok and c["band"] == 1 and c["usable"]],
                    band5=[c for c in chans if ok and c["band"] == 2 and c["usable"]])
        cards.append(card)
    cards += driverless_cards()                            # plugged in, no driver: say why
    cards.sort(key=lambda c: (bool(c["excluded"]), not c["qualified"], c["usb_port"], c["phy"]))
    return cards


if __name__ == "__main__":
    import json
    print(json.dumps(detect(), indent=1))
    print(summary())

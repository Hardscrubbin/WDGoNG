"""Multi-card M3: the supervisor's receive side - one filtered AF_PACKET socket
per monitor card, read between channel hops, turned into AP observations.

Rules:
  * the process is made non-dumpable (and its memory locked if swap is on disk)
    BEFORE any receive socket exists - a core dump or swapped page could
    otherwise hold a frame with a client address; no hardening = no receive;
  * the socket receives nothing before its kernel filter is attached and
    locked; it is bound by INTERFACE INDEX; any setup error = no receive;
  * only COMPLETE frames reach the decoder (no MSG_TRUNC / MSG_CTRUNC, full
    auxdata and a kernel timestamp, captured length == wire length);
  * a wall-clock jump (timerfd CANCEL_ON_SET, or the realtime/monotonic offset
    moving) drops the whole batch and re-opens the socket, so no frame from
    before the jump ever gets a converted time;
  * per flush (<= 250 ms) and BSSID: the best metadata, and up to 3 measured
    samples (strongest / earliest / latest) - only frames WITH a signal value.
Frame bytes never leave this module; nothing here is logged or written.
"""
import ctypes
import ctypes.util
import errno
import os
import select
import socket
import struct
import time

from watchdogs import monitor_rx as rxd

SOL_PACKET = 263
PACKET_AUXDATA = 8
PACKET_STATISTICS = 6
SO_ATTACH_FILTER = 26
SO_LOCK_FILTER = 44
SO_TIMESTAMPNS = 35
ETH_P_ALL = 0x0003
PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3
MCL_CURRENT, MCL_FUTURE, MCL_ONFAULT = 1, 2, 4
RCVBUF = 1 << 20
BUF_LEN = 4096                                  # >= the filter's snaplen
CTRL_LEN = socket.CMSG_SPACE(20) + socket.CMSG_SPACE(16) + 64
BATCH = 32
FLUSH_S = 0.25
SLICE_S = 0.05                                  # longest wait before a stop is seen
MAX_AGE_S = 2.0
OFFSET_JUMP_S = 0.05
MAX_BSSIDS = 512
SAMPLES = 3
AP_NOW_S = 20.0                                 # "visible now" = heard within this window
MAX_SEEN = 50000                                # lifetime unique-AP tally cap per card (memory)
MAX_RECENT = 5000                               # "now" table cap: a spoofed-beacon flood stays bounded
GONE_ERRNOS = (errno.ENETDOWN, errno.ENXIO, errno.ENODEV)


class RxGone(Exception):
    """The monitor interface went away / down under the receive socket."""


def _libc():
    return ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)


def _disk_swap(swaps_text: str, read=None) -> bool:
    """True when any active swap may put pages on a disk: a swap partition or
    file, or a zram device with a writeback backing device (or whose setting
    cannot be read - unknown counts as disk)."""
    read = read or _read_text
    for ln in swaps_text.splitlines()[1:]:
        parts = ln.split()
        if not parts:
            continue
        dev = parts[0]
        if not dev.startswith("/dev/zram"):
            return True
        backing = read("/sys/block/%s/backing_dev" % os.path.basename(dev))
        if backing is None or backing.strip() not in ("none", ""):
            return True
    return False


def _read_text(path: str):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def harden(libc=None, swaps_path: str = "/proc/swaps") -> str:
    """Before ANY receive socket: no core dumps of this process, and its memory
    locked when swap lives on a disk. '' = ready, else why receive stays off."""
    libc = libc or _libc()
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0 or libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0:
        return "cannot disable core dumps (%s)" % os.strerror(ctypes.get_errno() or errno.EPERM)
    try:
        with open(swaps_path) as f:
            disk = _disk_swap(f.read())
    except OSError as e:
        return "cannot read the swap setup (%s)" % (e.strerror or e)
    if disk:
        # ONFAULT: pages are locked as they are used (a frame buffer included),
        # without pinning every reserved thread stack; older kernels: plain lock
        if (libc.mlockall(MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT) != 0
                and libc.mlockall(MCL_CURRENT | MCL_FUTURE) != 0):
            return "swap on disk and memory cannot be locked (%s)" % os.strerror(ctypes.get_errno() or errno.EPERM)
    return ""


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]   # time_t == long on Linux


class _Itimerspec(ctypes.Structure):
    _fields_ = [("it_interval", _Timespec), ("it_value", _Timespec)]


_TFD_TIMER_ABSTIME, _TFD_TIMER_CANCEL_ON_SET = 1, 2


class ClockWatch:
    """Tells whether the wall clock was SET since the last look (timerfd with
    CANCEL_ON_SET); re-arms itself after a jump. Python 3.13+ has os.timerfd_*;
    older versions get the same two calls from libc."""

    def __init__(self, libc=None):
        self._libc = None
        if hasattr(os, "timerfd_create"):
            self.fd = os.timerfd_create(time.CLOCK_REALTIME, flags=os.TFD_NONBLOCK | os.TFD_CLOEXEC)
        else:
            if ctypes.sizeof(ctypes.c_long) < 8:
                # 32-bit: time_t may be 32 or 64 bits (t64 distributions) - the struct
                # layout cannot be known here, so no guessing: receive stays off
                raise OSError(errno.ENOSYS, "clock watch needs Python 3.13+ on a 32-bit system")
            self._libc = libc or _libc()
            fd = self._libc.timerfd_create(time.CLOCK_REALTIME, os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                e = ctypes.get_errno() or errno.ENOSYS
                raise OSError(e, "timerfd_create: %s" % os.strerror(e))
            self.fd = fd
        try:
            self._arm()
        except BaseException:
            os.close(self.fd)                   # never leak the timer when arming fails
            raise

    def _arm(self):
        when = time.time() + 10 ** 8
        if self._libc is None:
            os.timerfd_settime(self.fd, flags=os.TFD_TIMER_ABSTIME | os.TFD_TIMER_CANCEL_ON_SET,
                               initial=when)
            return
        spec = _Itimerspec(_Timespec(0, 0), _Timespec(int(when), 0))
        if self._libc.timerfd_settime(self.fd, _TFD_TIMER_ABSTIME | _TFD_TIMER_CANCEL_ON_SET,
                                      ctypes.byref(spec), None) != 0:
            e = ctypes.get_errno() or errno.EINVAL
            raise OSError(e, "timerfd_settime: %s" % os.strerror(e))

    def jumped(self) -> bool:
        try:
            os.read(self.fd, 8)
        except BlockingIOError:
            return False
        except OSError as e:
            if e.errno != errno.ECANCELED:
                raise
            self._arm()
            return True
        return False                            # the far-future timer fired: not a jump

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class RxSocket:
    """The real receive socket of one monitor interface (by index)."""

    def __init__(self, ifindex: int, libc=None):
        self._libc = libc or _libc()
        self._keep = None
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW | socket.SOCK_CLOEXEC, 0)  # receives nothing yet
        try:
            prog = rxd.filter_bytes()
            self._keep = ctypes.create_string_buffer(prog, len(prog))
            s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER,
                         struct.pack("HL", len(rxd.FILTER), ctypes.addressof(self._keep)))
            s.setsockopt(socket.SOL_SOCKET, SO_LOCK_FILTER, 1)
            s.setsockopt(SOL_PACKET, PACKET_AUXDATA, 1)
            s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RCVBUF)
            s.setblocking(False)
            sll = struct.pack("HHiHBB8s", socket.AF_PACKET, socket.htons(ETH_P_ALL), int(ifindex), 0, 0, 0, b"")
            if self._libc.bind(s.fileno(), ctypes.c_char_p(sll), len(sll)) != 0:
                raise OSError(ctypes.get_errno() or errno.EINVAL, "bind to the monitor interface failed")
        except BaseException:
            s.close()
            raise
        self.sock = s

    def fileno(self) -> int:
        return self.sock.fileno()

    def recv(self, buf):
        """(nbytes, flags, ancdata, addr) of one frame; BlockingIOError if none."""
        n, anc, flags, addr = self.sock.recvmsg_into([buf], CTRL_LEN)
        return n, flags, anc, addr

    def stats(self):
        """(packets, drops) since the last call (the kernel resets on read)."""
        raw = self.sock.getsockopt(SOL_PACKET, PACKET_STATISTICS, 8)
        return struct.unpack("II", raw)

    def close(self):
        self.sock.close()


def frame_meta(n: int, flags: int, anc, addr):
    """(ts_realtime or None, why_dropped or ''): only a complete, incoming
    radiotap frame with its auxdata and kernel timestamp passes."""
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        return None, "truncated"
    aux = ts = None
    for lvl, typ, data in anc:
        if lvl == SOL_PACKET and typ == PACKET_AUXDATA and len(data) >= 20:
            aux = struct.unpack_from("III", data, 0)    # status, len, snaplen
        elif lvl == socket.SOL_SOCKET and typ == SO_TIMESTAMPNS and len(data) >= 16:
            sec, nsec = struct.unpack_from("qq", data, 0)
            ts = sec + nsec / 1e9
    if aux is None or ts is None:
        return None, "no_meta"
    if aux[1] != aux[2] or n != aux[2]:
        return None, "truncated"
    try:
        pkttype, hatype = addr[2], addr[3]
    except (IndexError, TypeError):
        return None, "no_meta"
    if hatype != rxd.ARPHRD_IEEE80211_RADIOTAP or pkttype == rxd.PACKET_OUTGOING:
        return None, "not_monitor"
    return ts, ""


class Aggregator:
    """Per flush window and BSSID: best metadata + up to 3 measured samples.
    Also the card's live AP tally: unique BSSIDs heard in the last AP_NOW_S
    seconds ("now") and since the receive started ("total"). Counted in RAM
    only - nothing here is written anywhere."""

    def __init__(self):
        self.table = {}
        self.overflow = 0
        self.seen_total = set()              # every BSSID this card heard (capped)
        self.seen_recent = {}                # BSSID -> last receive time (monotonic)
        self.ap_now = 0                      # published by refresh() on the receive thread
        self.ap_total = 0

    def add(self, o: dict, t_rx: float, ts_real: float) -> None:
        b = o["bssid"]
        if len(self.seen_total) < MAX_SEEN:
            self.seen_total.add(b)
        if b in self.seen_recent or len(self.seen_recent) < MAX_RECENT:
            self.seen_recent[b] = t_rx          # full table: known APs still refresh, new ones wait
        e = self.table.get(b)
        if e is None:
            if len(self.table) >= MAX_BSSIDS:
                self.overflow += 1
                return
            e = self.table[b] = {"s": o["ssid"], "a": o["auth"], "m": []}
        elif o["ssid"] and not e["s"]:
            e["s"], e["a"] = o["ssid"], o["auth"]   # a name (e.g. a probe response) beats hidden
        if o["rssi"] is None:
            return                              # metadata only: never a measurement
        e["m"].append((o["rssi"], o["mhz"], t_rx, ts_real))   # full precision: no rounding into the future

    def refresh(self, now: float) -> None:
        """Drop BSSIDs not heard for AP_NOW_S and publish both counts. Runs on
        the receive thread only (the same one as add()), so status() from the
        supervisor thread just reads two ints."""
        cut = now - AP_NOW_S
        for b in [b for b, t in self.seen_recent.items() if t < cut]:
            del self.seen_recent[b]
        self.ap_now = len(self.seen_recent)
        self.ap_total = len(self.seen_total)

    def take(self) -> list:
        items = []
        for b, e in self.table.items():
            m = e["m"]
            if not m:
                continue                        # no measured sample: nothing to write
            pick = {max(m, key=lambda x: x[0]), min(m, key=lambda x: x[2]), max(m, key=lambda x: x[2])}
            items.append({"b": b, "s": e["s"], "a": e["a"],
                          "m": [list(x) for x in sorted(pick, key=lambda x: x[2])][:SAMPLES]})
        self.table = {}
        return items


class Receiver:
    """Receive on one monitor interface between hops. `open_socket(ifindex)`
    makes the socket (the real RxSocket, or a test double); `emit(items)`
    hands a flush of observations to the IPC."""

    def __init__(self, ifindex: int, open_socket, emit, clock=None):
        self.ifindex = ifindex
        self._open = open_socket
        self._emit = emit
        self._clock = clock
        self.sock = None
        self.state = "off"
        self.why = ""
        self.frames = 0
        self.observed = 0
        self.lost = 0
        self.drops = {}
        self._agg = Aggregator()
        self._next_flush = time.monotonic() + FLUSH_S
        self._buf = bytearray(BUF_LEN)

    def status(self) -> dict:
        return {"state": self.state, "why": self.why, "frames": self.frames, "obs": self.observed,
                "lost": self.lost, "overflow": self._agg.overflow, "drops": dict(self.drops),
                "ap_now": self._agg.ap_now, "ap_total": self._agg.ap_total}

    def _drop(self, why: str, n: int = 1) -> None:
        self.drops[why] = self.drops.get(why, 0) + n

    def open(self) -> bool:
        try:
            if self._clock is None:
                self._clock = ClockWatch()      # armed BEFORE the socket is bound
            self.sock = self._open(self.ifindex)
        except OSError as e:
            self.state, self.why = "failed", "receive not started: %s" % (e.strerror or e)
            self.sock = None
            return False
        self.state, self.why = "on", ""
        return True

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.lost += self.sock.stats()[1]
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self._clock is not None:
            self._clock.close()
            self._clock = None
        if self.state == "on":
            self.state = "off"

    def _reopen(self) -> None:
        """After a clock jump: the kernel queue goes with the old socket."""
        try:
            self.lost += self.sock.stats()[1]
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.sock = None
        try:
            self.sock = self._open(self.ifindex)
        except OSError as e:
            self.state, self.why = "failed", "receive stopped: %s" % (e.strerror or e)

    def pump(self, deadline: float, stop) -> None:
        """Receive until `deadline` (monotonic) or a stop; flushes as due.
        Raises RxGone when the interface went away under the socket."""
        while self.sock is not None and not stop.is_set():
            now = time.monotonic()
            if now >= self._next_flush:
                self.flush()
            left = min(deadline, self._next_flush) - now
            if now >= deadline:
                return
            try:
                r, _w, _x = select.select([self.sock.fileno()], [], [], max(0.0, min(SLICE_S, left)))
            except (OSError, ValueError):
                return
            if r:
                self._batch()

    def _batch(self) -> None:
        off0 = time.time() - time.monotonic()
        got = []
        for _ in range(BATCH):
            try:
                n, flags, anc, addr = self.sock.recv(self._buf)
            except BlockingIOError:
                break
            except OSError as e:
                if e.errno in GONE_ERRNOS:
                    raise RxGone(e.strerror or str(e))
                self.state, self.why = "failed", "receive error: %s" % (e.strerror or e)
                self.close()
                return
            self.frames += 1
            ts, why = frame_meta(n, flags, anc, addr)
            if why:
                self._drop(why)
                continue
            o = rxd.decode(bytes(self._buf[:n]))
            if isinstance(o, rxd.Drop):
                self._drop(str(o))
                continue
            got.append((o, ts))
        if not got:
            return
        off1 = time.time() - time.monotonic()
        if self._clock.jumped() or abs(off1 - off0) > OFFSET_JUMP_S:
            self._drop("clock_jump", len(got))  # nothing from before the jump is published
            self._reopen()
            return
        now = time.monotonic()
        for o, ts in got:
            t_rx = ts - off1
            age = now - t_rx
            if age < -OFFSET_JUMP_S or age > MAX_AGE_S:
                self._drop("too_old")
                continue
            self.observed += 1
            self._agg.add(o, t_rx, ts)          # monotonic for the fix, kernel wall time for FirstSeen

    def flush(self) -> None:
        self._next_flush = time.monotonic() + FLUSH_S
        self._agg.refresh(time.monotonic())
        if self.sock is not None:
            try:
                self.lost += self.sock.stats()[1]
            except OSError:
                pass
        items = self._agg.take()
        if items:
            self._emit(items)

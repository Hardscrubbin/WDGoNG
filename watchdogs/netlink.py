"""Minimal netlink client (stdlib only) for the multi-card supervisor.

Every change addresses an interface by its kernel INDEX, never by name, so an
interface name taken over by another card in between can never redirect a
command to it:
  * rtnetlink RTM_NEWLINK: set IFF_UP on/off by ifindex,
  * nl80211 (generic netlink): create a monitor interface on a wiphy (the reply
    carries the new interface's ifindex), delete / change the type of an
    interface by ifindex, tune a monitor interface by ifindex.
Errors come back as NetlinkError(errno).
"""
import errno
import os
import socket
import struct
import threading

NETLINK_ROUTE = 0
NETLINK_GENERIC = 16
NLM_F_REQUEST = 0x1
NLM_F_ACK = 0x4
NLM_F_DUMP = 0x300
NLM_F_DUMP_INTR = 0x10
NLMSG_ERROR = 0x2
NLMSG_DONE = 0x3
RTM_NEWLINK = 16
IFF_UP = 0x1
GENL_ID_CTRL = 0x10
CTRL_CMD_GETFAMILY = 3
CTRL_ATTR_FAMILY_ID = 1
CTRL_ATTR_FAMILY_NAME = 2

# nl80211 commands / attributes / interface types (include/uapi/linux/nl80211.h)
NL80211_CMD_SET_WIPHY = 2
NL80211_CMD_GET_INTERFACE = 5
NL80211_CMD_SET_INTERFACE = 6
NL80211_CMD_NEW_INTERFACE = 7
NL80211_CMD_DEL_INTERFACE = 8
NL80211_ATTR_WIPHY = 1
NL80211_ATTR_IFINDEX = 3
NL80211_ATTR_IFNAME = 4
NL80211_ATTR_IFTYPE = 5
NL80211_ATTR_WIPHY_FREQ = 38
NL80211_ATTR_WIPHY_CHANNEL_TYPE = 39
NL80211_CHAN_NO_HT = 0
IFTYPES = {"adhoc": 1, "ibss": 1, "managed": 2, "station": 2, "ap": 3, "monitor": 6, "mesh": 7}


class NetlinkError(OSError):
    pass


def _attr(kind: int, payload: bytes) -> bytes:
    a = struct.pack("HH", 4 + len(payload), kind) + payload
    return a + b"\0" * ((4 - len(a) % 4) % 4)


def _u32(kind: int, v: int) -> bytes:
    return _attr(kind, struct.pack("I", v))


def _str(kind: int, s: str) -> bytes:
    return _attr(kind, s.encode() + b"\0")


def _parse_attrs(data: bytes) -> dict:
    out, i = {}, 0
    while i + 4 <= len(data):
        ln, kind = struct.unpack_from("HH", data, i)
        if ln < 4:
            break
        out[kind & 0x7fff] = data[i + 4:i + ln]
        i += (ln + 3) & ~3
    return out


class _Sock:
    def __init__(self, proto: int, timeout: float = 3.0):
        self.s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC, proto)
        self.s.bind((0, 0))
        self.s.settimeout(timeout)
        self.seq = 0

    def close(self):
        self.s.close()

    def request(self, mtype: int, body: bytes, flags: int = 0) -> list:
        """Send one request with ACK; returns the payloads of reply messages (not
        the ACK). Raises NetlinkError on a negative ACK. A dump ends with DONE."""
        self.seq += 1
        seq = self.seq
        msg = struct.pack("IHHII", 16 + len(body), mtype, NLM_F_REQUEST | NLM_F_ACK | flags, seq, 0) + body
        self.s.send(msg)
        replies = []
        while True:
            data, _anc, mflags, _addr = self.s.recvmsg(1 << 17)
            if mflags & socket.MSG_TRUNC:
                raise NetlinkError(errno.EMSGSIZE, "netlink reply truncated")
            i = 0
            while i + 16 <= len(data):
                ln, t, _f, rseq, _pid = struct.unpack_from("IHHII", data, i)
                if ln < 16:
                    return replies
                payload = data[i + 16:i + ln]
                i += (ln + 3) & ~3
                if rseq != seq:
                    continue
                if t == NLMSG_ERROR:
                    code = struct.unpack_from("i", payload, 0)[0]
                    if code:
                        raise NetlinkError(-code, os.strerror(-code))
                    return replies
                if t == NLMSG_DONE:
                    # end of a dump: it carries a status (an error ends a dump this
                    # way) and an interrupted dump is flagged - neither is a result
                    code = struct.unpack_from("i", payload, 0)[0] if len(payload) >= 4 else 0
                    if code < 0:
                        raise NetlinkError(-code, os.strerror(-code))
                    if _f & NLM_F_DUMP_INTR:
                        raise NetlinkError(errno.EAGAIN, "netlink dump interrupted")
                    return replies
                replies.append((t, payload))


class Netlink:
    """Thread-safe: one request at a time per socket."""

    def __init__(self, timeout: float = 3.0):
        self._timeout = timeout                  # one reply wait, set by the caller
        self._lock = threading.Lock()
        self._route = None
        self._gen = None
        self._nl80211 = 0

    def _route_sock(self):
        if self._route is None:
            self._route = _Sock(NETLINK_ROUTE, self._timeout)
        return self._route

    def _gen_sock(self):
        """The generic socket is published ONLY with a valid nl80211 family id: a
        request with type 0 would be ACKed by the kernel without doing anything."""
        if self._gen is None:
            sock = _Sock(NETLINK_GENERIC, self._timeout)
            try:
                fam = 0
                body = struct.pack("BBH", CTRL_CMD_GETFAMILY, 1, 0) + _str(CTRL_ATTR_FAMILY_NAME, "nl80211")
                for _t, p in sock.request(GENL_ID_CTRL, body):
                    fid = _parse_attrs(p[4:]).get(CTRL_ATTR_FAMILY_ID)
                    if fid:
                        fam = struct.unpack("H", fid[:2])[0]
                if fam < 0x10:                  # 0..0xf are netlink control types
                    raise NetlinkError(errno.ENOENT, "nl80211 not available")
            except Exception:
                sock.close()
                raise
            self._gen, self._nl80211 = sock, fam
        return self._gen

    def _drop(self, which: str) -> None:
        """After a timeout/error the socket may hold a late reply: never reuse it."""
        s = getattr(self, which)
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
        setattr(self, which, None)

    def _genl(self, cmd: int, attrs: bytes, flags: int = 0) -> list:
        with self._lock:
            try:
                sock = self._gen_sock()
                return sock.request(self._nl80211, struct.pack("BBH", cmd, 0, 0) + attrs, flags)
            except NetlinkError:
                raise                           # a clean kernel answer: socket is fine
            except Exception as e:
                self._drop("_gen")
                raise NetlinkError(errno.ETIMEDOUT if isinstance(e, socket.timeout) else errno.EIO,
                                   "netlink: %s" % e)

    # ---- rtnetlink --------------------------------------------------------
    def set_up(self, ifindex: int, up: bool) -> None:
        body = struct.pack("BBHiII", socket.AF_UNSPEC, 0, 0, int(ifindex), IFF_UP if up else 0, IFF_UP)
        with self._lock:
            try:
                self._route_sock().request(RTM_NEWLINK, body)
            except NetlinkError:
                raise
            except Exception as e:
                self._drop("_route")
                raise NetlinkError(errno.ETIMEDOUT if isinstance(e, socket.timeout) else errno.EIO,
                                   "netlink: %s" % e)

    def interfaces(self) -> list:
        """Every wireless interface in ONE kernel answer (a dump):
        [{ifindex, name, wiphy, iftype}] - name, radio and type of each interface
        belong together, no separate reads in between."""
        out = []
        for _t, p in self._genl(NL80211_CMD_GET_INTERFACE, b"", NLM_F_DUMP):
            a = _parse_attrs(p[4:])
            try:
                out.append({"ifindex": struct.unpack("I", a[NL80211_ATTR_IFINDEX][:4])[0],
                            "name": a.get(NL80211_ATTR_IFNAME, b"").split(b"\0")[0].decode(
                                "utf-8", "surrogateescape"),
                            "wiphy": struct.unpack("I", a[NL80211_ATTR_WIPHY][:4])[0],
                            "iftype": struct.unpack("I", a[NL80211_ATTR_IFTYPE][:4])[0]})
            except (KeyError, struct.error):
                continue                        # e.g. a P2P device without a netdev
        return out

    # ---- nl80211 ----------------------------------------------------------
    def new_monitor(self, wiphy_index: int, name: str) -> int:
        """Create a monitor interface on the wiphy; returns ITS ifindex (from the
        kernel's reply - the identity is known before anything else can act)."""
        for _t, p in self._genl(NL80211_CMD_NEW_INTERFACE,
                                _u32(NL80211_ATTR_WIPHY, int(wiphy_index)) + _str(NL80211_ATTR_IFNAME, name)
                                + _u32(NL80211_ATTR_IFTYPE, IFTYPES["monitor"])):
            idx = _parse_attrs(p[4:]).get(NL80211_ATTR_IFINDEX)
            if idx:
                return struct.unpack("I", idx[:4])[0]
        raise NetlinkError(errno.EIO, "no ifindex in the kernel's reply")

    def del_iface(self, ifindex: int) -> None:
        self._genl(NL80211_CMD_DEL_INTERFACE, _u32(NL80211_ATTR_IFINDEX, int(ifindex)))

    def set_type(self, ifindex: int, iftype: str) -> None:
        if iftype not in IFTYPES:
            raise NetlinkError(errno.EINVAL, "unknown interface type %s" % iftype)
        self._genl(NL80211_CMD_SET_INTERFACE, _u32(NL80211_ATTR_IFINDEX, int(ifindex))
                   + _u32(NL80211_ATTR_IFTYPE, IFTYPES[iftype]))

    def set_freq(self, ifindex: int, mhz: int) -> None:
        self._genl(NL80211_CMD_SET_WIPHY, _u32(NL80211_ATTR_IFINDEX, int(ifindex))
                   + _u32(NL80211_ATTR_WIPHY_FREQ, int(mhz))
                   + _u32(NL80211_ATTR_WIPHY_CHANNEL_TYPE, NL80211_CHAN_NO_HT))

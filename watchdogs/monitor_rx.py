"""Multi-card M3: what a monitor card may hand to the wardrive - AP announcements
ONLY (beacon, probe response), decoded into the fields a WiGLE row needs.

Pure code, no I/O: the kernel filter program (cBPF) and the frame decoder. The
supervisor runs both; nothing here ever keeps, logs or returns frame bytes, the
receiver address (addr1 - a client in a probe response) or the content of
security elements - only the BSSID, SSID, an auth label, the frequency and the
signal of an access point that announced itself.
"""
import struct
import unicodedata

SNAPLEN = 2048
ARPHRD_IEEE80211_RADIOTAP = 803
PACKET_OUTGOING = 4

# Classic BPF, checked by hand and by tests (interpreter vs predicate; kernel on
# the CM5). Metadata first: only radiotap frames that came IN reach the header
# reads. jt/jf are relative to the next instruction.
FILTER = (
    (0x20, 0, 0, 0xfffff01c),   # 0  ld  [SKF_AD_HATYPE]
    (0x15, 0, 17, 803),         # 1  jeq ARPHRD_IEEE80211_RADIOTAP  else drop
    (0x20, 0, 0, 0xfffff004),   # 2  ld  [SKF_AD_PKTTYPE]
    (0x15, 15, 0, 4),           # 3  jeq PACKET_OUTGOING            -> drop
    (0x30, 0, 0, 0),            # 4  ldb [0]          radiotap version
    (0x15, 0, 13, 0),           # 5  jeq #0           else drop
    (0x30, 0, 0, 3),            # 6  ldb [3]          it_len high byte
    (0x64, 0, 0, 8),            # 7  lsh #8
    (0x07, 0, 0, 0),            # 8  tax
    (0x30, 0, 0, 2),            # 9  ldb [2]          it_len low byte
    (0x4c, 0, 0, 0),            # 10 or x             A = it_len (LE16)
    (0x35, 0, 7, 8),            # 11 jge #8           else drop
    (0x07, 0, 0, 0),            # 12 tax              X = it_len
    (0x50, 0, 0, 0),            # 13 ldb [x+0]        frame control byte 0
    (0x15, 1, 0, 0x80),         # 14 jeq beacon       -> 16
    (0x15, 0, 3, 0x50),         # 15 jeq probe resp   else drop
    (0x50, 0, 0, 1),            # 16 ldb [x+1]        frame control byte 1
    (0x45, 1, 0, 0xC7),         # 17 jset ToDS|FromDS|MoreFrag|Protected|Order -> drop
    (0x06, 0, 0, SNAPLEN),      # 18 ret snaplen      accept (truncated)
    (0x06, 0, 0, 0),            # 19 ret 0            drop
)


def filter_bytes() -> bytes:
    """The program as the kernel's `struct sock_filter` array."""
    return b"".join(struct.pack("HBBI", *ins) for ins in FILTER)


# radiotap fields of present-word 0, bits 0..5: (size, alignment)
_RT_FIELDS = ((8, 8), (1, 1), (1, 1), (4, 2), (2, 1), (1, 1))
_RT_FLAGS, _RT_CHANNEL, _RT_DBM = 1, 3, 5
_F_FCS, _F_BADFCS = 0x10, 0x40
_MAX_PRESENT_WORDS = 8

AUTH_LABELS = ("WPA3", "WPA2/WPA3", "WPA2", "WPA2-EAP", "WPA", "WPA-EAP", "OWE", "WEP", "OPEN",
               "UNKNOWN")

_AKM_EAP = {1, 3, 5, 11, 12, 13}
_AKM_PSK = {2, 4, 6}
_AKM_SAE = {8, 9, 24, 25}
_AKM_OWE = {18}


class Drop(str):
    """Why a frame gave no observation (a short reason, counted per reason)."""


def _radiotap(buf: bytes):
    """(it_len, flags or None, mhz or None, dbm or None) or a Drop."""
    if len(buf) < 8:
        return Drop("short")
    ver, _pad, it_len = struct.unpack_from("<BBH", buf, 0)
    if ver != 0 or it_len < 8 or it_len > len(buf):
        return Drop("radiotap")
    off, word0, words = 4, None, 0
    while True:
        if off + 4 > it_len:
            return Drop("radiotap")
        w = struct.unpack_from("<I", buf, off)[0]
        if word0 is None:
            word0 = w
        off += 4
        words += 1
        if not w & 0x80000000:
            break
        if words >= _MAX_PRESENT_WORDS:
            return Drop("radiotap")
    flags = mhz = dbm = None
    pos = off                                   # fields follow ALL present words
    for bit, (size, align) in enumerate(_RT_FIELDS):
        if not word0 & (1 << bit):
            continue
        pos = (pos + align - 1) & ~(align - 1)  # aligned to the start of radiotap
        if pos + size > it_len:
            return Drop("radiotap")
        if bit == _RT_FLAGS:
            flags = buf[pos]
        elif bit == _RT_CHANNEL:
            mhz = struct.unpack_from("<H", buf, pos)[0]
        elif bit == _RT_DBM:
            dbm = struct.unpack_from("<b", buf, pos)[0]
        pos += size
    return it_len, flags, mhz, dbm


def escape_ssid(raw: bytes) -> str:
    """Printable text for any SSID bytes: valid UTF-8 stays, control / format /
    line-separator characters, a backslash and invalid bytes become \\xNN."""
    out, i, n = [], 0, len(raw)
    while i < n:
        b = raw[i]
        if b < 0x80:
            out.append("\\x%02x" % b if b < 0x20 or b == 0x7f or b == 0x5c else chr(b))
            i += 1
            continue
        size = 2 if 0xC2 <= b <= 0xDF else 3 if 0xE0 <= b <= 0xEF else 4 if 0xF0 <= b <= 0xF4 else 0
        if size and i + size <= n:
            try:
                ch = raw[i:i + size].decode("utf-8")
            except UnicodeDecodeError:
                ch = ""
            if ch and unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp", "Co", "Cs", "Cn"):
                out.append(ch)
                i += size
                continue
        out.append("\\x%02x" % b)
        i += 1
    return "".join(out)


def _suites(ie: bytes, start: int):
    """(list of suite type numbers for OUI 00-0F-AC / 00-50-F2, next offset) or None."""
    if start + 2 > len(ie):
        return None
    count = struct.unpack_from("<H", ie, start)[0]
    end = start + 2 + 4 * count
    if count == 0 or end > len(ie):
        return None
    return [ie[start + 2 + 4 * k + 3] for k in range(count)], end


def _akms(ie: bytes, oui: bytes, first: int):
    """AKM suite types of an RSN / WPA element (after version + group cipher), or
    None when the element is malformed or truncated (never read as 'open')."""
    if len(ie) < first + 4 or ie[first:first + 3] != oui:
        return None
    pw = _suites(ie, first + 4)                 # pairwise ciphers
    if pw is None:
        return None
    ak = _suites(ie, pw[1])
    if ak is None:
        return None
    off = pw[1] + 2
    if any(ie[off + 4 * k:off + 4 * k + 3] != oui for k in range(len(ak[0]))):
        return None                             # a vendor-specific AKM: not classified
    return set(ak[0])


def _auth(rsn, wpa, privacy: bool) -> str:
    if rsn is not None:
        if rsn is False:
            return "UNKNOWN"
        if rsn & _AKM_SAE:
            return "WPA2/WPA3" if rsn & _AKM_PSK else "WPA3"
        if rsn & _AKM_OWE:
            return "OWE"
        if rsn & _AKM_PSK:
            return "WPA2"
        if rsn & _AKM_EAP:
            return "WPA2-EAP"
        return "UNKNOWN"
    if wpa is not None:
        if wpa is False:
            return "UNKNOWN"
        if wpa & {2}:
            return "WPA"
        if wpa & {1}:
            return "WPA-EAP"
        return "UNKNOWN"
    return "WEP" if privacy else "OPEN"


def _channel_mhz(ch: int, mhz: int) -> int:
    """A channel number of an element, in the band of the radiotap frequency."""
    if 2400 <= mhz < 2500:
        return 2484 if ch == 14 else (2407 + 5 * ch if 1 <= ch <= 13 else 0)
    if 5000 <= mhz < 5925:
        return 5000 + 5 * ch if 1 <= ch <= 196 else 0
    if 5925 <= mhz <= 7125:
        return 5950 + 5 * ch if 1 <= ch <= 233 else 0
    return 0


def decode(frame: bytes):
    """One received frame -> {bssid, ssid, auth, mhz, rssi} or a Drop. `frame`
    must be COMPLETE (the caller drops anything truncated)."""
    rt = _radiotap(frame)
    if isinstance(rt, Drop):
        return rt
    it_len, flags, mhz, dbm = rt
    if flags is None:
        return Drop("no_flags")
    if mhz is None or not 2400 <= mhz <= 7125:
        return Drop("no_channel")
    if flags & _F_BADFCS:
        return Drop("bad_fcs")
    end = len(frame) - (4 if flags & _F_FCS else 0)
    f = frame[it_len:end]
    if len(f) < 36:
        return Drop("short")
    fc0, fc1 = f[0], f[1]
    if fc0 not in (0x80, 0x50) or fc1 & 0xC7:
        return Drop("not_ap")
    addr2, addr3 = f[10:16], f[16:22]          # addr1 (f[4:10]) is never looked at
    if addr2 != addr3 or addr3[0] & 0x01 or addr3 == b"\0" * 6:
        return Drop("not_ap")
    if struct.unpack_from("<H", f, 22)[0] & 0x000F:
        return Drop("fragment")
    cap = struct.unpack_from("<H", f, 34)[0]
    if not cap & 0x0001 or cap & 0x0002:        # ESS set, IBSS clear: an access point
        return Drop("not_ap")
    ssid_raw = None
    ds_ch = ht_ch = None
    rsn = wpa = None
    i, n = 36, len(f)
    while i < n:
        if i + 2 > n:
            return Drop("malformed")
        eid, ln = f[i], f[i + 1]
        body = f[i + 2:i + 2 + ln]
        if len(body) != ln:
            return Drop("malformed")
        if eid == 0 and ssid_raw is None:
            if ln > 32:
                return Drop("malformed")
            ssid_raw = body
        elif eid == 3 and ln >= 1 and ds_ch is None:
            ds_ch = body[0]
        elif eid == 61 and ln >= 1 and ht_ch is None:
            ht_ch = body[0]
        elif eid == 48 and rsn is None:
            ak = None
            if ln >= 2 and struct.unpack_from("<H", body, 0)[0] == 1:
                ak = _akms(body, b"\x00\x0f\xac", 2)
            rsn = ak if ak is not None else False
        elif eid == 221 and ln >= 4 and body[:4] == b"\x00\x50\xf2\x01" and wpa is None:
            ak = None
            if ln >= 6 and struct.unpack_from("<H", body, 4)[0] == 1:
                ak = _akms(body, b"\x00\x50\xf2", 6)
            wpa = ak if ak is not None else False
        i += 2 + ln
    if ssid_raw is None:
        return Drop("malformed")                # every AP announcement carries an SSID element
    elem = ds_ch if ds_ch is not None else ht_ch
    if elem is not None:
        em = _channel_mhz(elem, mhz)
        if em == 0 or (mhz >= 5000) != (em >= 5000):
            return Drop("band_conflict")        # an element from another band than we heard it on
    ssid = "" if not ssid_raw.strip(b"\0") else escape_ssid(ssid_raw)
    rssi = dbm if dbm is not None and -110 <= dbm <= -1 else None
    return {"bssid": ":".join("%02X" % b for b in addr3), "ssid": ssid,
            "auth": _auth(rsn, wpa, bool(cap & 0x0010)), "mhz": int(mhz), "rssi": rssi}

"""Which radio serves which Wi-Fi/BLE function. The player sets a per-function
matrix (ESP32 / host card / auto); 'auto' resolves from what is actually present.

Persisted to ~/.wdgo/radio.json. With only one radio present everything resolves to
it, so a single-ESP32 machine behaves exactly as before - the matrix only matters
when both are connected.
"""
import errno
import json
import os
import threading
import time

# capability -> radios that CAN serve it. Functions tied to the ESP32 firmware
# (evil twin, portal, the WPA3 SAE overflow, firmware BLE) are not in the matrix.
CAPS = {
    "scan":      ("esp32", "host"),   # Wi-Fi scan (menu + wardrive discovery)
    "wardrive":  ("esp32", "host"),   # continuous Wi-Fi wardrive
    "handshake": ("esp32", "host"),   # WPA handshake / PMKID capture
    "deauth":    ("esp32", "host"),   # targeted deauth
    "ble":       ("esp32", "host"),   # BLE scan (host = BlueZ hci)
}
CAP_LABEL = {"scan": "WiFi scan", "wardrive": "WiFi wardrive", "handshake": "Handshake capture",
             "deauth": "Deauth", "ble": "BLE scan"}
CHOICES = ("auto", "esp32", "host")


HOST_CARD_FIELDS = ("usb_id", "perm_mac", "usb_serial", "model", "port_hint")


def card_ident(card: dict) -> dict:
    """Identity fields of a radio_detect.monitor_cards() entry."""
    return {"usb_id": (card.get("usb_id") or "").lower(), "perm_mac": (card.get("mac") or "").lower(),
            "usb_serial": card.get("usb_serial") or ""}


def match_host(ident: dict, pref: dict) -> bool:
    """Is this the remembered card? Same USB id AND the same readable permanent MAC
    AND (when one was saved) the same USB serial. A serial alone never decides:
    clones share serials - a swapped twin has another MAC and is not matched."""
    if not ident or not pref:
        return False
    mac = (ident.get("perm_mac") or "").lower()
    if not mac or not pref.get("perm_mac") or mac != pref["perm_mac"].lower():
        return False
    if (ident.get("usb_id") or "").lower() != (pref.get("usb_id") or "").lower():
        return False
    if (ident.get("usb_serial") or "") != (pref.get("usb_serial") or ""):
        return False                          # strict: '' and 'X' are two different cards
    return True


def card_key(card: dict):
    """Hashable FULL identity of an inventory card (USB id, permanent MAC, serial);
    None without a readable MAC (such a card is never re-recognised)."""
    i = card_ident(card)
    return (i["usb_id"], i["perm_mac"], i["usb_serial"]) if i["perm_mac"] and i["usb_id"] else None


def _ident_of_phy(phy: str) -> dict:
    if not phy:
        return {}
    from watchdogs import radio_detect
    return {"usb_id": radio_detect._phy_usb_id(phy), "perm_mac": radio_detect._phy_mac(phy),
            "usb_serial": radio_detect._phy_usb_serial(phy)}


def _iface_type(iface: str) -> str:
    """'managed' / 'AP' / 'monitor' ... from `iw dev <iface> info`, '' when unknown."""
    import re
    from watchdogs import radio_detect
    m = re.search(r"^\s*type\s+(\S+)", radio_detect._run(["iw", "dev", iface, "info"]) or "", re.M)
    return m.group(1).lower() if m else ""


def _read_small_json(path, dir_fd=None, limit=65536):
    """A small REGULAR file's JSON - never through a link, never blocking on a
    FIFO / device, never more than `limit` bytes. FileNotFoundError when it is
    missing, ValueError when it is not a small regular JSON file."""
    import stat as _st
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not _st.S_ISREG(st.st_mode) or st.st_size > limit:
            # not corrupt, just not ours to parse: OSError so a save keeps the file
            raise OSError(errno.EINVAL, "settings file is not a small regular file")
        raw = os.read(fd, limit + 1)
        if len(raw) > limit:
            raise OSError(errno.EFBIG, "settings file grew while being read")
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except RecursionError:
            raise ValueError("settings file nests too deeply")
    finally:
        os.close(fd)


def _path() -> str:
    base = os.environ.get("WDGO_APP_DIR") or os.path.expanduser("~")
    return os.path.join(base, ".wdgo", "radio.json")


class RadioArbiter:
    """Holds the matrix and resolves a capability to a concrete backend. `detect`
    is a dict from radio_detect.detect(); pass a fresh one when hardware changes."""

    def __init__(self, detect: dict = None):
        self.detect = detect or {"esp32": "", "host_wifi": [], "both": False}
        self.matrix = {c: "auto" for c in CAPS}
        self.host_card = None                # preferred host card identity (see match_host)
        self._state_lock = threading.Lock()  # the in-memory state is the truth (never blocks on disk)
        self._save_lock = threading.Lock()   # one write at a time (plus a flock across processes)
        self._saved = threading.Condition(self._state_lock)
        self._dirty = set()
        self._fver = {}
        self._want_ver = self._saved_ver = self._wake_ver = 0
        self._kick = threading.Event()
        self._writer = None
        self._load()

    # ---- persistence --------------------------------------------------
    # The in-memory state is the truth. Changes mark fields DIRTY and wake ONE
    # writer thread; it merges only the dirty fields into what is on disk under a
    # cross-process flock (two game instances never drop each other's changes),
    # then tmp + fsync + os.replace. flush() waits (bounded) for the latest change.
    def _load(self):
        try:
            saved = _read_small_json(_path())
            if not isinstance(saved, dict):
                return
            for c in CAPS:
                v = saved.get(c)
                if v in CHOICES:
                    self.matrix[c] = v
            hc = saved.get("host_card")
            if isinstance(hc, dict) and hc.get("usb_id") and hc.get("perm_mac"):
                self.host_card = {k: str(hc.get(k, ""))[:64] for k in HOST_CARD_FIELDS}
        except (OSError, ValueError, AttributeError):
            pass

    def _mark(self, field: str) -> None:
        """Under _state_lock: `field` (a capability or 'host_card') changed."""
        self._dirty.add(field)
        self._want_ver += 1
        self._fver[field] = self._fver.get(field, 0) + 1

    def save(self) -> bool:
        """Write the dirty fields now (merged into the file under a flock). True =
        the state at the time of the call is on disk."""
        import fcntl
        with self._save_lock:
            with self._state_lock:
                dirty, ver = set(self._dirty), self._want_ver
                fver = {f: self._fver.get(f, 0) for f in dirty}   # per field: what we write now
                mem = {c: self.matrix[c] for c in CAPS}
                hc = dict(self.host_card) if self.host_card else None
            p = _path()
            dfd = -1
            try:
                os.makedirs(os.path.dirname(p), exist_ok=True)
                # the .wdgo directory itself, never through a symlink; everything below
                # happens relative to it (dir_fd), so a swapped link cannot redirect it
                dfd = os.open(os.path.dirname(p), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                dst = os.fstat(dfd)
                parent_uid = os.stat(os.path.dirname(os.path.dirname(p))).st_uid
                if dst.st_uid not in (parent_uid, os.geteuid()) or dst.st_mode & 0o022:
                    raise OSError(errno.EPERM, "settings directory not trusted")
                name = os.path.basename(p)
                lfd = os.open(name + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
                try:
                    fcntl.flock(lfd, fcntl.LOCK_EX)
                    try:
                        disk = _read_small_json(name, dir_fd=dfd)
                        if not isinstance(disk, dict):
                            disk = {}
                    except FileNotFoundError:
                        disk = {}                # first save
                    except ValueError:
                        disk = {}                # a corrupt file is replaced (it is unusable anyway)
                    # any other read error (EIO ...) -> OSError below: the file and our
                    # pending changes stay as they are, the writer retries later
                    for c in CAPS:
                        if c in dirty or c not in disk:
                            disk[c] = mem[c]
                    if "host_card" in dirty:
                        if hc:
                            disk["host_card"] = hc
                        else:
                            disk.pop("host_card", None)
                    tmp = ".radio.%d.%s.tmp" % (os.getpid(), os.urandom(4).hex())
                    tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                                  dir_fd=dfd)        # a NEW private file, never a link
                    try:
                        with os.fdopen(tfd, "w", encoding="utf-8") as f:
                            json.dump(disk, f)
                            f.flush()
                            os.fsync(f.fileno())
                        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
                    except BaseException:
                        try:
                            os.unlink(tmp, dir_fd=dfd)
                        except OSError:
                            pass
                        raise
                    try:                         # the rename itself survives a power cut
                        os.fsync(dfd)
                    except OSError:
                        pass
                finally:
                    os.close(lfd)            # releases the flock
            except OSError:
                return False
            finally:
                if dfd >= 0:
                    os.close(dfd)
            with self._state_lock:
                # a field is clean only if it was not changed again since our snapshot
                self._dirty -= {f for f in dirty if self._fver.get(f, 0) == fver[f]}
                self._saved_ver = max(self._saved_ver, ver)
                self._saved.notify_all()
            return True

    def save_async(self) -> None:
        """Wake the single writer thread (started on first use)."""
        with self._state_lock:
            self._wake_ver = self._want_ver
            if self._writer is None or not self._writer.is_alive():
                try:
                    self._writer = threading.Thread(target=self._write_loop, daemon=True,
                                                    name="radio-save")
                    self._writer.start()
                except RuntimeError:
                    self._writer = None
            self._kick.set()

    def _write_loop(self) -> None:
        pause = 0.25
        while True:
            self._kick.wait()
            self._kick.clear()
            if self.save():
                pause = 0.25
                continue
            with self._state_lock:               # failed (e.g. EIO): retry while changes wait
                pending = self._saved_ver < self._want_ver
            if pending:                          # back off, but flush() / a new change wakes us
                self._kick.wait(pause)
                pause = min(pause * 2, 5.0)
                self._kick.set()

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait (bounded) until every change made so far is on disk (e.g. at quit)."""
        end = time.monotonic() + timeout
        self._kick.set()                         # a sleeping / backing-off writer tries now
        with self._state_lock:
            want = self._want_ver
            if self._saved_ver < want and (self._writer is None or not self._writer.is_alive()):
                self._state_lock.release()
                try:
                    self.save_async()
                finally:
                    self._state_lock.acquire()
            while self._saved_ver < want:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._saved.wait(left)
            return True

    def _persist(self, how: str) -> None:
        if how == "sync":
            self.save()
        elif how == "async":
            self.save_async()

    # ---- state --------------------------------------------------------
    def has_esp32(self) -> bool:
        return bool(self.detect.get("esp32"))

    def host_iface(self) -> str:
        """The host card the scan uses: the preferred one (exactly one match), the
        first detected when no preference is set, '' when the preference cannot be
        met (host_choice() says why)."""
        return self.host_choice()[0]

    def host_choice(self, fresh: list = None) -> tuple:
        """(iface, phy, why). `fresh` = a just-read radio_detect.host_wifi_ifaces()
        list (else the cached detect). No preference: the first card, as before.
        A preference: the ONE phy matching it (several interfaces of that phy are
        one card); absent / ambiguous -> ('', '', why) - never another card."""
        ifs = fresh if fresh is not None else (self.detect.get("host_wifi") or [])
        with self._state_lock:                   # ONE snapshot of the preference for this choice
            pref = dict(self.host_card) if self.host_card else None
        if not pref:
            return ((ifs[0]["iface"], ifs[0].get("phy", ""), "") if ifs else ("", "", ""))
        by_phy = {}
        for h in ifs:
            if h.get("phy") and match_host(_ident_of_phy(h["phy"]), pref):
                by_phy.setdefault(h["phy"], []).append(h)
        what = pref.get("model") or "card"
        if len(by_phy) != 1:
            return "", "", ("preferred %s is ambiguous (2 matching cards)" % what if by_phy
                            else "preferred %s is not plugged in" % what)
        phy, hs = next(iter(by_phy.items()))
        if len(hs) > 1:                          # several interfaces: a station one can scan
            typed = [(h, _iface_type(h["iface"])) for h in hs]
            hs = [h for h, t in typed if t in ("managed", "station")] or hs
        hs = sorted(hs, key=lambda h: (not h.get("up"), h["iface"]))   # an UP interface first
        return hs[0]["iface"], phy, ""

    # ---- preferred host card (one source of truth: monitor + host scan) ------
    def set_host_pref(self, card: dict, persist: str = "sync") -> bool:
        """Remember `card` (a radio_detect.monitor_cards() entry). False when it has
        no readable permanent MAC (cannot be told apart after a re-plug). persist:
        'sync' | 'async' | 'none' (the caller saves later)."""
        ident = {k: str(card.get(src, ""))[:64] for k, src in
                 (("usb_id", "usb_id"), ("perm_mac", "mac"), ("usb_serial", "usb_serial"),
                  ("model", "model"), ("port_hint", "usb_port"))}
        if not (ident["usb_id"] and ident["perm_mac"]):
            return False
        with self._state_lock:
            self.host_card = ident
            self._mark("host_card")
        self._persist(persist)
        return True

    def clear_host_pref(self, persist: str = "sync") -> None:
        with self._state_lock:
            self.host_card = None
            self._mark("host_card")
        self._persist(persist)

    def pick_host(self, cards: list) -> tuple:
        """(card, why) from a fresh inventory: the one card matching the preference;
        (None, '') without a preference; (None, why) when absent / ambiguous."""
        if not self.host_card:
            return None, ""
        hits = [c for c in cards if match_host(card_ident(c), self.host_card)]
        if len(hits) == 1:
            return hits[0], ""
        what = self.host_card.get("model") or "card"
        return None, ("preferred %s is ambiguous (2 matching cards)" % what if hits
                      else "preferred %s is not plugged in" % what)

    def has_host(self) -> bool:
        """A host card is present (a preference that cannot be met does NOT turn the
        matrix over to the ESP32 - the host scan refuses with the reason instead)."""
        return bool(self.detect.get("host_wifi"))

    def set(self, cap: str, choice: str):
        if cap in CAPS and choice in CHOICES:
            with self._state_lock:
                self.matrix[cap] = choice
                self._mark(cap)
            self.save_async()

    def cycle(self, cap: str) -> str:
        """Advance a capability to the next VALID choice and return it. Choices that
        name an absent radio are skipped, so you can never pick something not there."""
        if cap not in CAPS:
            return ""
        order = [c for c in CHOICES
                 if c == "auto" or (c == "esp32" and self.has_esp32()) or (c == "host" and self.has_host())]
        if not order:
            return self.matrix[cap]
        with self._state_lock:
            i = order.index(self.matrix[cap]) if self.matrix[cap] in order else -1
            self.matrix[cap] = order[(i + 1) % len(order)]
            now = self.matrix[cap]
            self._mark(cap)
        self.save_async()
        return now

    def resolve(self, cap: str) -> str:
        """The backend that will actually serve `cap` right now: 'esp32', 'host' or
        '' (none available). 'auto' prefers the ESP32, falls back to the host card."""
        if cap not in CAPS:
            return "esp32" if self.has_esp32() else ""
        choice = self.matrix.get(cap, "auto")
        if choice == "esp32":
            return "esp32" if self.has_esp32() else ("host" if self.has_host() else "")
        if choice == "host":
            if self.host_card:               # the player chose a card: refuse, never swap radios
                return "host"
            return "host" if self.has_host() else ("esp32" if self.has_esp32() else "")
        # auto: ESP32 is primary, the host card is the fallback / second radio
        if self.has_esp32():
            return "esp32"
        return "host" if self.has_host() else ""

    def uses_host(self) -> bool:
        """True if any capability currently resolves to the host card."""
        return any(self.resolve(c) == "host" for c in CAPS)

    def rows(self) -> list:
        """UI rows: [(cap, label, choice, resolved, [valid choices])]."""
        out = []
        for c in CAPS:
            valid = ["auto"] + [r for r in ("esp32", "host")
                                if (r == "esp32" and self.has_esp32()) or (r == "host" and self.has_host())]
            out.append((c, CAP_LABEL[c], self.matrix[c], self.resolve(c), valid))
        return out

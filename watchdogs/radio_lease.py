"""Who owns which physical Wi-Fi radio (PHY) right now, inside the game process.

Every game function that changes a host card's mode or channel (the multi-card
monitor, the legacy host-card scan, Dragon Drain) reserves the WHOLE phy first,
so two functions can never drive the same radio through different interfaces.
No pre-emption: a reservation of a busy phy fails and says who holds it.

A phy is keyed by its kernel name ("phy3"). The wiphy index only grows within
one boot, so a re-plugged card comes back under a NEW name and an old lease can
never match it. The phy's MAC is kept with the lease to show which card it was.
"""
import itertools
import threading


class Busy(Exception):
    """reserve() refused: `phy` is held by `owner`."""

    def __init__(self, phy: str, owner: str):
        super().__init__("%s is in use by %s" % (phy, owner))
        self.phy = phy
        self.owner = owner


class Lease:
    """A held reservation. Release it with LeaseTable.release(lease)."""
    __slots__ = ("token", "owner", "phys")

    def __init__(self, token: int, owner: str, phys: tuple):
        self.token = token
        self.owner = owner
        self.phys = phys

    def __repr__(self):
        return "Lease(%s, %s, %s)" % (self.token, self.owner, ",".join(self.phys))


class LeaseTable:
    """All-or-nothing PHY reservations, one lock for check + take."""

    def __init__(self):
        self._lock = threading.Lock()
        self._held = {}                      # phy -> (token, owner)
        self._tokens = itertools.count(1)

    def reserve(self, owner: str, phys) -> Lease:
        """Reserve every phy in `phys` for `owner`, or none of them (raises Busy
        naming the first one held by someone else). Reserving a phy the SAME
        owner already holds is refused too: each lease is one exclusive use."""
        want = tuple(dict.fromkeys(p for p in phys if p))     # unique, ordered
        if not want:
            raise ValueError("no phy to reserve")
        with self._lock:
            for p in want:
                if p in self._held:
                    raise Busy(p, self._held[p][1])
            tok = next(self._tokens)
            for p in want:
                self._held[p] = (tok, owner)
            return Lease(tok, owner, want)

    def release(self, lease) -> None:
        """Give the phys of `lease` back. Idempotent; a stale lease (its phy has
        since been released and taken by someone else) releases nothing."""
        if lease is None:
            return
        with self._lock:
            for p in lease.phys:
                if self._held.get(p, (None,))[0] == lease.token:
                    del self._held[p]

    def holder_token(self, phy: str):
        """Token of the lease holding `phy` now, None when free."""
        with self._lock:
            return self._held.get(phy, (None, ""))[0]

    def owner_of(self, phy: str) -> str:
        with self._lock:
            return self._held.get(phy, (None, ""))[1]

    def snapshot(self) -> dict:
        """{phy: owner} of everything held now."""
        with self._lock:
            return {p: o for p, (_t, o) in self._held.items()}


class Claim:
    """An in-process lease PLUS the system-wide flock of each phy (the same lock
    the multi-card supervisor holds), so a function of THIS game, a second game
    instance and the supervisor can never drive one radio at the same time.
    Release it exactly once the work on the card has really ended."""

    def __init__(self, table: LeaseTable, lease: Lease, fds: list):
        self._table = table
        self.lease = lease
        self._fds = fds
        self._done = threading.Lock()

    @property
    def phys(self):
        return self.lease.phys

    def release(self) -> None:
        if not self._done.acquire(blocking=False):
            return                               # already released
        from watchdogs import monitor_supervisor as ms
        for fd in self._fds:
            ms.drop_lock(fd)
        self._table.release(self.lease)


def claim(table: LeaseTable, owner: str, phys, run_dir: str = None) -> Claim:
    """Reserve `phys` for `owner` in this game AND system-wide. Raises Busy when a
    phy is held (in this game, by the supervisor, by another game instance) or
    has an unfinished restore pending."""
    from watchdogs import monitor_supervisor as ms
    run_dir = run_dir or ms.RUN_DIR
    lease = table.reserve(owner, phys)
    fds = []
    try:
        ms.ensure_run_dir(run_dir)
        for p in sorted(lease.phys, key=lambda x: int(x[3:]) if x[3:].isdigit() else 0):
            fd = ms.take_lock(ms.lock_path(run_dir, p))
            if fd is None:
                raise Busy(p, "another WatchDogs process / the monitor")
            fds.append(fd)
            if ms.pending_restore(run_dir, p):
                raise Busy(p, "an unfinished radio restore")
    except Exception:
        for fd in fds:
            ms.drop_lock(fd)
        table.release(lease)
        raise
    return Claim(table, lease, fds)

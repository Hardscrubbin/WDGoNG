"""Game side of the multi-card monitor: starts the root SUPERVISOR process
(watchdogs/monitor_supervisor.py), feeds it the plan, follows its events and
releases the cards only once that process has really ended.

Nothing here blocks the caller: start() reserves the cards and returns at once,
the supervisor is spawned and talked to from a background thread. Every run has
its own process, lease and session id, so a late event of an old run can never
touch a new one. After shutdown() (game quit) no run can start any more.

The supervisor restores the cards on stop, on EOF (the game died) and on
SIGTERM; if it dies itself, this object runs recover_orphans() from the journals
in /run right after noticing (retrying while the dead run's last tool still
holds the card lock), and the next game start does it again anyway.
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time

from watchdogs import monitor_supervisor as ms
from watchdogs import radio_lease

OWNER = "multi-card monitor"
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# the supervisor is started from THIS repo with an isolated interpreter (-I: no
# user site, no PYTHON* env, no cwd on sys.path) - the path goes in before import
_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); "
         "from watchdogs.monitor_supervisor import main; sys.exit(main([]))")
HELLO_TIMEOUT_S = 8.0
RECOVER_RETRY_S = 10.0
STUCK_KILL_S = 120.0
LATE_FIRST_S = 2.0
OBS_QUEUE_MAX = 64                       # obs batches waiting for the loot write


def _final(res) -> str:
    """What the player is told about a card whose journal is gone now: only OUR
    recovery's own word counts; a journal removed by another process (e.g. a
    parallel --recover) is not verified here."""
    return res if res in ("restored", "gone", "untouched") else "elsewhere"


class LateRecovery:
    """The ONE recovery coordinator of a game process: a single thread, started
    up front (before any card is changed) and kept asleep between jobs. Cards
    whose journal is still there after the quick tries (e.g. NetworkManager away
    for a while) are handed to it with watch(), which only records them and
    wakes it - it never needs a new thread. It retries (2 s growing to 60 s)
    until every watched card is back; at quit, finish() wakes it for one final
    attempt and waits at most the remaining quit budget. A card that cannot be
    restored keeps its journal (blocked) for the next start."""

    def __init__(self, run_dir: str = ms.RUN_DIR, msg=None):
        self._run_dir = run_dir
        self._msg = msg or (lambda t, l="raw": None)
        self._lock = threading.Lock()
        self._phys = set()
        self._res = {}                          # phy -> last recovery result (restored / gone)
        self._listeners = []
        self._wake = threading.Event()
        self._final_done = threading.Event()
        self.closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="radio-late-recover")
        self._thread.start()                    # up front: a later shortage cannot stop it

    def watch(self, phys, on_settled=None) -> None:
        """Record cards for the coordinator and wake it (no thread is created).
        on_settled(phys, results) runs once they are all back; results maps each
        phy to 'restored' (by THIS loop), 'gone' (unplugged meanwhile) or 'elsewhere'
        (its journal was settled by another process: result not verified here)."""
        with self._lock:
            self._phys |= set(phys)
            for p in phys:                      # a NEW journal: no earlier result counts for it
                self._res.pop(p, None)
            if on_settled is not None:
                self._listeners.append((set(phys), on_settled))
        self._wake.set()

    def pending(self) -> set:
        with self._lock:
            return set(self._phys)

    def finish(self, timeout: float) -> None:
        """Game quit, called LAST: one final attempt by the coordinator, waited
        for at most `timeout` seconds; what is left stays for the next start."""
        with self._lock:
            self.closed = True
        self._wake.set()
        self._final_done.wait(max(0.0, timeout))

    def _attempt(self) -> None:
        res = {}
        try:
            notes = ms.recover_orphans(run_dir=self._run_dir, results=res)
        except Exception:
            notes = []
        for n in notes:
            self._msg("[MON] " + n, "warn")
        with self._lock:
            self._res.update(res)
            self._phys = {p for p in self._phys if ms.pending_restore(self._run_dir, p)}
            left = set(self._phys)
            done = [(ph, cb, {p: _final(self._res.get(p)) for p in ph})
                    for ph, cb in self._listeners if not (ph & left)]
            self._listeners = [(ph, cb) for ph, cb in self._listeners if ph & left]
            waiting = set().union(*[ph for ph, _cb in self._listeners]) if self._listeners else set()
            for p in list(self._res):           # settled and nobody waits for it: forget it
                if p not in self._phys and p not in waiting:
                    del self._res[p]
        for ph, cb, r in done:
            try:
                cb(ph, r)
            except Exception:
                pass

    def _loop(self) -> None:
        pause = None                            # asleep until there is work
        while True:
            woke = self._wake.wait(pause)
            self._wake.clear()
            with self._lock:
                last, work = self.closed, bool(self._phys)
            if work and woke and not last and pause is None:
                pause = LATE_FIRST_S            # new work: first retry after a short pause
                continue
            if work or last:
                self._attempt()
            if last:
                self._final_done.set()
                return
            with self._lock:
                work = bool(self._phys)
            pause = min((pause or LATE_FIRST_S) * 1.5, 60.0) if work else None


class _Run:
    """One supervisor run: its own process, lease, session id and stop flag."""

    def __init__(self, lease, cards, dwell_ms, rx=False, count=False):
        self.lease = lease
        self.cards = cards
        self.dwell_ms = int(dwell_ms)
        self.rx = bool(rx)                   # M3: AP announcements to the wardrive (frozen)
        self.count = bool(count)             # receive only for the live per-card AP tally
        self.obs_q = queue.Queue(maxsize=OBS_QUEUE_MAX)
        self.obs_dropped = 0
        self.session = os.urandom(4).hex()
        self.proc = None
        self.cancel = threading.Event()      # stop requested (possibly before the spawn)
        self.sent = False                    # the start request reached the supervisor
        self.drive_done = threading.Event()  # the start thread has published its result
        self.done = threading.Event()
        self.lock = threading.Lock()         # serialises writes to the supervisor's stdin


class MonitorSession:
    """status() is safe to call from the UI every frame; nothing here blocks."""

    def __init__(self, table: radio_lease.LeaseTable, msg=None, run_dir: str = ms.RUN_DIR,
                 late: LateRecovery = None):
        self._table = table
        self._msg = msg or (lambda t, l="raw": None)
        self._run_dir = run_dir
        self.late = late or LateRecovery(run_dir, self._msg)
        self._lock = threading.Lock()
        self._run = None
        self._closed = False
        self.on_obs = None                   # M3: on_obs(session, card, items), never on the reader
        self._st = {"state": "idle", "cards": {}, "error": "", "reason": "", "restored": [],
                    "failed": [], "session": "", "started": False, "results": {},
                    "cancelled": False, "outcome": None}

    # ---- state ----------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            st = dict(self._st)
            st["cards"] = {k: dict(v) for k, v in self._st["cards"].items()}
            return st

    def current_run(self):
        """The current (or last) run object - its .session, .lease, .proc, .done."""
        return self._run

    @property
    def active(self) -> bool:
        """A run exists that has not ended (starting, running or restoring)."""
        r = self._run
        return r is not None and not r.done.is_set()

    def _set(self, run, **kw):
        with self._lock:
            if self._run is run:             # only the CURRENT run may change the status
                self._st.update(kw)

    # ---- start / stop ---------------------------------------------------
    def start(self, cards: list, dwell_ms: int, rx: bool = False, count: bool = False) -> str:
        """Reserve `cards` ([{phy, mac, iface, driver, usb_port, freqs}]) and start a
        run in the background. `rx`: also hand AP announcements to on_obs (frozen
        for this run). `count`: receive anyway, only for the live per-card AP
        tally in the card status (nothing crosses the pipe, nothing is stored).
        '' = accepted (watch status()), else why not."""
        phys = [c["phy"] for c in cards]
        with self._lock:
            if self._closed:
                return "quitting"
            if self._run is not None and not self._run.done.is_set():
                return "the monitor is already running"
            try:
                lease = self._table.reserve(OWNER, phys)
            except radio_lease.Busy as e:
                return "%s is in use by %s" % (e.phy, e.owner)
            run = _Run(lease, cards, dwell_ms, rx=rx, count=count)
            self._run = run
            self._st = {"state": "starting", "cards": {}, "error": "", "reason": "", "restored": [],
                        "failed": [], "session": run.session, "started": False, "results": {},
                        "cancelled": False, "outcome": None}
        try:
            threading.Thread(target=self._drive, args=(run,), daemon=True, name="mon-run").start()
        except RuntimeError as e:            # no thread now: nothing started, undo the reservation
            with self._lock:
                if self._run is run:
                    self._st.update(state="failed", error="could not start: %s" % e)
            self._table.release(run.lease)
            run.done.set()
            return "could not start the monitor right now (%s) - try again" % e
        return ""

    def stop(self, run=None) -> None:
        """Ask for stop + restore. Never blocks; wait() waits for the result.
        `run`: only that run (a late stop must never hit a newer one)."""
        r = self._run
        if run is not None and r is not run:
            return
        if r is None or r.done.is_set():
            return
        r.cancel.set()
        with self._lock:
            if self._run is r and self._st["state"] in ("starting", "preparing", "running"):
                self._st["state"] = "stopping"
        self._close_stdin(r, send_stop=True)

    def shutdown(self) -> None:
        """Game quit: no new run may start; the current one is stopped."""
        with self._lock:
            self._closed = True
        self.stop()

    def wait(self, timeout: float) -> bool:
        """True when no run is left (cards restored or reported)."""
        r = self._run
        return r is None or r.done.wait(timeout)

    # ---- the run (background thread) ----------------------------------------
    @staticmethod
    def _close_stdin(r: _Run, send_stop: bool) -> None:
        p = r.proc
        if p is None:
            return
        def _do():
            with r.lock:
                try:
                    if send_stop and p.stdin and not p.stdin.closed:
                        p.stdin.write(json.dumps({"op": "stop"}) + "\n")
                        p.stdin.flush()
                except (OSError, ValueError):
                    pass
                try:
                    if p.stdin:
                        p.stdin.close()      # EOF: it restores whatever it did
                except (OSError, ValueError):
                    pass
        # not in the caller's thread: a write to a wedged pipe must not hold the UI/quit
        try:
            threading.Thread(target=_do, daemon=True).start()
        except RuntimeError:
            _do()                       # no thread now: a few bytes to a pipe, right here

    def _outcome(self, r: _Run, crashed: bool) -> tuple:
        """(kind, text, level) - what the player is told about the finished run,
        built from the per-card results only.
        kind: ok | cancelled | start_failed | stopped_early | needs_restore | crashed."""
        st = self._st
        restored = sorted(st.get("restored") or [])
        failed = st.get("failed") or []
        res = st.get("results") or {}
        gone = sorted(p for p, v in res.items() if v == "gone")
        other = sorted(p for p, v in res.items() if v == "elsewhere")

        def said(nothing: str) -> str:
            parts = []
            if restored:
                parts.append("%s restored as found" % ", ".join(restored))
            if gone:
                parts.append("%s unplugged" % ", ".join(gone))
            if other:
                parts.append("%s restored by another process - not verified" % ", ".join(other))
            return "; ".join(parts) or nothing
        if failed:
            why = next((c.get("last_error") for p, c in (st.get("cards") or {}).items()
                        if p in failed and c.get("last_error")), "") or st.get("error") or ""
            return ("needs_restore", "%s not restored yet%s - retrying in the background, the "
                    "card stays blocked until then" % (", ".join(failed), (": " + why) if why else ""),
                    "warn")
        if crashed:
            return ("crashed", "the radio supervisor ended unexpectedly - %s" % said("no card was changed"),
                    "warn")
        if st.get("cancelled"):
            return ("cancelled", "cancelled - %s" % said("nothing was changed"), "raw")
        if st.get("error") and not st.get("started"):
            return ("start_failed", "not started: %s%s" % (st["error"], (" - " + said("")) if said("") else ""),
                    "warn")
        if st.get("reason") and not r.cancel.is_set():
            return ("stopped_early", "test ended by itself: %s - %s" % (st["reason"], said("no card was changed")),
                    "warn")
        note = ("; %s" % st["reason"]) if st.get("reason") else ""
        return ("ok", "test stopped - %s%s" % (said("no card was changed"), note), "ok")

    def clear_outcome(self) -> None:
        """The player dismissed the last result ([R], a new start). A card that still
        waits for its restore keeps its message: that is not a past result."""
        with self._lock:
            if (self._st.get("outcome") or {}).get("kind") == "needs_restore":
                return
            self._st["outcome"] = None
            if self._st["state"] in ("failed",):
                self._st["state"] = "idle"

    def _finish(self, r: _Run, before_done=None, crashed: bool = False, **kw) -> None:
        pending = [p for p in r.lease.phys if ms.pending_restore(self._run_dir, p)]
        outcome = None
        with self._lock:
            if self._run is r:
                self._st.update(kw)
                # a card reported as not restored whose journal is gone by now was
                # settled by another process (e.g. a parallel --recover): no retry
                # waits for it, so it is shown as not verified - never as blocked
                vanished = [p for p in self._st["failed"] if p not in pending
                            and not ms.pending_restore(self._run_dir, p)]
                for p in vanished:
                    self._st["cards"].setdefault(p, {})["state"] = "elsewhere"
                if vanished:
                    self._st["results"] = dict(self._st.get("results") or {}, **{p: "elsewhere" for p in vanished})
                failed = sorted((set(self._st["failed"]) - set(vanished)) | set(pending))
                self._st["failed"] = failed
                kind, text, level = self._outcome(r, crashed)
                outcome = (text, level)
                self._st["outcome"] = {"kind": kind, "text": text, "t": time.time()}
                self._st["state"] = {"needs_restore": "needs_restore", "crashed": "failed",
                                     "start_failed": "failed"}.get(kind, "idle")
        if outcome:
            self._msg("[MON] " + outcome[0], outcome[1])
        try:
            if before_done is not None:       # e.g. hand leftovers to the background loop:
                before_done()                 # AFTER the status above, BEFORE 'done'
        except Exception as e:                # the journal stays; the next start recovers it
            self._set(r, error="background recovery not started: %s" % e)
        finally:
            self._table.release(r.lease)      # only now nobody touches the cards any more
            r.done.set()                      # (a pending journal still blocks every claim)

    def _start_obs_consumer(self, r: _Run) -> None:
        def live() -> bool:
            """Writes belong to a RUNNING test: none after its Stop or its end."""
            return not r.cancel.is_set() and not r.done.is_set()

        def consume():
            while True:
                try:
                    ev = r.obs_q.get(timeout=0.25)
                except queue.Empty:
                    if r.done.is_set():
                        return
                    continue
                cb = self.on_obs
                if cb is None or not live():
                    r.obs_dropped += len(ev.get("items") or [])   # stopped / ended: not written
                    continue
                try:
                    cb(r.session, str(ev.get("card", "")), ev["items"], live)
                except Exception as e:           # a bad batch never stops the consumer
                    self._msg("[MON] observation not stored: %s" % e, "warn")
        try:
            threading.Thread(target=consume, daemon=True, name="mon-obs").start()
        except RuntimeError as e:
            r.rx = False                          # no consumer: no receive asked for
            self._msg("[MON] receive off: %s" % e, "warn")

    def _drive(self, r: _Run) -> None:
        try:
            self._drive_inner(r)
        finally:
            r.drive_done.set()

    def _drive_inner(self, r: _Run) -> None:
        if r.cancel.is_set():
            self._finish(r, cancelled=True)
            return
        try:
            ms.ensure_run_dir(self._run_dir)
            log = open(os.path.join(self._run_dir, "supervisor.log"), "ab")
        except OSError as e:
            self._finish(r, error="cannot prepare %s: %s" % (self._run_dir, e))
            return
        try:
            with r.lock:
                if r.cancel.is_set():
                    log.close()
                    self._finish(r, cancelled=True)
                    return
                r.proc = subprocess.Popen(
                    [sys.executable, "-I", "-c", _BOOT, _REPO],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                    text=True, bufsize=1, close_fds=True, start_new_session=True,
                    env={"PATH": ":".join(ms.TRUSTED_BIN), "LC_ALL": "C", "LANG": "C"})
        except OSError as e:
            log.close()
            self._finish(r, error="could not start the radio supervisor: %s" % e)
            return
        log.close()
        events = queue.Queue()
        try:
            threading.Thread(target=self._read, args=(r, events), daemon=True).start()
        except RuntimeError as e:
            # no reader: nothing was sent yet, so the supervisor changed nothing - end it
            try:
                r.proc.kill()
                r.proc.wait(5)
            except (OSError, subprocess.SubprocessError):
                pass
            self._finish(r, error="could not start: %s - try again" % e)
            return
        try:
            threading.Thread(target=self._watch_stuck, args=(r,), daemon=True).start()
        except RuntimeError:
            pass                              # only the hang guard is missing; the run works
        try:
            ev = events.get(timeout=HELLO_TIMEOUT_S)
        except queue.Empty:
            ev = None
        if not ev or ev.get("ev") != "hello":
            # it never got a start request, so it cannot have changed a card: end it
            self._set(r, error="the radio supervisor did not start (see %s/supervisor.log)" % self._run_dir)
            self._close_stdin(r, send_stop=False)
            try:
                r.proc.kill()
            except OSError:
                pass
        else:
            payload = {"op": "start", "session": r.session,
                       "cards": [dict(c, dwell_ms=r.dwell_ms) for c in r.cards]}
            if r.rx:
                self._start_obs_consumer(r)      # first: no receive without its consumer
            if r.rx or r.count:
                payload["rx"] = True             # receive on: the live AP tally runs
                if not r.rx:
                    payload["obs"] = False       # count only: observations stay in the helper
            with r.lock:
                try:
                    if not r.cancel.is_set():
                        r.sent = True        # from here on it may change cards
                        r.proc.stdin.write(json.dumps(payload) + "\n")
                        r.proc.stdin.flush()
                except (OSError, ValueError):
                    self._set(r, error="lost the radio supervisor")
            if r.cancel.is_set():
                self._close_stdin(r, send_stop=True)
        # the reader thread finishes the run when the process has ended

    def _watch_stuck(self, r: _Run) -> None:
        """Independent of the stdout reader: a supervisor that has not ended
        STUCK_KILL_S after a stop is wedged (each of its commands has a timeout) -
        end it; the reader then restores from its journal."""
        while not r.cancel.wait(1.0):
            if r.done.is_set():
                return                       # ended without a stop: nothing to watch
        if r.done.wait(STUCK_KILL_S):
            return
        p = r.proc
        if p is not None and p.poll() is None:
            self._msg("[MON] the radio supervisor hangs - restoring from its journal", "warn")
            try:
                p.kill()
            except OSError:
                pass

    def _settled(self, r: _Run, phys, results=None) -> None:
        """The background recovery settled `phys` (put back, or unplugged
        meanwhile): update that run's status."""
        results = results or {}
        fin = {p: _final(results.get(p, "restored")) for p in phys}
        gone = sorted(p for p in phys if fin[p] == "gone")
        other = sorted(p for p in phys if fin[p] == "elsewhere")
        back = sorted(p for p in phys if fin[p] == "restored")
        same = sorted(p for p in phys if fin[p] == "untouched")
        text = "; ".join(x for x in ("%s restored as found (after a retry)" % ", ".join(back) if back else "",
                                     "%s was not changed" % ", ".join(same) if same else "",
                                     "%s unplugged before it was restored" % ", ".join(gone) if gone else "",
                                     "%s restored by another process - not verified" % ", ".join(other)
                                     if other else "")
                         if x)
        with self._lock:
            if self._run is r:
                self._st["failed"] = [p for p in self._st.get("failed", []) if p not in phys]
                self._st["restored"] = sorted(set(self._st.get("restored") or []) | set(back))
                self._st["results"] = dict(self._st.get("results") or {}, **fin)   # one source of truth
                for p in phys:
                    self._st["cards"].setdefault(p, {})["state"] = fin[p]
                if self._st["state"] == "needs_restore" and not self._st["failed"]:
                    self._st["state"] = "idle"
                    self._st["outcome"] = {"kind": "ok", "t": time.time(), "text": text}
                elif self._st["failed"]:            # some still wait: say which, right now
                    kind, otext, _lvl = self._outcome(r, False)
                    self._st["outcome"] = {"kind": kind, "text": otext, "t": time.time()}
        self._msg("[MON] " + text, "ok" if not (gone or other) else "warn")

    def _read(self, r: _Run, events: queue.Queue) -> None:
        proc = r.proc
        clean = False
        try:
            for ln in proc.stdout:
                try:
                    ev = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue                  # not an event object: ignore, never crash the reader
                kind = ev.get("ev")
                if kind == "hello":
                    events.put(ev)
                    continue
                if ev.get("session") != r.session:
                    continue                  # not this run's event
                if kind == "obs":
                    if r.rx and isinstance(ev.get("items"), list):
                        try:
                            r.obs_q.put_nowait(ev)   # never block the reader on the loot write
                        except queue.Full:
                            r.obs_dropped += len(ev["items"])
                    continue
                if kind == "state":
                    with self._lock:
                        if self._run is r:
                            self._st["cards"] = ev.get("cards") or {}
                            if isinstance(ev.get("rx"), dict):
                                self._st["rx"] = dict(ev["rx"], game_dropped=r.obs_dropped)
                            if self._st["state"] == "starting":
                                self._st["state"] = "preparing"
                elif kind == "ready":
                    with self._lock:
                        if self._run is r and self._st["state"] in ("starting", "preparing"):
                            self._st["state"] = "running"
                elif kind == "stopped":
                    clean = True
                    with self._lock:
                        if self._run is r:
                            for p, res in (ev.get("results") or {}).items():
                                if res in ("gone", "restored", "needs_restore"):
                                    self._st["cards"].setdefault(p, {})["state"] = res
                            self._st.update(restored=ev.get("restored") or [],
                                            failed=ev.get("failed") or [],
                                            reason=ev.get("reason") or "",
                                            results=ev.get("results") or {},
                                            cancelled=bool(ev.get("cancelled")),
                                            started=bool(ev.get("started")),
                                            error=ev.get("error") or self._st.get("error", ""))
        except (OSError, ValueError):
            pass
        events.put({})                        # wake a start still waiting for hello
        while proc.poll() is None:            # still restoring: the cards stay reserved
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._set(r, state="stopping")
        r.drive_done.wait(HELLO_TIMEOUT_S + 5)   # the start thread publishes its error first
        touched = [p for p in r.lease.phys if ms.pending_restore(self._run_dir, p)]
        crashed = r.sent and (not clean or proc.returncode not in (0, 1, 2))
        if r.sent and (crashed or touched):
            # the supervisor died, OR ended leaving a card to restore (e.g. one read
            # timed out): restore from the journals here. A tool of a dead supervisor
            # may still hold the card lock for a moment - retry briefly.
            end = time.monotonic() + RECOVER_RETRY_S
            res = {}                          # phy -> restored / gone / ... (last word wins)
            while True:
                try:
                    notes = ms.recover_orphans(run_dir=self._run_dir, results=res)
                except Exception as e:
                    notes = ["radio recovery failed: %s" % e]
                for n in notes:
                    self._msg("[MON] " + n, "warn")
                left = [p for p in r.lease.phys if ms.pending_restore(self._run_dir, p)]
                if not left or time.monotonic() >= end:
                    break
                time.sleep(0.5)
            settled = set(touched) - set(left)
            fin = {p: _final(res.get(p)) for p in settled}
            unplugged = sorted(p for p in settled if fin[p] == "gone")
            other = sorted(p for p in settled if fin[p] == "elsewhere")
            back = sorted(p for p in settled if fin[p] == "restored")
            with self._lock:
                if self._run is r and crashed:  # do not show the last pre-crash card states
                    prev = self._st.get("cards") or {}
                    new = {}
                    for p in r.lease.phys:
                        was = prev.get(p, {})
                        if p not in touched and was.get("state") in ("restored", "needs_restore"):
                            new[p] = was     # already settled before the crash: keep that
                            continue
                        new[p] = {"state": "needs_restore" if p in left else
                                  fin[p] if p in fin else "untouched",
                                  "last_error": "", "freq": 0, "hops": 0, "mon": "",
                                  "errors": 0, "reason": "", "freqs": []}
                    self._st["cards"] = new
                elif self._run is r:            # clean end: keep the supervisor's own words
                    for p in left:
                        self._st["cards"].setdefault(p, {})["state"] = "needs_restore"
                    for p, f in fin.items():
                        self._st["cards"].setdefault(p, {})["state"] = f
                if self._run is r:              # results and card states from the SAME word
                    self._st["results"] = dict(self._st.get("results") or {}, **fin,
                                               **{p: "needs_restore" for p in left})
            # leftovers (e.g. NetworkManager away for longer) go to the background
            # loop after the status is written and BEFORE the run counts as done: a
            # quit waiting for the run always finds them in the loop, and the loop's
            # result can never be overwritten by this (older) status
            def hand(r=r, left=left):
                for p in left:                   # one by one: each card reported when it is back
                    self.late.watch([p], lambda ph, res, r=r: self._settled(r, ph, res))
            hand = hand if left else None
            if not crashed:
                restored = sorted((set(self._st.get("restored") or []) | set(back)) - set(unplugged) - set(other))
                self._finish(r, before_done=hand, restored=restored, failed=left)
            else:
                self._finish(r, before_done=hand, crashed=True, restored=back)
            return
        self._finish(r)

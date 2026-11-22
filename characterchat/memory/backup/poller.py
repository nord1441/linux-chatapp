"""Decides when the backup/pull cycle runs while the app is open (nothing runs after the app closes)."""

import threading

from characterchat.memory.recorder import DONE, RETRY
from characterchat.util import log, run_async


def _default_timer(seconds, fn):
    t = threading.Timer(seconds, fn)
    t.daemon = True
    t.start()
    return t


def _default_runner(fn):
    run_async(fn)


class BackupPoller:
    """Calls `cycle()` (returns DONE or RETRY; an exception counts as RETRY) on a worker thread, never two at once.

    `set_enabled(on)` means "backup is on" and is decided by the container, not "backup AND pull": with pull off, a
    RETRY from sync_all (a transient Notion failure) must still be re-run, and sync_all does no network work when
    nothing is dirty and pull is off, so polling while backup is on is cheap. The poller only calls what it is given.

    Cadence: when enabled it runs once at once, and again at once whenever the window becomes active. While the window
    is active it runs every `interval_active`; each RETRY doubles that up to `max_interval`, DONE resets it. While the
    app runs but the window is not active it runs every `interval_inactive`; that is already larger than the backoff
    ceiling, so after a RETRY the larger of the two applies. The next timer is armed only after a cycle ends.
    set_active / set_enabled / stop are thread-safe and never block on a running cycle.
    """

    def __init__(self, cycle, interval_active=20.0, interval_inactive=900.0, max_interval=300.0,
                 timer_factory=_default_timer, runner=_default_runner):
        self._cycle = cycle
        self._interval_active = interval_active
        self._interval_inactive = interval_inactive
        self._max_interval = max_interval
        self._timer_factory = timer_factory
        self._runner = runner
        self._lock = threading.Lock()
        self._enabled = False
        self._active = False
        self._stopped = False
        self._running = False
        self._rerun = False
        self._backoff = interval_active
        self._timer = None
        self._token = 0

    def set_enabled(self, on):
        on = bool(on)
        with self._lock:
            if self._stopped or on == self._enabled:
                return
            self._enabled = on
            if on:
                start = self._begin_now_locked()
            else:
                self._cancel_locked()
                self._rerun = False
                start = False
        if start:
            self._runner(self._run)

    def set_active(self, is_window_active):
        on = bool(is_window_active)
        with self._lock:
            if self._stopped or on == self._active:
                return
            self._active = on
            if not self._enabled:
                return
            if on:
                start = self._begin_now_locked()
            else:
                start = False
                if not self._running:
                    self._arm_locked(self._wait_locked())
        if start:
            self._runner(self._run)

    def stop(self):
        with self._lock:
            self._stopped = True
            self._enabled = False
            self._rerun = False
            self._cancel_locked()

    def _begin_now_locked(self):
        """A fresh start (enabled / window active): reset the backoff and run now unless a cycle is in flight."""
        self._backoff = self._interval_active
        self._cancel_locked()
        if self._running:
            self._rerun = True
            return False
        self._running = True
        return True

    def _wait_locked(self):
        if self._active:
            return self._backoff
        return max(self._interval_inactive, self._backoff)

    def _cancel_locked(self):
        self._token += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm_locked(self, seconds):
        self._cancel_locked()
        token = self._token
        self._timer = self._timer_factory(seconds, lambda: self._on_timer(token))

    def _on_timer(self, token):
        with self._lock:
            if token != self._token or self._stopped or not self._enabled or self._running:
                return
            self._timer = None
            self._running = True
        self._runner(self._run)

    def _run(self):
        try:
            result = self._cycle()
        except Exception as e:  # noqa: BLE001 - a failed cycle is a RETRY; never log its text
            log("backup", f"cycle failed: {type(e).__name__}")
            result = RETRY
        with self._lock:
            self._running = False
            if result == RETRY:
                self._backoff = min(self._backoff * 2, self._max_interval)
            else:
                self._backoff = self._interval_active
            if self._stopped or not self._enabled:
                return
            if self._rerun:
                self._rerun = False
                self._running = True
                again = True
            else:
                again = False
                self._arm_locked(self._wait_locked())
        if again:
            self._runner(self._run)

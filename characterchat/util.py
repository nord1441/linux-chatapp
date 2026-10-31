"""Small threading / notification helpers shared by every layer (no GTK imports at module level)."""

import threading
import traceback
import sys


def log(tag, message):
    """Diagnostic log line on stderr. Callers never pass secrets or raw exception texts."""
    print(f"[{tag}] {message}", file=sys.stderr, flush=True)


_dispatcher = None


def set_main_dispatcher(fn):
    """Installs how callbacks reach the UI thread (GLib.idle_add in the app; None = call directly, for tests)."""
    global _dispatcher
    _dispatcher = fn


def on_main(fn, *args):
    """Runs fn(*args) on the UI thread (or right away when no dispatcher is installed)."""
    if _dispatcher is None:
        fn(*args)
        return

    def run():
        try:
            fn(*args)
        except Exception:
            traceback.print_exc()
        return False

    _dispatcher(run)


def run_async(work, on_done=None, on_error=None):
    """Runs work() on a daemon thread; on_done(result) / on_error(exc) are delivered on the UI thread."""

    def body():
        try:
            result = work()
        except Exception as e:  # noqa: BLE001 - reported to the caller, never shown raw
            if on_error is not None:
                on_main(on_error, e)
            else:
                log("async", f"background task failed: {type(e).__name__}")
            return
        if on_done is not None:
            on_main(on_done, result)

    t = threading.Thread(target=body, daemon=True)
    t.start()
    return t


class Observable:
    """A list of listeners called with the emitted value. Listeners run on the emitting thread."""

    def __init__(self):
        self._listeners = []
        self._lock = threading.Lock()

    def connect(self, fn):
        with self._lock:
            self._listeners.append(fn)
        return fn

    def disconnect(self, fn):
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def emit(self, *args):
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(*args)
            except Exception:
                traceback.print_exc()


class CancelToken:
    """Cooperative cancellation: closes registered resources (HTTP responses) when cancelled."""

    def __init__(self):
        self._cancelled = threading.Event()
        self._closers = []
        self._lock = threading.Lock()

    @property
    def cancelled(self):
        return self._cancelled.is_set()

    def cancel(self):
        self._cancelled.set()
        with self._lock:
            closers, self._closers = self._closers, []
        for c in closers:
            try:
                c()
            except Exception:
                pass

    def on_cancel(self, closer):
        with self._lock:
            if not self._cancelled.is_set():
                self._closers.append(closer)
                return
        closer()

    def remove(self, closer):
        with self._lock:
            if closer in self._closers:
                self._closers.remove(closer)

    def check(self):
        if self.cancelled:
            raise Cancelled()


class Cancelled(Exception):
    """The caller cancelled the operation (never shown to the user)."""


class Timer:
    """A cancellable one-shot timer whose callback runs on the UI thread."""

    def __init__(self, seconds, fn):
        self._t = threading.Timer(seconds, lambda: on_main(fn))
        self._t.daemon = True
        self._t.start()

    def cancel(self):
        self._t.cancel()


def cut_codepoints(s, n):
    """First n code points of s."""
    return s if len(s) <= n else s[:n]

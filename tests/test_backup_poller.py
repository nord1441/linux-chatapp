import threading
import unittest

from characterchat.memory.backup.poller import BackupPoller
from characterchat.memory.recorder import DONE, RETRY


class FakeClock:
    """Virtual time: timers fire when advance() passes their due time."""

    def __init__(self):
        self.now = 0.0
        self.timers = []

    def factory(self, seconds, fn):
        t = _FakeTimer(self.now + seconds, fn)
        self.timers.append(t)
        return t

    def advance(self, seconds):
        end = self.now + seconds
        while True:
            due = sorted((t for t in self.timers if not t.cancelled and not t.fired and t.due <= end), key=lambda t: t.due)
            if not due:
                break
            t = due[0]
            self.now = t.due
            t.fired = True
            t.fn()
        self.now = end

    def pending(self):
        return [t for t in self.timers if not t.cancelled and not t.fired]


class _FakeTimer:
    def __init__(self, due, fn):
        self.due, self.fn, self.cancelled, self.fired = due, fn, False, False

    def cancel(self):
        self.cancelled = True


def inline(fn):
    fn()


class Harness:
    def __init__(self, results=None, runner=inline, **kw):
        self.clock = FakeClock()
        self.calls = []
        self.results = list(results or [])
        self.default = DONE
        self.poller = BackupPoller(self._cycle, timer_factory=self.clock.factory, runner=runner, **kw)

    def _cycle(self):
        self.calls.append(self.clock.now)
        r = self.results.pop(0) if self.results else self.default
        if isinstance(r, Exception):
            raise r
        return r


class BackupPollerTest(unittest.TestCase):
    def test_nothing_runs_until_enabled(self):
        h = Harness()
        h.poller.set_active(True)
        h.clock.advance(100)
        self.assertEqual(h.calls, [])
        h.poller.set_enabled(True)
        self.assertEqual(h.calls, [100.0])

    def test_active_runs_at_once_then_every_20_seconds(self):
        h = Harness()
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.clock.advance(60)
        self.assertEqual(h.calls, [0.0, 20.0, 40.0, 60.0])

    def test_enabled_without_active_polls_slowly(self):
        h = Harness()
        h.poller.set_enabled(True)
        self.assertEqual(h.calls, [0.0])
        h.clock.advance(899)
        self.assertEqual(len(h.calls), 1)
        h.clock.advance(1)
        self.assertEqual(h.calls, [0.0, 900.0])

    def test_inactive_then_active_again_runs_at_once(self):
        h = Harness()
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.clock.advance(5)
        h.poller.set_active(False)
        h.clock.advance(100)
        self.assertEqual(h.calls, [0.0])
        h.clock.advance(800)  # 900 after the cycle at 0... rearmed at 5 -> due 905
        self.assertEqual(h.calls, [0.0, 905.0])
        h.poller.set_active(True)
        self.assertEqual(h.calls, [0.0, 905.0, 905.0])
        h.clock.advance(20)
        self.assertEqual(h.calls[-1], 925.0)

    def test_set_active_true_when_already_active_does_not_rerun(self):
        h = Harness()
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.poller.set_active(True)
        self.assertEqual(h.calls, [0.0])

    def test_disabled_stops_and_reenabling_runs_at_once(self):
        h = Harness()
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.poller.set_enabled(False)
        h.clock.advance(200)
        self.assertEqual(h.calls, [0.0])
        self.assertEqual(h.clock.pending(), [])
        h.poller.set_enabled(True)
        self.assertEqual(h.calls, [0.0, 200.0])

    def test_retry_doubles_up_to_300_and_done_resets(self):
        h = Harness(results=[RETRY] * 6 + [DONE])
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.clock.advance(2000)
        gaps = [b - a for a, b in zip(h.calls, h.calls[1:])]
        self.assertEqual(gaps[:7], [40, 80, 160, 300, 300, 300, 20])
        self.assertEqual(gaps[7], 20)

    def test_exception_counts_as_retry(self):
        h = Harness(results=[RuntimeError("x"), RuntimeError("x"), DONE])
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.clock.advance(1000)
        gaps = [b - a for a, b in zip(h.calls, h.calls[1:])]
        self.assertEqual(gaps[:3], [40, 80, 20])

    def test_ten_minutes_of_retry_makes_at_most_six_calls(self):
        h = Harness()
        h.default = RETRY
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.clock.advance(600)
        self.assertLessEqual(len(h.calls), 6)

    def test_inactive_retry_keeps_the_larger_interval(self):
        h = Harness(results=[RETRY])
        h.poller.set_enabled(True)
        h.clock.advance(900)
        self.assertEqual(h.calls, [0.0, 900.0])
        h.clock.advance(900)
        self.assertEqual(h.calls[-1], 1800.0)

    def test_retry_backoff_is_kept_when_window_goes_inactive_then_active_resets_on_done(self):
        h = Harness(results=[RETRY, RETRY])
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.clock.advance(40)  # calls at 0, 40; next due 40+80
        h.poller.set_active(False)
        h.clock.advance(900)
        self.assertEqual(h.calls, [0.0, 40.0, 940.0])

    def test_stop_cancels_everything(self):
        h = Harness()
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.poller.stop()
        h.clock.advance(1000)
        self.assertEqual(h.calls, [0.0])
        h.poller.set_enabled(True)
        h.poller.set_active(False)
        h.poller.set_active(True)
        self.assertEqual(h.calls, [0.0])

    def test_set_active_during_a_cycle_does_not_overlap_and_reruns_once(self):
        pending = []
        h = Harness(runner=pending.append)
        concurrent = []
        running = [0]
        orig = h._cycle

        def cycle():
            running[0] += 1
            concurrent.append(running[0])
            try:
                return orig()
            finally:
                running[0] -= 1

        h.poller._cycle = cycle
        h.poller.set_enabled(True)
        h.poller.set_active(True)  # cycle 1 queued (runs inactive-> flips active)
        job = pending.pop(0)
        h.poller.set_active(False)
        h.poller.set_active(True)
        self.assertEqual(pending, [])  # nothing started while running
        job()
        self.assertEqual(len(pending), 1)  # one immediate follow-up
        pending.pop(0)()
        self.assertEqual(max(concurrent), 1)
        self.assertEqual(len(h.calls), 2)

    def test_stop_during_a_cycle_arms_no_timer(self):
        pending = []
        h = Harness(runner=pending.append)
        h.poller.set_active(True)
        h.poller.set_enabled(True)
        h.poller.stop()
        pending.pop(0)()
        self.assertEqual(h.clock.pending(), [])

    def test_calls_the_cycle_whatever_the_container_passes(self):
        # set_enabled means "backup is on"; the container decides, the poller just polls the cycle it was given.
        h = Harness()
        h.poller.set_enabled(True)
        self.assertEqual(len(h.calls), 1)

    def test_default_runner_runs_cycle_on_a_worker_thread(self):
        clock = FakeClock()
        done = threading.Event()
        seen = []

        def cycle():
            seen.append(threading.current_thread())
            done.set()
            return DONE

        p = BackupPoller(cycle, timer_factory=clock.factory)
        p.set_enabled(True)
        self.assertTrue(done.wait(5))
        self.assertIsNot(seen[0], threading.main_thread())
        p.stop()


if __name__ == "__main__":
    unittest.main()

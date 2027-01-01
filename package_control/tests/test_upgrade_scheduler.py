import threading
import unittest
from unittest import mock

import sublime

from .. import package_cleanup
from ..automatic_upgrader import AutomaticUpgradeScheduler


class FakeTimer:
    """
    A replacement of ``sublime.set_timeout_async``, which fires on demand
    """

    def __init__(self):
        self.calls = []

    def __call__(self, callback, delay=0):
        self.calls.append((callback, delay))

    @property
    def delays(self):
        return [delay for _, delay in self.calls]

    def fire(self):
        callback, _ = self.calls.pop(0)
        return callback()


class FakeUpgrader:
    """
    Stands in for all ``AutomaticUpgrader`` instances the scheduler creates
    """

    def __init__(self):
        self.calls = []
        self.attempt = None
        self.attempted = None
        self.fail = False
        self.started = threading.Event()
        self.proceed = threading.Event()
        self.proceed.set()

    def run(self, periodic=False, last_attempt=None):
        self.calls.append((periodic, last_attempt))
        self.attempted = self.attempt
        self.started.set()
        self.proceed.wait(5)
        if self.fail:
            raise RuntimeError('expected by test')


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.upgrader = FakeUpgrader()
        self.timer = FakeTimer()
        self.scheduler = AutomaticUpgradeScheduler(
            create_upgrader=lambda: self.upgrader, set_timeout=self.timer, poll_seconds=600
        )

    def fire(self):
        thread = self.timer.fire()
        if thread:
            thread.join(5)

    def test_uses_st_async_timer_by_default(self):
        self.assertIs(sublime.set_timeout_async, AutomaticUpgradeScheduler().set_timeout)

    def test_start_schedules_initial_run_once(self):
        self.scheduler.start()
        self.scheduler.start()
        self.assertEqual([0], self.timer.delays)

    def test_initial_run_is_followed_by_periodic_ones(self):
        self.scheduler.start()
        self.fire()
        self.assertEqual([600000], self.timer.delays)
        self.fire()
        self.assertEqual([(False, None), (True, None)], self.upgrader.calls)
        self.assertEqual([600000], self.timer.delays)

    def test_remembers_last_attempt(self):
        self.upgrader.attempt = 1000
        self.scheduler.check(periodic=False)
        # a run without attempt doesn't forget the previous one
        self.upgrader.attempt = None
        self.scheduler.check()
        self.scheduler.check()
        self.assertEqual([(False, None), (True, 1000), (True, 1000)], self.upgrader.calls)

    def test_failed_attempt_is_remembered(self):
        self.upgrader.attempt = 1000
        self.upgrader.fail = True
        with mock.patch('traceback.print_exc') as print_exc:
            self.scheduler.check()
        print_exc.assert_called_once_with()
        self.assertEqual(1000, self.scheduler.last_attempt)

    def test_timer_thread_is_not_blocked(self):
        # the next tick is scheduled after the run finished
        self.upgrader.proceed.clear()
        self.scheduler.start()
        thread = self.timer.fire()
        self.assertTrue(self.upgrader.started.wait(5))
        self.assertEqual([], self.timer.delays)
        self.upgrader.proceed.set()
        thread.join(5)
        self.assertEqual([600000], self.timer.delays)

    def test_stopped_before_first_call(self):
        self.scheduler.start()
        self.scheduler.stop()
        self.fire()
        self.assertEqual([], self.upgrader.calls)
        self.assertEqual([], self.timer.delays)

    def test_stop_does_not_interrupt_a_running_upgrade(self):
        self.upgrader.proceed.clear()
        self.scheduler.start()
        thread = self.timer.fire()
        self.assertTrue(self.upgrader.started.wait(5))
        self.scheduler.stop()
        self.upgrader.proceed.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual([], self.timer.delays)

    def test_stays_stopped(self):
        self.scheduler.stop()
        self.scheduler.start()
        self.assertEqual([], self.timer.delays)


class CleanupTests(unittest.TestCase):
    def test_scheduler_starts_after_cleanup(self):
        calls = []
        cleaner = package_cleanup.PackageCleanup.__new__(package_cleanup.PackageCleanup)
        cleaner.cleanup = lambda: calls.append('cleanup')
        with mock.patch.object(package_cleanup, 'upgrade_scheduler') as scheduler:
            scheduler.start.side_effect = lambda: calls.append('start')
            cleaner.run()
        self.assertEqual(['cleanup', 'start'], calls)

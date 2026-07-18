import asyncio
from unittest import mock

import unittesting

from .. import package_cleanup
from ..automatic_upgrader import AutomaticUpgradeScheduler


class FakeUpgrader:
    """
    Stands in for all ``AutomaticUpgrader`` instances the scheduler creates
    """

    def __init__(self):
        self.calls = []
        self.attempt = None
        self.attempted = None
        self.fail = False
        self.gate = None

    async def run(self, periodic=False, last_attempt=None):
        self.calls.append((periodic, last_attempt))
        self.attempted = self.attempt
        if self.gate:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("expected by test")


class SchedulerTests(unittesting.AsyncTestCase):
    def setUp(self):
        self.upgrader = FakeUpgrader()
        self.scheduler = AutomaticUpgradeScheduler(create_upgrader=lambda: self.upgrader, poll_seconds=0.01)
        self.addCleanup(self.scheduler.stop)

    async def finish(self, future):
        await asyncio.wait_for(asyncio.wrap_future(future), 5)

    async def test_initial_run_is_followed_by_periodic_ones(self):
        future = self.scheduler.start()
        self.assertIs(future, self.scheduler.start())
        await asyncio.sleep(0.05)
        self.scheduler.stop()
        await self.finish(future)
        self.assertEqual((False, None), self.upgrader.calls[0])
        self.assertGreater(len(self.upgrader.calls), 1)
        self.assertEqual({(True, None)}, set(self.upgrader.calls[1:]))

    async def test_remembers_last_attempt(self):
        self.upgrader.attempt = 1000
        await self.scheduler.check(periodic=False)
        # a run without attempt doesn't forget the previous one
        self.upgrader.attempt = None
        await self.scheduler.check()
        await self.scheduler.check()
        self.assertEqual([(False, None), (True, 1000), (True, 1000)], self.upgrader.calls)

    async def test_failed_attempt_is_remembered(self):
        self.upgrader.attempt = 1000
        self.upgrader.fail = True
        with mock.patch("traceback.print_exc") as print_exc:
            await self.scheduler.check()
        print_exc.assert_called_once_with()
        self.assertEqual(1000, self.scheduler.last_attempt)

    async def test_no_periodic_run_before_initial_run_finished(self):
        self.upgrader.gate = asyncio.Event()
        future = self.scheduler.start()
        await asyncio.sleep(0.05)
        self.assertEqual(1, len(self.upgrader.calls))
        self.scheduler.stop()
        self.upgrader.gate.set()
        # stopping doesn't interrupt the running upgrade
        await self.finish(future)
        self.assertEqual(1, len(self.upgrader.calls))

    async def test_stopped_before_initial_run(self):
        future = self.scheduler.start()
        self.scheduler.stop()
        await self.finish(future)
        self.assertEqual([], self.upgrader.calls)

    async def test_stays_stopped(self):
        self.scheduler.stop()
        self.assertIsNone(self.scheduler.start())


class CleanupTests(unittesting.AsyncTestCase):
    async def test_scheduler_starts_after_cleanup(self):
        calls = []

        async def cleanup():
            calls.append("cleanup")

        cleaner = package_cleanup.PackageCleanup.__new__(package_cleanup.PackageCleanup)
        cleaner.cleanup = cleanup
        with mock.patch.object(package_cleanup, "upgrade_scheduler") as scheduler:
            scheduler.start.side_effect = lambda: calls.append("start")
            await cleaner.run()
        self.assertEqual(["cleanup", "start"], calls)

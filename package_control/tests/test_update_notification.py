import unittest
import os
import tempfile
from unittest import mock

from .. import automatic_upgrader
from ..automatic_upgrader import (
    AutomaticUpgradeScheduler,
    AutomaticUpgrader,
    InstallUpdates,
    NotifyUpdates,
    update_strategy_for,
    upgrade_mode,
)
from ..update_notification import STATUS_KEY, PendingUpdates, UpdateNotification, UpdateStatusBar
from ._fakes import FRESH, OLD, FakeView, fake_manager, fake_runner, package, release


class NotificationTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "pending_updates.json")
        self.view = FakeView()
        self.notification = self.new_notification()

    def new_notification(self):
        return UpdateNotification(PendingUpdates(self.path), UpdateStatusBar(lambda: [self.view]))

    @property
    def status(self):
        return self.view.status.get(STATUS_KEY)


class UpdateNotificationTests(NotificationTestCase):
    def test_publish_counts_packages(self):
        self.notification.publish(["a"])
        self.assertEqual("Package Control: 1 package update available", self.status)
        self.notification.publish(["a", "b"])
        self.assertEqual("Package Control: 2 package updates available", self.status)

    def test_publish_nothing_clears_status(self):
        self.notification.publish(["a"])
        self.notification.publish([])
        self.assertIsNone(self.status)

    def test_new_views_receive_status(self):
        self.notification.publish(["a"])
        view = FakeView()
        self.notification.status_bar.apply(view)
        self.assertIn(STATUS_KEY, view.status)

    def test_discard_updates_count(self):
        self.notification.publish(["a", "b"])
        self.notification.discard(["a"])
        self.assertEqual("Package Control: 1 package update available", self.status)
        self.notification.discard(["b"])
        self.assertIsNone(self.status)

    def test_restore_after_restart_skips_removed_packages(self):
        self.notification.publish(["a", "b"])
        self.view.status.clear()
        self.new_notification().restore(installed={"a"})
        self.assertEqual("Package Control: 1 package update available", self.status)

    def test_broken_store_is_empty(self):
        for content in ("{", '{"a": 1}', "5"):
            with open(self.path, "w") as fobj:
                fobj.write(content)
            self.assertEqual(set(), PendingUpdates(self.path).load())
            self.assertFalse(PendingUpdates(self.path).is_known())

    def test_no_updates_differ_from_unknown_updates(self):
        self.assertFalse(self.notification.is_known())
        self.notification.publish([])
        self.assertTrue(self.notification.is_known())
        self.notification.publish(["a"])
        self.notification.clear()
        self.assertFalse(self.notification.is_known())
        self.assertIsNone(self.status)
        # nothing to forget
        self.notification.clear()


class UpdateStrategyTests(NotificationTestCase):
    def test_upgrade_mode(self):
        for value, expected in (
            (None, "disabled"),
            (False, "disabled"),
            ("disabled", "disabled"),
            (True, "install"),
            ("install", "install"),
            ("notify", "notify"),
            # an unknown value must not modify packages
            ("notfy", "notify"),
            (["install"], "notify"),
        ):
            self.assertEqual(expected, upgrade_mode({"auto_upgrade": value}), repr(value))

    def test_strategy_selection(self):
        for value, expected in ((True, InstallUpdates), ("notify", NotifyUpdates), (False, type(None))):
            strategy = update_strategy_for({"auto_upgrade": value}, self.notification)
            self.assertIsInstance(strategy, expected)

    def test_notify_reports_without_installing(self):
        manager = fake_manager(
            installed={"a": "1.0.0", "b": "1.0.0", "c": "1.0.0"},
            packages=[package(n, release("2.0.0", OLD)) for n in "abc"],
            settings={"auto_upgrade_ignore": ["c"]},
        )
        runner = fake_runner(manager, self.notification)
        self.assertTrue(NotifyUpdates(self.notification).run(runner, None))
        self.assertEqual({"a", "b"}, PendingUpdates(self.path).load())
        self.assertEqual([], manager.downloads)

    def test_notify_keeps_pending_updates_when_offline(self):
        self.notification.publish(["a"])
        runner = fake_runner(fake_manager(), self.notification)
        NotifyUpdates(self.notification).run(runner, None)
        self.assertEqual({"a"}, PendingUpdates(self.path).load())

    def test_upgrading_discards_successful_packages_only(self):
        manager = fake_manager(
            installed={"a": "1.0.0", "b": "1.0.0"},
            packages=[package(n, release("2.0.0", OLD)) for n in "ab"],
        )

        def install_package(name, unattended=False):
            return name == "a"

        def nothing(*args, **kwargs):
            return set()

        manager.install_package = install_package
        manager.find_required_libraries = manager.install_libraries = manager.cleanup_libraries = nothing
        self.notification.publish(["a", "b"])
        runner = fake_runner(manager, self.notification)
        runner.upgrade_packages(unattended=True)
        self.assertEqual({"b"}, PendingUpdates(self.path).load())

    def test_removing_discards_package(self):
        manager = fake_manager()

        def succeed(*args, **kwargs):
            return True

        def predefined():
            return set()

        manager.remove_package = manager.cleanup_libraries = succeed
        manager.predefined_packages = predefined
        self.notification.publish(["a", "b"])
        runner = fake_runner(manager, self.notification)
        runner.remove_packages(["a"])
        self.assertEqual({"b"}, PendingUpdates(self.path).load())


class AutomaticUpgraderTests(NotificationTestCase):
    def upgrader(self, settings, next_run=0, packages=()):
        manager = fake_manager(installed={"a": "1.0.0"}, packages=packages, settings=settings)
        upgrader = AutomaticUpgrader(manager, self.notification)
        upgrader.load_last_run = lambda: setattr(upgrader, "next_run", next_run)
        upgrader.save_last_run = mock.Mock()
        upgrader.create_runner = lambda: fake_runner(manager, self.notification)
        return upgrader

    def test_notify_run_applies_minimum_age(self):
        upgrader = self.upgrader(
            {"auto_upgrade": "notify", "auto_upgrade_min_age": 24},
            packages=[package("a", release("2.0.0", FRESH))],
        )
        upgrader.run()
        self.assertEqual(set(), PendingUpdates(self.path).load())
        self.assertEqual(0, upgrader.manager.release_policy.min_age_hours)
        upgrader.save_last_run.assert_called_once_with()

    def test_skipped_run_restores_notification(self):
        self.notification.publish(["a"])
        self.view.status.clear()
        self.upgrader({"auto_upgrade": "notify"}, next_run=4102444800).run()
        self.assertIsNotNone(self.status)

    def test_skipped_run_in_install_mode_shows_nothing(self):
        self.notification.publish(["a"])
        self.view.status.clear()
        self.upgrader({"auto_upgrade": True}, next_run=4102444800).run()
        self.assertIsNone(self.status)

    def test_searches_instead_of_skipping_if_updates_are_unknown(self):
        packages = [package("a", release("2.0.0", OLD))]
        # e.g. last run installed updates, before mode was changed
        self.notification.publish(["b"])
        self.notification.clear()
        for mode, expected in ((True, None), ("notify", "Package Control: 1 package update available")):
            upgrader = self.upgrader({"auto_upgrade": mode}, next_run=4102444800, packages=packages)
            upgrader.run()
            self.assertEqual(expected, self.status)
            self.assertEqual([], upgrader.manager.downloads)

    def test_skips_if_no_updates_were_found(self):
        self.notification.publish([])
        upgrader = self.upgrader({"auto_upgrade": "notify"}, next_run=4102444800)
        upgrader.run()
        upgrader.save_last_run.assert_not_called()

    def test_unknown_updates_are_searched_once_per_interval(self):
        upgrader = self.recording_upgrader(next_run=4102444800)
        upgrader.manager.settings["auto_upgrade"] = "notify"
        upgrader.run(periodic=True, last_attempt=999999)
        self.assertEqual(0, upgrader.runs)

    def test_disabled_run_does_nothing(self):
        for value in (False, "disabled"):
            upgrader = self.upgrader({"auto_upgrade": value}, packages=[package("a", release("2.0.0", OLD))])
            upgrader.run()
            self.assertFalse(upgrader.save_last_run.called)
            self.assertEqual([], upgrader.manager.downloads)

    def test_creates_own_manager_by_default(self):
        with mock.patch.object(automatic_upgrader, 'PackageManager') as manager:
            self.assertIs(manager.return_value, AutomaticUpgrader().manager)
        self.assertIs(AutomaticUpgrader, AutomaticUpgradeScheduler().create_upgrader)

    def test_is_due(self):
        upgrader = self.upgrader({})
        upgrader.last_version = upgrader.current_version
        upgrader.next_run = 4102444800
        self.assertFalse(upgrader.is_due())
        upgrader.next_run = 0
        self.assertTrue(upgrader.is_due())
        upgrader.next_run = 4102444800
        upgrader.last_version = 1
        self.assertTrue(upgrader.is_due())

    def recording_upgrader(self, frequency=8, next_run=0):
        upgrader = self.upgrader({"auto_upgrade": True, "auto_upgrade_frequency": frequency}, next_run)
        upgrader.clock = lambda: 1000000
        upgrader.runs = 0

        def upgrade_packages():
            upgrader.runs += 1

        upgrader.upgrade_packages = upgrade_packages
        return upgrader

    def test_attempts_once_per_interval(self):
        # an upgrade, which was not completed, remains due
        for seconds_ago, expected in ((8 * 3600 - 1, 0), (8 * 3600, 1)):
            upgrader = self.recording_upgrader()
            upgrader.run(periodic=True, last_attempt=1000000 - seconds_ago)
            self.assertEqual(expected, upgrader.runs)
            self.assertEqual(1000000 if expected else None, upgrader.attempted)

    def test_st_update_is_attempted_only_once_per_interval(self):
        upgrader = self.recording_upgrader()
        upgrader.last_version = 1
        upgrader.run(periodic=True, last_attempt=999999)
        self.assertEqual(0, upgrader.runs)

    def test_frequency_zero_upgrades_at_start_only(self):
        for periodic, expected in ((False, 1), (True, 0)):
            upgrader = self.recording_upgrader(frequency=0)
            upgrader.run(periodic=periodic)
            self.assertEqual(expected, upgrader.runs)

    def test_only_start_reports_skipped_upgrade(self):
        self.notification.publish(["a"])
        for periodic, restored in ((True, False), (False, True)):
            self.view.status.clear()
            upgrader = self.recording_upgrader(next_run=4102444800)
            upgrader.manager.settings["auto_upgrade"] = "notify"
            with mock.patch("sys.stdout") as stdout:
                upgrader.run(periodic=periodic)
            self.assertEqual(restored, self.status is not None)
            self.assertEqual(restored, stdout.write.called)

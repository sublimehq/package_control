import unittest
import os
import tempfile
import threading
import time
from unittest import mock

from .. import automatic_upgrader, package_cleanup, update_notification
from ..automatic_upgrader import (
    AutomaticUpgradeScheduler,
    AutomaticUpgrader,
    InstallUpdates,
    NotifyUpdates,
    StartOfST,
    update_strategy_for,
    upgrade_mode,
)
from ..downloaders.downloader_exception import DownloaderException, NetworkException
from ..failures import Failures
from ..package_cleanup import PackageCleanup
from ..update_notification import STATUS_KEY, PendingUpdates, UpdateNotification, UpdateStatusBar
from ._fakes import FRESH, OLD, FakeView, fake_manager, fake_runner, package, patch_in_this_thread, release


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
        self.assertEqual("1 package update available", self.status)
        self.notification.publish(["a", "b"])
        self.assertEqual("2 package updates available", self.status)

    def test_publish_counts_libraries(self):
        self.notification.publish([], ["x"])
        self.assertEqual("1 library update available", self.status)
        self.notification.publish(["a", "b"], ["x", "y"])
        self.assertEqual("2 package updates, 2 library updates available", self.status)
        self.notification.discard(["a", "b"])
        self.assertEqual("2 library updates available", self.status)

    def test_refresh_removes_updated_libraries(self):
        self.notification.publish(["a"], ["x", "y"])
        manager = mock.Mock()
        lib = mock.Mock()
        lib.name = "y"
        manager.find_library_updates.return_value = {lib}
        self.notification.refresh_libraries(manager)
        self.assertEqual({"y"}, PendingUpdates(self.path).load_libraries())
        self.assertEqual({"a"}, PendingUpdates(self.path).load())
        self.assertEqual("1 package update, 1 library update available", self.status)

    def test_restore_displays_installed_libraries(self):
        self.notification.publish(["a"], ["zope.interface", "gone"])
        notification = self.new_notification()
        notification.restore({"a"}, {"zope_interface"})
        self.assertEqual("1 package update, 1 library update available", self.status)

    def test_loads_list_of_packages_stored_by_former_versions(self):
        with open(self.path, "w", encoding="utf-8") as fobj:
            fobj.write('["a"]')
        self.assertEqual({"a"}, PendingUpdates(self.path).load())
        self.assertEqual(set(), PendingUpdates(self.path).load_libraries())
        self.assertTrue(PendingUpdates(self.path).is_known())

    def test_publish_nothing_clears_status(self):
        self.notification.publish(["a"])
        self.notification.publish([])
        self.assertIsNone(self.status)

    def test_new_views_receive_status(self):
        self.notification.publish(["a"])
        view = FakeView()
        self.notification.status_bar.apply(view)
        self.assertIn(STATUS_KEY, view.status)

    def test_activated_views_drop_outdated_status(self):
        # e.g. a view, which was moved to another window while status was updated
        self.notification.publish(["a"])
        view = FakeView()
        self.notification.status_bar.apply(view)
        self.notification.discard(["a"])
        self.assertIn(STATUS_KEY, view.status)
        self.notification.status_bar.apply(view)
        self.assertNotIn(STATUS_KEY, view.status)

    def check_status_is_removed_from_transient_views(self, st_version, window):
        with mock.patch.object(update_notification, "ST_VERSION", st_version):
            with mock.patch.object(update_notification.sublime, "windows", lambda: [window]):
                notification = UpdateNotification(PendingUpdates(self.path))
                notification.publish(["a"])
                self.assertIsNotNone(self.status)
                notification.discard(["a"])
                self.assertIsNone(self.status)

    def test_status_is_removed_from_transient_views(self):
        window = mock.Mock()
        window.views = lambda *, include_transient=False: [self.view] if include_transient else []
        self.check_status_is_removed_from_transient_views(4081, window)

    def test_status_is_removed_from_active_transient_view_in_old_builds(self):
        # `include_transient` argument doesn't exist
        window = mock.Mock()
        window.views = lambda: []
        window.active_view = lambda: self.view
        self.check_status_is_removed_from_transient_views(4080, window)

    def test_windows_without_views_in_old_builds(self):
        window = mock.Mock()
        window.views = lambda: []
        window.active_view = lambda: None
        with mock.patch.object(update_notification, "ST_VERSION", 3143):
            with mock.patch.object(update_notification.sublime, "windows", lambda: [window]):
                UpdateNotification(PendingUpdates(self.path)).publish(["a"])

    def test_discard_updates_count(self):
        self.notification.publish(["a", "b"])
        self.notification.discard(["a"])
        self.assertEqual("1 package update available", self.status)
        self.notification.discard(["b"])
        self.assertIsNone(self.status)

    def test_restore_after_restart_skips_removed_packages(self):
        self.notification.publish(["a", "b"])
        self.view.status.clear()
        self.new_notification().restore(installed={"a"})
        self.assertEqual("1 package update available", self.status)

    def test_discard_after_restore_ignores_removed_packages(self):
        self.notification.publish(["a", "b"])
        notification = self.new_notification()
        notification.restore(installed={"a"})
        notification.discard(["a"])
        self.assertIsNone(self.status)

    def test_discard_after_cache_was_cleared(self):
        self.notification.publish(["a", "b"])
        os.remove(self.path)
        self.notification.discard(["a"])
        self.assertEqual("1 package update available", self.status)
        self.assertEqual({"b"}, PendingUpdates(self.path).load())

    def test_discard_displays_nothing_unless_restored(self):
        # e.g. updates are no longer to be reported or start-up is not completed
        self.notification.publish(["a", "b"])
        self.view.status.clear()
        self.new_notification().discard(["a"])
        self.assertIsNone(self.status)
        self.assertEqual({"b"}, PendingUpdates(self.path).load())

    def test_concurrent_discards_are_not_lost(self):
        names = [str(i) for i in range(8)]
        self.notification.publish(names)
        save = self.notification.store.save

        def slow_save(*args):
            time.sleep(0.01)
            save(*args)

        self.notification.store.save = slow_save
        threads = [threading.Thread(target=self.notification.discard, args=[{name}]) for name in names]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(set(), PendingUpdates(self.path).load())
        self.assertIsNone(self.status)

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
            ("startup", "notify"),
            # an unknown value must not modify packages
            ("notfy", "notify"),
            (["install"], "notify"),
        ):
            self.assertEqual(expected, upgrade_mode({"auto_upgrade": value}), repr(value))

    def test_upgrade_mode_at_start(self):
        for value, expected in (
            ("startup", "install"),
            (False, "disabled"),
            (True, "install"),
            ("notify", "notify"),
        ):
            self.assertEqual(expected, upgrade_mode({"auto_upgrade": value}, at_start=True), repr(value))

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

    def test_notify_reports_library_updates_without_package_updates(self):
        manager = fake_manager(installed={"a": "2.0.0"}, packages=[package("a", release("2.0.0", OLD))])
        lib = mock.Mock()
        lib.name = "x"
        manager.find_library_updates = lambda: {lib}
        NotifyUpdates(self.notification).run(fake_runner(manager, self.notification), None)
        self.assertEqual("1 library update available", self.status)
        self.assertEqual([], manager.downloads)

    def test_notify_keeps_pending_updates_when_offline(self):
        self.notification.publish(["a"])
        runner = fake_runner(fake_manager(), self.notification)
        NotifyUpdates(self.notification).run(runner, None)
        self.assertEqual({"a"}, PendingUpdates(self.path).load())

    def test_notify_skips_packages_upgraded_while_searching(self):
        manager = fake_manager(
            installed={"a": "1.0.0", "b": "1.0.0"},
            packages=[package(n, release("2.0.0", OLD)) for n in "ab"],
        )
        runner = fake_runner(manager, self.notification)
        create_package_tasks = runner.create_package_tasks

        def upgrade_meanwhile(*args, **kwargs):
            tasks = create_package_tasks(*args, **kwargs)
            self.notification.discard(["a"])
            return tasks

        runner.create_package_tasks = upgrade_meanwhile
        NotifyUpdates(self.notification).run(runner, None)
        self.assertEqual({"b"}, PendingUpdates(self.path).load())
        # doesn't affect following searches
        runner.create_package_tasks = create_package_tasks
        NotifyUpdates(self.notification).run(runner, None)
        self.assertEqual({"a", "b"}, PendingUpdates(self.path).load())

    def test_manual_search_discards_packages_upgraded_by_other_means(self):
        # "a" was upgraded without Package Control, "c" is not searched
        for packages, expected in ((None, {"b", "c"}), ({"a"}, {"b", "c"}), ({"b"}, {"a", "b", "c"})):
            manager = fake_manager(
                installed={"a": "2.0.0", "b": "1.0.0", "c": "2.0.0"},
                packages=[package(n, release("2.0.0", OLD)) for n in "abc"],
            )
            self.notification.publish(["a", "b", "c"])
            runner = fake_runner(manager, self.notification)
            runner.find_updates(packages, ignore_packages={"c"})
            self.assertEqual(expected, PendingUpdates(self.path).load(), repr(packages))

    def test_manual_search_keeps_pending_updates_when_offline(self):
        self.notification.publish(["a"])
        runner = fake_runner(fake_manager(), self.notification)
        self.assertIs(False, runner.find_updates())
        self.assertEqual({"a"}, PendingUpdates(self.path).load())

    def test_completing_deferred_upgrade_discards_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a", "b"):
                os.mkdir(os.path.join(tmp, name))
                open(os.path.join(tmp, name, "package-control.reinstall"), "w").close()

            # don't create a real package manager
            cleanup = PackageCleanup.__new__(PackageCleanup)
            cleanup.failed_cleanup = set()
            cleanup.manager = fake_manager()
            cleanup.manager.install_package = lambda name, unattended=False: name == "a"
            cleanup.notification = self.notification
            self.notification.publish(["a", "b"])
            with patch_in_this_thread(package_cleanup.sys_path, "packages_path", lambda: tmp), \
                    patch_in_this_thread(package_cleanup.sys_path, "installed_packages_path", lambda: tmp), \
                    patch_in_this_thread(package_cleanup, "clear_directory", lambda path, ignored_files: True):
                cleanup.cleanup_pending_packages()
        self.assertEqual({"b"}, PendingUpdates(self.path).load())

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
    def setUp(self):
        super().setUp()
        # must not mark the real start of ST as handled
        self.start_of_st = StartOfST(mock.Mock(spec=[]))

    def upgrader(self, settings, next_run=0, packages=()):
        manager = fake_manager(installed={"a": "1.0.0"}, packages=packages, settings=settings)
        upgrader = AutomaticUpgrader(manager, self.notification, start_of_st=self.start_of_st)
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
        for mode, expected in ((True, None), ("notify", "1 package update available")):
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

    def test_offline_runs_remain_due_and_are_retried_soon(self):
        for mode in (True, "notify"):
            upgrader = self.upgrader({"auto_upgrade": mode})
            upgrader.manager.registry.failures = Failures({"url": NetworkException("timed out")})
            upgrader.run()
            upgrader.save_last_run.assert_not_called()
            self.assertIsNone(upgrader.attempted, mode)

    def test_partly_unreachable_sources_are_retried_after_interval(self):
        for mode in (True, "notify"):
            upgrader = self.upgrader({"auto_upgrade": mode}, packages=[package("a", release("1.0.0", OLD))])
            upgrader.manager.registry.failures = Failures({"url": NetworkException("timed out")})
            upgrader.run()
            upgrader.save_last_run.assert_not_called()
            self.assertIsNotNone(upgrader.attempted, mode)

    def test_errors_of_reachable_servers_do_not_repeat_runs(self):
        for mode in (True, "notify"):
            upgrader = self.upgrader({"auto_upgrade": mode})
            upgrader.manager.registry.failures = Failures({"url": DownloaderException("HTTP error 404")})
            upgrader.run()
            upgrader.save_last_run.assert_called_once_with()

    def test_failed_library_downloads_keep_run_due(self):
        upgrader = self.upgrader({"auto_upgrade": True}, packages=[package("a", release("1.0.0", OLD))])

        def install_libraries(**kwargs):
            upgrader.manager.download_failures["url"] = NetworkException("timed out")
            return False

        upgrader.manager.install_libraries = install_libraries
        upgrader.run()
        upgrader.save_last_run.assert_not_called()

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

    def startup_upgrader(self, next_run=0, updated_package_control=False):
        """
        An upgrader in "startup" mode, which records the strategies being run
        """

        upgrader = self.upgrader({"auto_upgrade": "startup"}, next_run)
        upgrader.clock = lambda: 1000000
        upgrader.runs = []

        def run(strategy, runner, progress):
            upgrader.runs.append(type(strategy))
            strategy.updated_package_control = updated_package_control
            return not updated_package_control

        for strategy in (InstallUpdates, NotifyUpdates):
            patcher = mock.patch.object(strategy, "run", lambda s, r, p: run(s, r, p))
            patcher.start()
            self.addCleanup(patcher.stop)
        return upgrader

    def test_startup_mode_installs_at_start(self):
        upgrader = self.startup_upgrader()
        upgrader.run()
        self.assertEqual([InstallUpdates], upgrader.runs)

    def test_startup_mode_does_not_query_servers_after_recent_upgrade(self):
        # pending updates are unknown after upgrading
        for periodic in (False, True):
            upgrader = self.startup_upgrader(next_run=4102444800)
            with mock.patch("sys.stdout"):
                upgrader.run(periodic=periodic)
            self.assertEqual([], upgrader.runs, periodic)

    def test_startup_mode_restores_notification_of_skipped_start(self):
        self.notification.publish(["a"])
        self.view.status.clear()
        with mock.patch("sys.stdout"):
            self.startup_upgrader(next_run=4102444800).run()
        self.assertEqual("1 package update available", self.status)

    def test_startup_mode_records_upgrades_only(self):
        for mode, at_start, recorded in (
            ("startup", True, True),
            # checks must not delay upgrading at next start
            ("startup", False, False),
            # but are limited across restarts, if nothing is ever upgraded
            ("notify", False, True),
            ("install", False, True),
        ):
            upgrader = self.upgrader({"auto_upgrade": mode})
            upgrader.at_start = at_start
            upgrader.upgrade_packages()
            self.assertEqual(recorded, upgrader.save_last_run.called, (mode, at_start))

    def test_startup_mode_only_notifies_while_running(self):
        self.startup_upgrader().run()
        upgrader = self.startup_upgrader()
        upgrader.run(periodic=True)
        self.assertEqual([NotifyUpdates], upgrader.runs)

    def test_startup_mode_does_not_install_after_reload(self):
        # e.g. Package Control was upgraded manually, while ST is running
        self.startup_upgrader().run()
        upgrader = self.startup_upgrader()
        upgrader.run()
        self.assertEqual([NotifyUpdates], upgrader.runs)

    def test_startup_mode_continues_after_upgrading_package_control(self):
        self.startup_upgrader(updated_package_control=True).run()
        upgrader = self.startup_upgrader()
        upgrader.run()
        self.assertEqual([InstallUpdates], upgrader.runs)

    def test_startup_mode_does_not_install_later_after_failed_start(self):
        upgrader = self.startup_upgrader()

        def fail():
            raise RuntimeError("expected by test")

        upgrader.upgrade_packages = fail
        with self.assertRaises(RuntimeError):
            upgrader.run()
        upgrader = self.startup_upgrader()
        upgrader.run(periodic=True)
        self.assertEqual([NotifyUpdates], upgrader.runs)

    def test_changing_mode_while_running_does_not_install(self):
        self.upgrader({"auto_upgrade": False}).run()
        upgrader = self.startup_upgrader()
        upgrader.run()
        self.assertEqual([NotifyUpdates], upgrader.runs)

    def test_installing_reports_upgrade_of_package_control(self):
        for completed in (True, False):
            runner = fake_runner(fake_manager(), self.notification)
            runner.upgrade_packages = lambda **kwargs: completed
            strategy = InstallUpdates(self.notification)
            strategy.run(runner, None)
            self.assertIs(not completed, strategy.updated_package_control)

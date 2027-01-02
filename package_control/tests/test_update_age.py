import unittest
from unittest import mock

import sublime

from .. import library, package_tasks
from ..commands import upgrade_package_command
from ..package_tasks import PackageInstallTask
from ..release_age import ReleaseAgePolicy
from ._fakes import (
    FRESH,
    OLD,
    PYTHON,
    fake_manager,
    fake_runner,
    package,
    patch_in_this_thread,
    release,
)

DAY = ReleaseAgePolicy(24)


class InstalledLibrary:
    def __init__(self, version):
        self.dist_info = mock.Mock()
        self.dist_info.read_metadata.return_value = {"version": version}

    def is_managed(self):
        return True


class PackageAgeTests(unittest.TestCase):
    def manager(self, *releases):
        return fake_manager(installed={"a": "1.0.0"}, packages=[package("a", *releases)])

    def upgrade_versions(self, manager):
        runner = fake_runner(manager, mock.Mock())
        tasks = runner.create_package_tasks(actions=(runner.UPGRADE,))
        return [str(task.available_version) for task in tasks]

    def test_no_update_while_release_is_too_young(self):
        manager = self.manager(release("2.0.0", FRESH))
        with manager.restrict_releases(DAY):
            self.assertEqual([], self.upgrade_versions(manager))
        self.assertEqual(["2.0.0"], self.upgrade_versions(manager))

    def test_offers_newest_mature_release(self):
        manager = self.manager(release("3.0.0", FRESH), release("2.0.0", OLD))
        with manager.restrict_releases(DAY):
            self.assertEqual(["2.0.0"], self.upgrade_versions(manager))
            manager.install_package("a")
        self.assertEqual(["https://example.com/2.0.0.zip"], manager.downloads)

    def test_install_package_holds_back_young_update(self):
        manager = self.manager(release("2.0.0", FRESH))
        with manager.restrict_releases(DAY):
            self.assertFalse(manager.install_package("a"))
        self.assertEqual([], manager.downloads)

    def test_new_install_without_old_release_uses_latest(self):
        manager = fake_manager(packages=[package("a", release("2.0.0", FRESH))])
        with manager.restrict_releases(DAY):
            manager.install_package("a")
        self.assertEqual(["https://example.com/2.0.0.zip"], manager.downloads)


class LibraryAgeTests(unittest.TestCase):
    def install(self, installed, *releases):
        manager = fake_manager(libraries=[package("lib", *releases)])
        lib = library.Library("lib", PYTHON)
        found = InstalledLibrary(installed) if installed else None
        with mock.patch.object(library, "find_installed", return_value=found):
            with manager.restrict_releases(DAY):
                result = manager.install_library(lib)
        return result, manager.downloads

    def test_young_update_is_held_back_without_error(self):
        self.assertEqual((True, []), self.install("1.0.0", release("2.0.0", FRESH)))

    def test_newest_mature_update_is_used(self):
        _, downloads = self.install("1.0.0", release("3.0.0", FRESH), release("2.0.0", OLD))
        self.assertEqual(["https://example.com/2.0.0.zip"], downloads)

    def test_never_downgrades_to_a_mature_release(self):
        result = self.install("2.0.0", release("3.0.0", FRESH), release("1.0.0", OLD))
        self.assertEqual((True, []), result)

    def test_missing_library_without_old_release_uses_latest(self):
        _, downloads = self.install(None, release("2.0.0", FRESH))
        self.assertEqual(["https://example.com/2.0.0.zip"], downloads)

    def test_missing_library_prefers_old_release(self):
        _, downloads = self.install(None, release("3.0.0", FRESH), release("2.0.0", OLD))
        self.assertEqual(["https://example.com/2.0.0.zip"], downloads)


class RunnerAgeTests(unittest.TestCase):
    def runner(self, installed, *releases, **kwargs):
        manager = fake_manager(
            installed=installed,
            packages=[package("a", *releases)],
            settings={"min_release_age": 24},
        )
        runner = fake_runner(manager, mock.Mock(pending=set()))
        runner.skip_min_age = kwargs.get("skip_min_age", False)
        return runner

    def versions(self, runner):
        return [str(task.available_version) for task in runner.find_updates()]

    def test_manual_upgrades_are_restricted(self):
        runner = self.runner({"a": "1.0.0"}, release("3.0.0", FRESH), release("2.0.0", OLD))
        self.assertEqual(["2.0.0"], self.versions(runner))
        self.assertEqual(set(), runner.held_back)
        runner.install_package("a")
        self.assertEqual(["https://example.com/2.0.0.zip"], runner.manager.downloads)

    def test_reports_held_back_updates(self):
        for releases in ([release("2.0.0", FRESH)], [release("2.0.0", FRESH), release("1.0.0", OLD)]):
            runner = self.runner({"a": "1.0.0"}, *releases)
            self.assertEqual([], self.versions(runner))
            self.assertEqual({"a"}, runner.held_back)

    def test_skip_minimum_age(self):
        runner = self.runner({"a": "1.0.0"}, release("2.0.0", FRESH), skip_min_age=True)
        self.assertEqual(["2.0.0"], self.versions(runner))
        self.assertEqual(set(), runner.held_back)
        runner.install_package("a")
        self.assertEqual(["https://example.com/2.0.0.zip"], runner.manager.downloads)
        # the policy of the manager, which libraries are installed with, is kept
        self.assertEqual(24, runner.manager.release_policy.min_age_hours)

    def test_new_install_prefers_old_release(self):
        for skip_min_age, version in ((False, "2.0.0"), (True, "3.0.0")):
            runner = self.runner(
                {}, release("3.0.0", FRESH), release("2.0.0", OLD), skip_min_age=skip_min_age)
            runner.install_package("a")
            self.assertEqual(["https://example.com/{}.zip".format(version)], runner.manager.downloads)

    def test_only_libraries_of_recent_releases_skip_minimum_age(self):
        upgraded, other = library.Library("upgraded", PYTHON), library.Library("other", PYTHON)
        for skip_min_age, date, expected in (
            (False, FRESH, {upgraded: 24, other: 24}),
            (True, FRESH, {upgraded: 0, other: 24}),
            (True, OLD, {upgraded: 24, other: 24}),
        ):
            runner = self.runner({}, skip_min_age=skip_min_age)
            manager = runner.manager
            manager.get_libraries = lambda name: {upgraded}
            ages = {}

            def install_libraries(libraries, fail_early=True):
                for lib in libraries:
                    ages[lib] = manager.release_policy.min_age_hours
                return True

            manager.install_libraries = install_libraries
            task = PackageInstallTask(runner.UPGRADE, "a", update_info=package("a", release("2.0.0", date)))
            self.assertTrue(runner._install_required_libraries([task], {upgraded, other}))
            self.assertEqual(expected, ages)

    def test_quick_panel_marks_recent_releases(self):
        for date, is_marked in ((FRESH, True), (OLD, False)):
            runner = self.runner({"a": "1.0.0"}, release("2.0.0", date), skip_min_age=True)
            item, = runner.render_quick_panel_items(runner.find_updates())
            line = item.details[1] if package_tasks.USE_QUICK_PANEL_ITEM else item[2]
            self.assertIn("2.0.0", line)
            self.assertEqual(is_marked, "less than 24 hours old" in line)


class UpgradePanelAgeTests(unittest.TestCase):
    def upgrade(self, picked):
        """
        Pick an item of the quick panel of "Upgrade Package"

        :return:
            The downloaded urls
        """

        manager = fake_manager(
            installed={"a": "1.0.0", "b": "1.0.0"},
            packages=[
                package("a", release("3.0.0", FRESH), release("2.0.0", OLD)),
                package("b", release("4.0.0", FRESH)),
            ],
            settings={"auto_upgrade_ignore": [], "min_release_age": 24},
        )
        notification = mock.Mock(pending=set())

        def create_runner(manager_=None, skip_min_age=False):
            runner = fake_runner(manager_ or manager, notification)
            runner.skip_min_age = skip_min_age
            return runner

        class SynchronousThread:
            def __init__(self, target):
                self.start = target

        window = mock.Mock()
        window.show_quick_panel.side_effect = lambda items, on_done, flags: on_done(picked)
        with mock.patch.object(upgrade_package_command, "PackageTaskRunner", create_runner), \
                mock.patch.object(upgrade_package_command, "ActivityIndicator", mock.MagicMock()), \
                mock.patch.object(upgrade_package_command, "threading", mock.Mock(Thread=SynchronousThread)), \
                patch_in_this_thread(sublime, "active_window", lambda: window), \
                mock.patch.object(package_tasks, "report_result"), \
                patch_in_this_thread(package_tasks.time, "sleep", lambda seconds: None):
            upgrade_package_command.UpgradePackageCommand().run()
        return manager.downloads

    def test_upgrade_all_holds_back_recent_releases(self):
        self.assertEqual(["https://example.com/2.0.0.zip"], self.upgrade(0))

    def test_picked_package_is_not_restricted(self):
        self.assertEqual(["https://example.com/3.0.0.zip"], self.upgrade(1))
        self.assertEqual(["https://example.com/4.0.0.zip"], self.upgrade(2))

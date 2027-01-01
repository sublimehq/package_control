import io
import os
import tempfile
import unittest
import zipfile
from unittest import mock

from .. import package_cleanup, package_manager, sys_path
from ..cache import get_cache, set_cache
from ..failures import Failures
from ..operation_lock import OperationLock
from ..package_cleanup import PackageCleanup
from ..package_manager import PackageManager
from ..package_tasks import PackageInstallTask, PackageTaskRunner
from ..upgraders.git_upgrader import GitUpgrader
from ..upgraders.hg_upgrader import HgUpgrader
from ._fakes import patch_in_this_thread

WORKING_COPY = "/path/to/working copy"

PACKAGE = {
    "name": "a",
    "description": "",
    "homepage": "",
    "issues": "",
    "author": [],
    "labels": [],
    "last_modified": None,
    "releases": [
        {
            "version": "2.0.0",
            "date": "2000-01-01 00:00:00",
            "url": "https://example.com/2.0.0.zip",
            "platforms": ["*"],
            "sublime_text": "*",
        }
    ],
}


class VcsUpgraderTests(unittest.TestCase):
    def upgraders(self, pull_result):
        for upgrader_class in (GitUpgrader, HgUpgrader):
            upgrader = upgrader_class(None, ["pull"], WORKING_COPY, 300, False)
            upgrader.retrieve_binary = lambda: "vcs"
            upgrader.get_working_copy_info = lambda: {
                "branch": "master", "remote": "origin", "remote_branch": "master"
            }
            upgrader.execute = mock.Mock(return_value=pull_result)
            set_cache(WORKING_COPY + ".incoming", True)
            self.addCleanup(set_cache, WORKING_COPY + ".incoming", None, 0)
            yield upgrader

    def test_successful_pull(self):
        # quiet commands don't return any output
        for output in ("", "output"):
            for upgrader in self.upgraders(output):
                self.assertIs(True, upgrader.run(), upgrader.cli_name)
                self.assertEqual(1, upgrader.execute.call_count)
                self.assertIsNone(get_cache(WORKING_COPY + ".incoming"))

    def test_failed_pull(self):
        for upgrader in self.upgraders(False):
            self.assertIs(False, upgrader.run(), upgrader.cli_name)
            self.assertEqual(1, upgrader.execute.call_count)
            # changes are still to be pulled
            self.assertTrue(get_cache(WORKING_COPY + ".incoming"))


class VcsPackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.archive = os.path.join(self.dir, "a.sublime-package")
        for name in ("packages_path", "installed_packages_path"):
            self.patch(sys_path, name, lambda: self.dir)
        self.console_write = mock.Mock()
        self.patch(package_manager, "console_write", self.console_write)

    def patch(self, target, name, value):
        patcher = patch_in_this_thread(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def manager(self, pull_result=False):
        """
        A ``PackageManager``, which knows about a single package cloned from a repository
        """

        manager = PackageManager.__new__(PackageManager)
        manager.settings = {}
        manager.registry = mock.Mock()
        manager.registry.get_package.return_value = PACKAGE
        manager.registry.get_package_names.return_value = {"a"}
        manager.registry.failures = Failures()
        manager.download_failures = Failures()
        manager.list_packages = lambda: {"a"}
        manager.get_metadata = lambda name: {"version": "1.0.0"}
        manager.instantiate_upgrader = lambda name: mock.Mock(cli_name="git", run=lambda: pull_result)
        manager.update_installed_packages = manager.print_messages = manager.record_usage = mock.Mock()
        return manager

    def test_unmanaged_package_reports_result_of_pull(self):
        for result, message in ((True, "Upgraded %s"), (False, "Failed to upgrade %s")):
            self.console_write.reset_mock()
            self.assertIs(result, self.manager(result).install_package("a"))
            self.assertEqual([mock.call(message, "a")], self.console_write.call_args_list)

    def test_override_upgrades_archive_even_if_pull_fails(self):
        for result in (True, False):
            with zipfile.ZipFile(self.archive, "w") as fobj:
                fobj.writestr("package-metadata.json", '{"version": "1.0.0"}')
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as fobj:
                fobj.writestr("plugin.py", "")

            manager = self.manager(result)
            manager._download_zip_file = lambda *args: zipfile.ZipFile(data)
            self.assertIs(result, manager.install_package("a"))
            with zipfile.ZipFile(self.archive) as fobj:
                self.assertIn(b'"version": "2.0.0"', fobj.read("package-metadata.json"))

    def upgrade(self, install_result):
        manager = self.manager()
        manager.install_package = lambda name, unattended=False: install_result
        manager.find_required_libraries = manager.install_libraries = manager.cleanup_libraries = mock.Mock()
        runner = PackageTaskRunner(manager)
        # don't wait for Package Control's own start-up clean-up
        runner.operation_lock = OperationLock()
        runner.disable_packages = runner.reenable_packages = mock.Mock()
        progress = mock.Mock()
        runner.run_upgrade_tasks([PackageInstallTask(runner.PULL, "a")], progress)
        return progress.finish.call_args[0][0]

    def test_only_deferred_upgrades_suggest_restart(self):
        self.assertEqual(
            "0 of 1 packages successfully upgraded. See console for details.",
            self.upgrade(False)
        )
        self.assertEqual(
            "0 of 1 packages successfully upgraded. "
            "Restart Sublime Text to attempt to upgrade the remaining ones.",
            self.upgrade(None)
        )

    def migrate(self, is_vcs_package):
        manager = self.manager()
        manager.is_compatible = lambda name: False
        manager.is_vcs_package = lambda name: is_vcs_package
        manager.install_package = lambda name, unattended=False: False
        # don't create a real package manager
        cleanup = PackageCleanup.__new__(PackageCleanup)
        cleanup.manager = manager
        cleanup.ignored_packages = lambda: set()
        cleanup.disable_packages = lambda packages: {"a"}
        cleanup.reenable_packages = mock.Mock()
        cleanup.remove_packages = mock.Mock()
        with mock.patch.object(package_cleanup, "show_message"):
            result = cleanup.migrate_incompatible_packages({"a"})
        return result, cleanup.remove_packages.called

    def test_migration_keeps_vcs_package_if_upgrade_fails(self):
        self.assertEqual((set(), False), self.migrate(is_vcs_package=True))

    def test_migration_removes_other_packages_if_upgrade_fails(self):
        self.assertEqual(({"a"}, True), self.migrate(is_vcs_package=False))

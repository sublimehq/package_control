from unittest import mock

import unittesting

from ..package_tasks import PackageInstallTask
from ._fakes import fake_manager, fake_runner


class DeferredOperationsTests(unittesting.AsyncTestCase):
    """
    Packages must stay disabled, if an operation is deferred to next start
    """

    def setUp(self):
        async def result(name, *args):
            return None if name == "deferred" else True

        manager = fake_manager()
        manager.install_package = manager.remove_package = result
        manager.predefined_packages = mock.AsyncMock(return_value=set())
        manager.find_required_libraries = mock.AsyncMock(return_value=set())
        manager.install_libraries = manager.cleanup_libraries = mock.AsyncMock()
        self.runner = fake_runner(manager, mock.Mock())
        self.runner.reenable_packages = mock.Mock()
        self.progress = mock.Mock()

    def tasks(self, action):
        return [PackageInstallTask(action, name) for name in ("deferred", "done")]

    def assert_reenabled(self, action):
        self.runner.reenable_packages.assert_called_once()
        actions = self.runner.reenable_packages.call_args[0][0]
        self.assertEqual({action: {"done"}}, {k: v for k, v in actions.items() if v})
        self.assertIn("1 of 2 packages", self.progress.set_label.call_args[0][0])

    async def test_install(self):
        await self.runner.run_install_tasks(self.tasks(self.runner.INSTALL), self.progress)
        self.assert_reenabled(self.runner.INSTALL)

    async def test_upgrade(self):
        await self.runner.run_upgrade_tasks(self.tasks(self.runner.UPGRADE), self.progress)
        self.assert_reenabled(self.runner.UPGRADE)

    async def test_remove(self):
        await self.runner.remove_packages({"deferred", "done"}, self.progress)
        self.assert_reenabled(self.runner.REMOVE)

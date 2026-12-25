import os
import zipfile
from unittest import mock

import sublime

from .. import bootstrap
from ._fakes import SandboxTestCase

LOADER = bootstrap.LOADER_PACKAGE_NAME


class BootstrapTests(SandboxTestCase):

    """
    Packages must not be disabled or enabled by ST's main thread, see ``PackageDisabler.lock``
    """

    def setUp(self):
        super().setUp()
        self.main_thread = []
        self.patch(sublime, 'set_timeout', lambda function, delay=0: self.main_thread.append(function))
        self.loader_path = self.archive_path(LOADER)
        patcher = mock.patch.object(bootstrap, 'LOADER_PACKAGE_PATH', self.loader_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_disable_package_control(self):
        bootstrap.disable_package_control()
        self.assertEqual([], self.main_thread)
        disable, = self.timeouts
        disable()
        self.assertEqual(['Package Control'], self.preferences['ignored_packages'])

    def test_disable_loader(self):
        self.add_packed(LOADER, {})
        bootstrap.bootstrap()
        self.assertEqual([], self.main_thread)
        disable, = self.timeouts
        disable()
        self.assertEqual([LOADER], self.preferences['ignored_packages'])

    def test_enable_loader_after_migration(self):
        self.preferences['ignored_packages'] = self.pc_settings['in_process_packages'] = [LOADER]
        with zipfile.ZipFile(self.loader_path, 'w') as fobj:
            fobj.writestr('dependency-metadata.json', '{}')
        bootstrap._migrate_dependencies()
        self.assertFalse(os.path.exists(self.loader_path))
        self.assertEqual([], self.main_thread)
        enable, = self.timeouts
        enable()
        self.assertEqual([], self.preferences['ignored_packages'])
        self.assertEqual([], self.pc_settings['in_process_packages'])

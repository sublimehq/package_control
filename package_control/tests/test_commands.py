import json
import sys
from unittest import mock

import sublime

from .. import commands
from ..package_disabler import PackageDisabler
from ._fakes import SandboxTestCase, WorkerLock, add_files


class ListPackagesTests(SandboxTestCase):

    """
    The packages displayed in quick panels
    """

    def setUp(self):
        super().setUp()
        for name in ('Default', 'Python', 'Text', 'Vintage'):
            add_files(self.default_packages_dir, {name + '.sublime-package': ''})
        self.resources['Packages/Distribution/Package Control.sublime-settings'] = '{"installed_packages": ["b"]}'
        self.preferences['ignored_packages'] = ['disabled', 'incompatible', 'Vintage']
        for name in ('a', 'b', 'disabled', 'Package Control', 'Python'):
            self.add_packed(name, {}, version='1.0.0')
        self.add_packed('incompatible', {'package-metadata.json': json.dumps({
            'version': '1.0.0', 'sublime_text': '<3000', 'platforms': ['*'],
        })})

    def list_packages(self, command):
        return set(command().list_packages(self.manager()))

    def test_disable_package(self):
        # ST doesn't work properly without the remaining ones
        self.assertEqual({'a', 'b', 'Python'}, self.list_packages(commands.DisablePackageCommand))

    def test_enable_package(self):
        self.assertEqual({'disabled', 'Vintage'}, self.list_packages(commands.EnablePackageCommand))

    def test_remove_package(self):
        self.assertEqual(
            {'a', 'disabled', 'incompatible', 'Package Control'},
            self.list_packages(commands.RemovePackageCommand)
        )

    def test_revert_package(self):
        self.assertEqual({'Python'}, self.list_packages(commands.RevertPackageCommand))


class EnableDisablePackagesTests(SandboxTestCase):

    """
    Commands are run by ST's main thread, which must not wait for other package operations.
    """

    def setUp(self):
        super().setUp()
        self.messages = []
        self.patch(sublime, 'status_message', self.messages.append)
        for name in ('a', 'b'):
            self.add_packed(name, {}, version='1.0.0')

    def run_command(self, command, function, *args):
        """
        Run a command's function followed by the threads it started

        :return:
            The message displayed in status bar
        """

        workers = []
        module = sys.modules[command.__module__]
        with mock.patch.object(module, 'threading') as threading, \
                mock.patch.object(module, 'PackageManager', self.manager, create=True), \
                mock.patch.object(PackageDisabler, 'lock', WorkerLock(PackageDisabler.lock.lock)):
            threading.Thread = lambda target: mock.Mock(start=lambda: workers.append(target))
            getattr(command(), function)(*args)
        self.assertEqual([], self.messages)
        for worker in workers:
            worker()
        return self.messages.pop()

    @property
    def ignored(self):
        return self.preferences.get('ignored_packages', [])

    def test_single_package(self):
        message = self.run_command(commands.DisablePackageCommand, 'on_done', self.manager(), 'a')
        self.assertEqual('Package a successfully disabled.', message)
        self.assertEqual(['a'], self.ignored)
        message = self.run_command(commands.EnablePackageCommand, 'on_done', self.manager(), 'a')
        self.assertEqual('Package a successfully enabled.', message)
        self.assertEqual([], self.ignored)

    def test_several_packages(self):
        for packages, message in ((['a', 'b'], '2 packages have been {}.'), (['a'], 'Package a successfully {}.')):
            self.assertEqual(
                message.format('disabled'), self.run_command(commands.DisablePackagesCommand, 'run', packages)
            )
            self.assertEqual(packages, self.ignored)
            self.assertEqual(
                message.format('enabled'), self.run_command(commands.EnablePackagesCommand, 'run', packages)
            )
            self.assertEqual([], self.ignored)

    def test_required_packages_are_never_disabled(self):
        required = ['Binary', 'Default', 'Package Control', 'Text', 'User']
        message = self.run_command(commands.DisablePackagesCommand, 'run', required + ['a'])
        self.assertEqual('Package a successfully disabled.', message)
        self.assertEqual(['a'], self.ignored)

    def test_listing_packages_does_not_wait(self):
        with mock.patch.object(PackageDisabler, 'lock', WorkerLock(PackageDisabler.lock.lock)):
            for command in (commands.DisablePackageCommand, commands.EnablePackageCommand):
                command().list_packages(self.manager())

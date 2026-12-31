import json
import sys
from collections import namedtuple
from unittest import mock

import sublime

from .. import commands, package_tasks
from ..commands import existing_packages_command, list_available_libraries_command
from ..package_disabler import PackageDisabler
from ._fakes import OLD, SandboxTestCase, WorkerLock, add_files, fake_runner, package, release

QuickPanelItem = namedtuple('QuickPanelItem', 'trigger details annotation')
EVIL_URLS = (
    'subl:exec {"shell_cmd": "calc"}',
    'file:///C:/Windows/System32/calc.exe',
    'javascript:alert(1)',
    ' http://example.com',
)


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


class QuickPanelLinkTests(SandboxTestCase):

    """
    Quick panel items are rendered as minihtml, which may run commands on click
    """

    def setUp(self):
        super().setUp()
        # not available in ST3
        patcher = mock.patch.object(sublime, 'QuickPanelItem', QuickPanelItem, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for module in (package_tasks, existing_packages_command, list_available_libraries_command):
            self.patch(module, 'USE_QUICK_PANEL_ITEM', True)
        self.window = mock.Mock()
        self.patch(sublime, 'active_window', lambda: self.window)

    def items(self):
        return self.window.show_quick_panel.call_args[0][0]

    def installed(self, **metadata):
        """
        :return:
            The details of the only item listed by List Packages
        """

        self.add_unpacked('a', {'package-metadata.json': json.dumps(metadata)})
        with mock.patch.object(existing_packages_command, 'PackageManager', self.manager):
            commands.ListPackagesCommand().run()
        item, = self.items()
        return item.details

    def available(self, **info):
        """
        :return:
            The details of an item listed by Install Package
        """

        info = dict(package('b', release('1.0.0', OLD)), **info)
        runner = fake_runner(self.manager([info]), mock.Mock())
        task, = runner.create_package_tasks([runner.INSTALL], include_packages={'b'})
        item, = runner.render_quick_panel_items([task])
        return item.details

    def library(self, **info):
        """
        :return:
            The details of an item listed by List Available Libraries
        """

        info = dict({'name': 'c', 'description': '', 'issues': '', 'releases': [release('1.0.0', OLD)]}, **info)
        list_available_libraries_command.ListAvailableLibrariesCommand().show_quick_panel_st4([info])
        item, = self.items()
        return item.details

    def test_web_links(self):
        url = 'https://example.com/?a="<b>"&c'
        link = '<a href="https://example.com/?a=&quot;&lt;b&gt;&quot;&amp;c">' \
            'example.com/?a=&quot;&lt;b&gt;&quot;&amp;c</a>'
        self.assertIn(link, self.installed(url=url)[1])
        self.assertIn(link, self.available(homepage=url)[1])
        self.assertIn(link, self.library(issues=url)[1])

    def test_other_links(self):
        for url in EVIL_URLS:
            for details in (self.installed(url=url), self.available(homepage=url), self.library(issues=url)):
                self.assertNotIn('<a ', ''.join(details), url)

    def test_installed_version_is_escaped(self):
        details = self.installed(version='<a href="subl:exit">click</a>')
        self.assertIn('v&lt;a href=&quot;subl:exit&quot;&gt;click&lt;/a&gt;', details[1])
        self.assertNotIn('<a ', details[1])

    def test_values_of_wrong_type(self):
        for value in (None, 5, ['x'], {'x': 'y'}):
            details = self.installed(
                url=value, description=value, version=value, install_time='x', upgrade_time=value
            )
            self.assertEqual(['<em>No description provided</em>', '<em>goto unknown version</em>'], details)
            details = self.available(homepage=value, description=value, last_modified=value)
            self.assertIn('No description provided', details[0])
            self.assertNotIn('<a ', details[1])
            self.assertEqual(['No description provided'], self.library(issues=value, description=value))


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

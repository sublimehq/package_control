import json
import unittest
from unittest import mock

import sublime

from .. import commands
from ..commands import existing_packages_command
from ..package_registry import PackageRegistry
from ..package_tasks import PackageInstallTask, PackageTaskRunner
from ..providers import repository_provider
from ._fakes import OLD, PYTHON, SandboxTestCase, fake_runner, release

REPOSITORY = 'https://example.com/repository.json'


class MissingMetadataTests(SandboxTestCase):

    """
    Optional information of packages and libraries may be missing or `null`
    """

    def setUp(self):
        super().setUp()
        self.patch(repository_provider, 'http_get', self.http_get)
        self.window = mock.Mock()
        self.patch(sublime, 'active_window', lambda: self.window)

    def registry(self, **content):
        content = dict({'schema_version': '4.0.0'}, **content)
        self.downloads[REPOSITORY] = json.dumps(content).encode('utf-8')
        return PackageRegistry({'repositories': [REPOSITORY]})

    def panel_items(self):
        return self.window.show_quick_panel.call_args[0][0]

    def test_defaults(self):
        releases = [release('1.0.0', OLD)]
        registry = self.registry(packages=[
            {'name': 'a', 'releases': releases},
            {'name': 'b', 'releases': releases, 'details': 'https://example.com/b'},
            {'name': 'c', 'releases': releases, 'homepage': None, 'labels': None, 'previous_names': None},
        ])
        self.assertEqual(REPOSITORY, registry.get_package('a')['homepage'])
        self.assertEqual('https://example.com/b', registry.get_package('b')['homepage'])
        self.assertEqual(REPOSITORY, registry.get_package('c')['homepage'])
        self.assertEqual([], registry.get_package('c')['labels'])
        self.assertEqual([], registry.get_package('c')['previous_names'])

    def test_install_panel(self):
        runner = fake_runner(self.manager(), mock.Mock())
        record = {
            'name': 'a',
            'description': None,
            'homepage': None,
            'last_modified': None,
            'releases': [release('1.0.0', OLD)],
        }
        tasks = [PackageInstallTask(PackageTaskRunner.INSTALL, 'a', update_info=record)]
        self.assertEqual(1, len(runner.render_quick_panel_items(tasks)))

    def test_installed_packages_panel(self):
        self.add_packed('a', {'package-metadata.json': json.dumps(
            {'version': '1.0.0', 'url': None, 'description': None}
        )})
        self.patch(existing_packages_command, 'PackageManager', self.manager)
        commands.ListPackagesCommand().run()
        self.assertEqual(1, len(self.panel_items()))

    def libraries(self):
        releases = [dict(release('1.0.0', OLD), python_versions=[PYTHON])]
        return self.registry(libraries=[{'name': 'a', 'releases': releases}]).get_libraries()

    def test_libraries_panel(self):
        commands.ListAvailableLibrariesCommand().show_quick_panel_st3(self.libraries())
        self.assertEqual([['a v1.0.0', 'No description provided']], self.panel_items())

    @unittest.skipUnless(hasattr(sublime, 'QuickPanelItem'), 'requires ST4')
    def test_libraries_panel_st4(self):
        commands.ListAvailableLibrariesCommand().show_quick_panel_st4(self.libraries())
        self.assertEqual(['No description provided'], self.panel_items()[0].details)

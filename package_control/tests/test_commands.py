import json

import sublime

from .. import commands
from ._fakes import SandboxTestCase, add_files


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


class DisablePackagesTests(SandboxTestCase):
    def test_required_packages_are_never_disabled(self):
        self.patch(sublime, 'status_message', lambda message: None)
        required = ['Binary', 'Default', 'Package Control', 'Text', 'User']
        commands.DisablePackagesCommand().run(required + ['a'])
        self.assertEqual(['a'], self.preferences['ignored_packages'])

import json
import os
import time
from unittest import mock

from .. import package_cleanup, package_manager, show_error, sys_path
from ..downloaders.downloader_exception import NetworkException
from ..failures import Failures
from ..library import Library, list_all
from ..operation_lock import OperationLock
from ..package_cleanup import PackageCleanup
from ._fakes import FRESH, OLD, PYTHON, SandboxTestCase, add_files, archive, package, release

URL = release('2.0.0', OLD)['url']


class CleanupTestCase(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.patch(time, 'sleep', lambda seconds: None)
        self.patch(package_cleanup, 'ActivityIndicator', mock.MagicMock())
        self.show_error = mock.Mock()
        self.show_message = mock.Mock()
        self.patch(package_cleanup, 'show_error', self.show_error)
        self.patch(package_cleanup, 'show_message', self.show_message)

    def cleanup(self, *available_packages, **settings):
        """
        A ``PackageCleanup`` object, which isn't started
        """

        # don't create a real package manager
        cleanup = PackageCleanup.__new__(PackageCleanup)
        cleanup.manager = self.manager(
            [package(name, release('2.0.0', OLD)) for name in available_packages], **settings
        )
        cleanup.notification = mock.Mock()
        cleanup.operation_lock = OperationLock()
        cleanup.failed_cleanup = set()
        cleanup.updated_libraries = False
        self.downloads[URL] = archive({'new.py': ''})
        return cleanup

    def installed(self):
        return self.manager().list_packages(include_hidden=True)


class PendingPackagesTests(CleanupTestCase):
    def test_find_packages(self):
        self.add_packed('packed', {})
        self.add_unpacked('unpacked', {})
        self.add_unpacked('hidden', {'.hidden-sublime-package': ''})
        self.add_unpacked('User', {'package-control.cleanup': '', 'settings': ''})
        self.add_unpacked('.git', {})
        self.assertEqual({'packed', 'unpacked'}, self.cleanup().cleanup_pending_packages())
        self.assertIn('settings', self.read_unpacked('User'))

    def test_replace_archive(self):
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('new', {}, version='2.0.0')
        os.rename(self.archive_path('new'), self.archive_path('a') + '-new')
        self.assertEqual({'a'}, self.cleanup().cleanup_pending_packages())
        self.assertEqual(['a.sublime-package'], os.listdir(self.installed_packages_dir))
        self.assertIn(b'2.0.0', self.read_packed('a')['package-metadata.json'])

    def test_locked_archive_is_upgraded(self):
        self.add_packed('a', {'old.py': ''}, version='1.0.0')
        cleanup = self.cleanup('a')
        package_file = self.archive_path('a')
        locked = {package_file}
        rename = os.rename

        def rename_unless_locked(src, dst):
            if src in locked:
                raise PermissionError(13, 'Permission denied')
            rename(src, dst)

        self.patch(os, 'rename', rename_unless_locked)
        self.assertIsNone(cleanup.manager.install_package('a'))
        self.assertEqual('1.0.0', cleanup.manager.get_version('a'))

        # restart
        locked.clear()
        self.assertEqual({'a'}, self.cleanup('a').cleanup_pending_packages())
        self.assertEqual(['a.sublime-package'], os.listdir(self.installed_packages_dir))
        self.assertEqual('2.0.0', cleanup.manager.get_version('a'))
        self.assertIn('new.py', self.read_packed('a'))

    def test_remove_directory(self):
        self.add_unpacked('a', {'package-control.cleanup': '', 'sub/a.py': ''})
        self.assertEqual(set(), self.cleanup().cleanup_pending_packages())
        self.assertEqual([], os.listdir(self.packages_dir))

    def test_directory_which_is_still_locked(self):
        for marker in ('package-control.cleanup', 'package-control.reinstall'):
            self.add_unpacked('a', {marker: '', 'a.py': ''})
            for name in ('clear_directory', 'delete_directory'):
                self.patch(package_cleanup, name, lambda path, *args: os.remove(os.path.join(path, marker)))
            cleanup = self.cleanup('a')
            cleanup.cleanup_pending_packages()
            self.assertEqual({'a'}, cleanup.failed_cleanup)
            # try again at next start
            self.assertEqual({marker: b'', 'a.py': b''}, self.read_unpacked('a'))
            os.remove(os.path.join(self.package_path('a'), marker))

    def test_reinstall(self):
        self.add_unpacked('a', {'package-control.reinstall': '', 'old.py': ''})
        cleanup = self.cleanup('a')
        self.downloads[URL] = archive({'.no-sublime-package': '', 'new.py': ''})
        self.assertEqual({'a'}, cleanup.cleanup_pending_packages())
        self.assertEqual(
            {'.no-sublime-package', 'new.py', 'package-metadata.json'},
            set(self.read_unpacked('a')) - {'.python-version'}
        )

    def test_reinstall_completes_deferred_upgrade(self):
        self.add_unpacked('a', {
            'package-control.reinstall': '',
            'package-metadata.json': '{"name": "a", "version": "1.0.0", "install_time": 1234}',
        })
        cleanup = self.cleanup('a')
        self.assertEqual({'a'}, cleanup.cleanup_pending_packages())
        metadata = json.loads(self.read_packed('a')['package-metadata.json'].decode('utf-8'))
        self.assertEqual(('2.0.0', 1234), (metadata['version'], metadata['install_time']))
        self.assertIn('upgrade_time', metadata)
        self.assertFalse(os.path.exists(self.package_path('a')))

    def test_reinstall_prefers_mature_releases(self):
        for expected, version, releases in (
            ('2.0.0', '1.0.0', [release('3.0.0', FRESH), release('2.0.0', OLD)]),
            ('3.0.0', '1.0.0', [release('3.0.0', OLD), release('2.0.0', OLD)]),
            # don't restore or downgrade a replaced version
            ('3.0.0', '2.0.0', [release('3.0.0', FRESH), release('2.0.0', OLD)]),
            ('3.0.0', '2.1.0', [release('3.0.0', FRESH), release('2.0.0', OLD)]),
            # something needs to be installed
            ('3.0.0', '1.0.0', [release('3.0.0', FRESH)]),
            # new installations prefer old enough releases, too
            ('2.0.0', None, [release('3.0.0', FRESH), release('2.0.0', OLD)]),
            ('3.0.0', None, [release('3.0.0', FRESH)]),
        ):
            self.add_unpacked('a', {'package-control.reinstall': ''}, version=version)
            cleanup = self.cleanup(min_release_age=36)
            cleanup.manager.registry.packages['a'] = package('a', *releases)
            for info in releases:
                self.downloads[info['url']] = archive({'new.py': ''})
            cleanup.cleanup_pending_packages()
            self.assertEqual(expected, cleanup.manager.get_version('a'))
            cleanup.manager.delete_package('a')

    def test_failed_reinstall_is_retried_at_next_start(self):
        self.add_unpacked('a', {'package-control.reinstall': '', 'old.py': ''})
        self.add_unpacked('b', {'package-control.reinstall': '', 'old.py': ''}, version='1.0.0')
        self.pc_settings['installed_packages'] = ['a', 'b']
        cleanup = self.cleanup('a', 'b')
        self.downloads.clear()
        self.assertEqual({'a', 'b'}, cleanup.cleanup_pending_packages())
        self.assertEqual({'package-control.reinstall': b''}, self.read_unpacked('a'))
        self.assertEqual({'package-control.reinstall', 'package-metadata.json'}, set(self.read_unpacked('b')))

        self.assertEqual({'a', 'b'}, self.cleanup('a', 'b').cleanup_pending_packages())
        self.assertEqual(['a.sublime-package', 'b.sublime-package'], sorted(os.listdir(self.installed_packages_dir)))

    def test_directory_renamed_by_user_becomes_unmanaged(self):
        self.add_unpacked('fork', {'package-metadata.json': '{"name": "a", "version": "1.0.0"}', 'a.py': ''})
        self.add_unpacked('b', {}, version='1.0.0')
        self.assertEqual({'fork', 'b'}, self.cleanup().cleanup_pending_packages())
        self.assertEqual({'a.py': b''}, self.read_unpacked('fork'))
        self.assertTrue(self.manager().is_managed('b'))

    def test_malformed_metadata(self):
        for content in (b'{', b'{}', b'\xff', b'[]', b'null'):
            self.add_unpacked('a', {'package-metadata.json': content})
            self.assertEqual({'a'}, self.cleanup().cleanup_pending_packages())
            self.assertEqual({'package-metadata.json': content}, self.read_unpacked('a'))


class SynchronizePackagesTests(CleanupTestCase):
    def setUp(self):
        super().setUp()
        self.pc_settings['installed_packages'] = ['a']

    def test_remove_orphaned_packages(self):
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('orphaned', {}, version='1.0.0')
        self.add_packed('unmanaged', {})
        found = self.installed()
        self.assertEqual(set(), self.cleanup(remove_orphaned=False).remove_orphaned_packages(found))
        self.assertEqual(found, self.installed())
        self.assertEqual({'orphaned'}, self.cleanup().remove_orphaned_packages(found))
        self.assertEqual({'a', 'unmanaged'}, self.installed())

    def test_install_missing_packages(self):
        self.cleanup('a', 'b', install_missing=False).install_missing_packages(set())
        self.assertEqual(set(), self.installed())
        self.cleanup('a', 'b').install_missing_packages(set())
        self.assertEqual({'a'}, self.installed())

    def test_unavailable_packages_are_not_forgotten(self):
        # they may be available again or on another machine sharing the settings
        self.cleanup('b').install_missing_packages(set())
        self.assertEqual(['a'], self.pc_settings['installed_packages'])

    def test_nothing_is_missing(self):
        self.add_packed('a', {}, version='1.0.0')
        self.cleanup('a', 'b').install_missing_packages({'a'})
        self.assertEqual([], self.requests)


class MigrateIncompatiblePackagesTests(CleanupTestCase):
    def setUp(self):
        super().setUp()
        for name, sublime_text in (('compatible', '*'), ('outdated', '<3000'), ('unavailable', '<3000')):
            self.add_packed(name, {'package-metadata.json': json.dumps({
                'name': name, 'version': '1.0.0', 'sublime_text': sublime_text, 'platforms': ['*'],
            })})

    def test_migrate(self):
        cleanup = self.cleanup('compatible', 'outdated')
        self.assertEqual({'unavailable'}, cleanup.migrate_incompatible_packages(self.installed()))
        self.assertEqual({'compatible', 'outdated'}, self.installed())
        self.assertIn('new.py', self.read_packed('outdated'))
        self.assertNotIn('new.py', self.read_packed('compatible'))
        self.assertEqual([], self.preferences['ignored_packages'])
        self.assertIn('unavailable', self.show_message.call_args[0][0])

    def test_migration_prefers_mature_releases(self):
        for expected, releases in (
            ('2.0.0', [release('3.0.0', FRESH), release('2.0.0', OLD)]),
            # a release of the installed version may be built for the current ST
            ('1.0.0', [release('3.0.0', FRESH), release('1.0.0', OLD)]),
            # don't downgrade
            ('3.0.0', [release('3.0.0', FRESH), release('0.9.0', OLD)]),
            # something needs to be installed
            ('3.0.0', [release('3.0.0', FRESH)]),
        ):
            self.add_packed('outdated', {'package-metadata.json': json.dumps({
                'name': 'outdated', 'version': '1.0.0', 'sublime_text': '<3000', 'platforms': ['*'],
            })})
            cleanup = self.cleanup(min_release_age=36)
            cleanup.manager.registry.packages['outdated'] = package('outdated', *releases)
            for info in releases:
                self.downloads[info['url']] = archive({'new.py': ''})
            cleanup.migrate_incompatible_packages({'outdated'})
            self.assertEqual(expected, cleanup.manager.get_version('outdated'))

    def test_failure_does_not_affect_other_packages(self):
        cleanup = self.cleanup('outdated', 'unavailable')
        install_package = cleanup.manager.install_package

        def install(name, *args):
            if name == 'outdated':
                raise ZeroDivisionError
            return install_package(name, *args)

        cleanup.manager.install_package = install
        with mock.patch.object(package_cleanup.traceback, 'print_tb'):
            cleanup.migrate_incompatible_packages(self.installed())
        self.assertIn('new.py', self.read_packed('unavailable'))
        self.assertEqual([], self.preferences['ignored_packages'])

    def migrate_with_failures(self, cleanup):
        """
        :return:
            A tuple of removed packages and the message of the error dialog
        """

        dialog = mock.Mock()
        self.patch(show_error, 'show_error', dialog)
        removed = cleanup.migrate_incompatible_packages(self.installed())
        self.assertEqual(1, dialog.call_count)
        self.assertEqual([], self.preferences.get('ignored_packages', []))
        return removed, dialog.call_args[0][1]

    def test_packages_are_kept_if_sources_are_unreachable(self):
        cleanup = self.cleanup()
        cleanup.manager.registry.failures = Failures({'https://example.com': NetworkException('timed out')})
        removed, message = self.migrate_with_failures(cleanup)
        self.assertEqual(set(), removed)
        self.assertEqual({'compatible', 'outdated', 'unavailable'}, self.installed())
        self.assertIn(': outdated, unavailable', message)
        self.assertIn('Network connection failed', message)
        self.assertEqual([], self.show_message.mock_calls)

    def test_packages_are_kept_if_download_fails(self):
        cleanup = self.cleanup('compatible', 'outdated')

        def http_get(url, *args):
            raise NetworkException('timed out downloading {}'.format(url))

        self.patch(package_manager, 'http_get', http_get)
        removed, message = self.migrate_with_failures(cleanup)
        # the one without any compatible release is removed nevertheless
        self.assertEqual({'unavailable'}, removed)
        self.assertEqual({'compatible', 'outdated'}, self.installed())
        self.assertIn(': outdated\n', message)
        self.assertIn(URL, message)

    def test_disabled_packages_are_skipped(self):
        self.preferences['ignored_packages'] = ['outdated', 'unavailable']
        cleanup = self.cleanup('compatible', 'outdated')
        self.assertEqual(set(), cleanup.migrate_incompatible_packages(self.installed()))
        self.assertEqual({'compatible', 'outdated', 'unavailable'}, self.installed())
        self.assertEqual([], self.requests)


class CleanupTests(CleanupTestCase):

    """
    The whole sequence performed when starting ST
    """

    def test_up_to_date_installation(self):
        self.pc_settings['installed_packages'] = ['a', 'Package Control']
        self.preferences['ignored_packages'] = ['a', 'Vintage']
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('Package Control', {}, version='1.0.0')
        add_files(self.default_packages_dir, {'Vintage.sublime-package': ''})
        self.cleanup('a', 'Package Control').cleanup()
        self.assertEqual({'a', 'Package Control'}, self.installed())
        self.assertEqual(['a', 'Vintage'], self.preferences['ignored_packages'])
        self.assertEqual([], self.requests)
        self.assertEqual([], self.saved_settings)
        self.assertEqual([], self.show_error.mock_calls + self.show_message.mock_calls)

    def test_package_control_never_removes_itself(self):
        self.add_packed('Package Control', {}, version='1.0.0')
        self.cleanup().cleanup()
        self.assertEqual({'Package Control'}, self.installed())
        self.assertEqual(['Package Control'], self.pc_settings['installed_packages'])

    def test_interrupted_operation(self):
        self.pc_settings['installed_packages'] = ['a', 'b', 'Package Control']
        self.pc_settings['in_process_packages'] = ['a']
        self.preferences['ignored_packages'] = ['a', 'b', 'removed']
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('b', {}, version='1.0.0')
        self.add_packed('Package Control', {}, version='1.0.0')
        self.cleanup().cleanup()
        # disabled by user
        self.assertEqual(['b'], self.preferences['ignored_packages'])
        self.assertEqual([], self.pc_settings['in_process_packages'])

    def test_synchronized_settings(self):
        self.pc_settings['installed_packages'] = ['missing', 'Package Control']
        self.add_packed('orphaned', {}, version='1.0.0')
        self.add_packed('Package Control', {}, version='1.0.0')
        self.cleanup('missing', 'orphaned', 'Package Control').cleanup()
        self.assertEqual({'missing', 'Package Control'}, self.installed())
        self.assertEqual(['missing', 'Package Control'], self.pc_settings['installed_packages'])
        self.assertEqual([], self.preferences['ignored_packages'])

    def test_library_sharing_modules_with_an_orphaned_one(self):
        # e.g. `yaml` is part of PyYAML and pyyaml
        self.add_packed('Package Control', {
            '.python-version': PYTHON, 'dependencies.json': '{"*": {"*": ["new"]}}',
        }, version='1.0.0')
        add_files(self.lib_dirs[PYTHON], {
            'shared.py': '',
            'old-1.0.dist-info/METADATA': 'Name: old\nVersion: 1.0\n',
            'old-1.0.dist-info/INSTALLER': 'Package Control\n',
            'old-1.0.dist-info/RECORD': 'shared.py,sha256=0,0\nold-1.0.dist-info/RECORD,,\n',
        })
        cleanup = self.cleanup('Package Control')
        cleanup.manager.registry.libraries['new'] = {'name': 'new', 'releases': [release('2.0.0', OLD)]}
        self.downloads[URL] = archive({'all/shared.py': ''})
        cleanup.cleanup()
        self.assertEqual({Library('new', PYTHON)}, list_all())
        self.assertIn('shared.py', os.listdir(self.lib_dirs[PYTHON]))
        self.assertTrue(cleanup.updated_libraries)
        self.assertEqual(1, self.show_message.call_count)

    def test_python_environments(self):
        self.patch(sys_path, 'python_versions', lambda: ('3.8',))
        for name in ('python33', 'python38', 'python314'):
            add_files(self.make_dir('Lib', name), {'module.py': ''})
        for setting, expected in ((False, ['module.py']), (True, [])):
            self.cleanup(remove_orphaned_environments=setting).cleanup_python_environments()
            for name in ('python33', 'python314'):
                self.assertEqual(expected, os.listdir(os.path.join(self.data_dir, 'Lib', name)))
            self.assertEqual(['module.py'], os.listdir(os.path.join(self.data_dir, 'Lib', 'python38')))

    def test_failure_is_reported(self):
        self.add_unpacked('a', {'package-control.cleanup': ''})
        self.patch(package_cleanup, 'delete_directory', lambda path: False)
        self.cleanup().cleanup()
        self.assertEqual('a', self.show_error.call_args[0][1])

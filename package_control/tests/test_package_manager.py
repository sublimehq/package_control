import datetime
import hashlib
import io
import json
import os
import shutil
import struct
import unittest
from unittest import mock
import warnings
import zipfile

from .. import package_manager
from ..library import Library
from ..package_cleanup import PackageCleanup
from ..package_io import get_package_cache_dir, get_package_module_cache_dir
from ..sys_path import python_versions
from ._fakes import OLD, PYTHON, SandboxTestCase, add_files, archive, package, read_files, release

URL = release('2.0.0', OLD)['url']


def fail(*args, **kwargs):
    raise PermissionError(13, 'Permission denied')


class InstallTestCase(SandboxTestCase):
    def install(self, files, name='a', **release_info):
        """
        Install or upgrade a package to version 2.0.0

        :param files:
            A dict of file names and contents of the archive or its binary content.

        :param name:
            The name of the package to install or upgrade

        :param release_info:
            Values to overwrite in release information

        :return:
            The result of ``PackageManager.install_package()``
        """

        self.downloads[URL] = files if isinstance(files, bytes) else archive(files)
        manager = self.manager([package(name, dict(release('2.0.0', OLD), **release_info))])
        return manager.install_package(name)

    def metadata(self, files):
        return json.loads(files['package-metadata.json'].decode('utf-8'))

    def backups(self):
        """
        :return:
            A dict of backed up files relative to the backup's timestamp
        """

        files = read_files(os.path.join(self.data_dir, 'Backup'))
        return {name.split('/', 1)[1]: content for name, content in files.items()}

    def lock_directory(self, name):
        """
        Simulate a package directory, which can neither be moved nor removed

        :return:
            A set of locked paths, to be cleared for unlocking
        """

        locked = {self.package_path(name)}
        rename = os.rename
        delete_directory = package_manager.delete_directory
        self.patch(os, 'rename', lambda src, dst: fail() if src in locked else rename(src, dst))
        self.patch(
            package_manager, 'delete_directory',
            lambda directory, **kwargs: directory not in locked and delete_directory(directory, **kwargs)
        )
        return locked

    def lock_file(self, path):
        """
        Simulate a file, which can neither be renamed nor removed, e.g. as it is open

        :return:
            A set of locked paths, to be cleared for unlocking
        """

        locked = {path}
        rename = os.rename
        remove = os.remove
        self.patch(os, 'rename', lambda src, dst: fail() if src in locked else rename(src, dst))
        self.patch(os, 'remove', lambda path: fail() if path in locked else remove(path))
        return locked


class DeferredUnpackedPackageTests(InstallTestCase):

    """
    A locked directory is replaced at next start
    """

    def defer(self, files=None, version='1.0.0'):
        self.add_unpacked('a', {'old.py': ''}, version=version)
        locked = self.lock_directory('a')
        self.assertIsNone(self.install(files or {'.no-sublime-package': '', 'new.py': 'new'}))
        # restart of ST without network connection
        locked.clear()
        self.downloads.clear()
        del self.requests[:]

    def restart(self):
        """
        :return:
            The ``PackageCleanup`` after completing pending operations
        """

        cleanup = PackageCleanup.__new__(PackageCleanup)
        cleanup.manager = self.manager([package('a', release('2.0.0', OLD))])
        cleanup.notification = mock.Mock()
        cleanup.failed_cleanup = set()
        self.assertEqual({'a'}, cleanup.cleanup_pending_packages())
        return cleanup

    def assert_upgraded(self):
        files = self.read_unpacked('a')
        files.pop('.python-version', None)
        self.assertEqual({'.no-sublime-package', 'new.py', 'package-metadata.json'}, set(files))
        self.assertEqual(b'new', files['new.py'])
        self.assertEqual('2.0.0', self.metadata(files)['version'])
        self.assertEqual(['a'], self.pc_settings['installed_packages'])

    def test_upgrade_is_completed_offline(self):
        self.defer()
        self.assertNotIn('new.py', self.read_unpacked('a'))
        cleanup = self.restart()
        self.assert_upgraded()
        self.assertIn('upgrade_time', self.metadata(self.read_unpacked('a')))
        self.assertEqual([], self.requests)
        self.assertEqual(set(), cleanup.failed_cleanup)
        cleanup.notification.discard.assert_called_once_with({'a'})

    def test_installation_is_completed_offline(self):
        self.defer(version=None)
        self.restart()
        self.assert_upgraded()
        self.assertNotIn('upgrade_time', self.metadata(self.read_unpacked('a')))
        self.assertEqual([], self.requests)

    def test_failure_is_retried_at_next_start(self):
        self.defer()
        with mock.patch.object(shutil, 'copyfileobj', fail):
            self.assertEqual({'a'}, self.restart().failed_cleanup)
        files = self.read_unpacked('a')
        self.assertIn('package-control.reinstall', files)
        self.assertEqual('1.0.0', self.metadata(files)['version'])
        self.restart()
        self.assert_upgraded()
        self.assertEqual([], self.requests)

    def test_download_if_archive_could_not_be_kept(self):
        data = archive({'.no-sublime-package': '', 'new.py': 'new'})
        # only used to add information to the kept archive of unpacked packages
        with mock.patch.object(zipfile.ZipFile, 'writestr', fail):
            self.defer(data)
        self.downloads[URL] = archive({'.no-sublime-package': '', 'new.py': 'new'})
        self.restart()
        self.assert_upgraded()
        self.assertEqual([URL], self.requests)

    @unittest.skipIf(os.name == 'nt', 'Not supported by Windows')
    def test_executable_files(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as fobj:
            for name, mode in (('.no-sublime-package', 0o644), ('run.sh', 0o755)):
                info = zipfile.ZipInfo('a-main/' + name)
                info.create_system = package_manager.ZIP_UNIX_SYSTEM
                info.external_attr = mode << 16
                fobj.writestr(info, '')
        self.defer(data.getvalue())
        self.restart()
        self.assertTrue(os.access(os.path.join(self.package_path('a'), 'run.sh'), os.X_OK))


class InstallPackedPackageTests(InstallTestCase):
    def test_install(self):
        self.assertIs(True, self.install({'plugin.py': 'code', 'messages/a.txt': 'text'}))
        files = self.read_packed('a')
        self.assertEqual(b'code', files['plugin.py'])
        self.assertEqual(b'text', files['messages/a.txt'])
        self.assertFalse(os.path.exists(self.package_path('a')))
        self.assertEqual(['a'], self.pc_settings['installed_packages'])

        metadata = self.metadata(files)
        self.assertEqual('a', metadata['name'])
        self.assertEqual('2.0.0', metadata['version'])
        self.assertEqual('*', metadata['sublime_text'])
        self.assertEqual(['*'], metadata['platforms'])
        self.assertEqual(OLD, metadata['release_time'])
        self.assertIn('install_time', metadata)
        self.assertNotIn('upgrade_time', metadata)

    def test_metadata_of_archive_is_ignored(self):
        for prefix in ('', 'repo/'):
            self.assertIs(True, self.install({
                prefix + 'plugin.py': '',
                prefix + 'package-metadata.json': '{"name": "b", "version": "0.1.0"}',
                prefix + 'sub/package-metadata.json': 'data',
            }))
            with zipfile.ZipFile(self.archive_path('a')) as fobj:
                self.assertEqual(1, fobj.namelist().count('package-metadata.json'))
            files = self.read_packed('a')
            metadata = self.metadata(files)
            self.assertEqual(('a', '2.0.0'), (metadata['name'], metadata['version']), prefix)
            self.assertEqual(b'data', files['sub/package-metadata.json'])

    def test_checksum(self):
        content = archive({'plugin.py': ''})
        checksum = hashlib.sha256(content).hexdigest()
        for sha256 in (checksum, checksum.upper()):
            self.assertIs(True, self.install(content, sha256=sha256))

    def test_trusted_unencrypted_downloads(self):
        content = archive({'plugin.py': ''})
        for url, sha256, settings in (
            ('http://example.com/a.zip', hashlib.sha256(content).hexdigest(), {}),
            ('http://localhost:8000/a.zip', None, {}),
            ('http://127.0.0.1/a.zip', None, {}),
            ('http://[::1]:8000/a.zip', None, {}),
            ('http://Intranet:8000/a.zip', None, {'unverified_http_downloads': ['intranet']}),
        ):
            self.downloads[url] = content
            info = dict(release('2.0.0', OLD), url=url, sha256=sha256)
            manager = self.manager([package('a', info)], **settings)
            self.assertIs(True, manager.install_package('a'), url)

    def test_common_folder_is_stripped(self):
        self.install({'repo-2.0.0/plugin.py': '', 'repo-2.0.0/sub/module.py': ''})
        files = set(self.read_packed('a')) - {'.python-version'}
        self.assertEqual({'package-metadata.json', 'plugin.py', 'sub/module.py'}, files)

    def test_other_folders_are_kept(self):
        for files in (
            # a single file has no common folder
            {'sub/a.py'},
            {'sub/a.py', 'other/a.py'},
            {'sub/a.py', 'sub-2/a.py'},
            {'sub/a.py', 'a.py'},
        ):
            self.install(dict.fromkeys(files, ''))
            self.assertEqual(files, set(self.read_packed('a')) - {'.python-version', 'package-metadata.json'})

    def test_directory_entries_are_ignored(self):
        self.install({'repo/': '', 'repo/plugin.py': '', 'repo/sub/': '', 'repo/sub/module.py': ''})
        files = set(self.read_packed('a')) - {'.python-version'}
        self.assertEqual({'package-metadata.json', 'plugin.py', 'sub/module.py'}, files)

    def test_redundant_path_components_are_dropped(self):
        for marker in ('other.py', '.no-sublime-package'):
            for prefix in ('./', './repo/', 'repo/./', './/repo//'):
                self.assertIs(True, self.install({
                    prefix + marker: '',
                    prefix + '__init__.py': '',
                    prefix + './sub//a.py': 'text',
                    prefix + '.python-version': PYTHON,
                }))
                files = self.read_packed('a') if marker == 'other.py' else self.read_unpacked('a')
                self.assertEqual({marker, '.python-version', 'package-metadata.json', 'sub/a.py'}, set(files), prefix)
                self.assertEqual(b'text', files['sub/a.py'])
                self.assertEqual(PYTHON, self.metadata(files)['python_version'])

    def test_common_folder_of_directory_entries(self):
        # zips of GitHub etc. contain entries for directories, which tell the root
        # folder, even if it contains a single file or folder only
        for entries, expected in (
            (('repo/', 'repo/plugin.py'), {'plugin.py'}),
            (('repo/', 'repo/sub/', 'repo/sub/a.py'), {'sub/a.py'}),
            (('repo/', 'repo/sub/', 'repo/sub/a.py', 'repo/sub/b.py'), {'sub/a.py', 'sub/b.py'}),
            (('./', './repo/', './repo/sub/', './repo/sub/a.py'), {'sub/a.py'}),
            # no common folder
            (('repo/', 'repo/a.py', 'other/'), {'repo/a.py'}),
            (('sub/', 'sub/a.py', 'b.py'), {'sub/a.py', 'b.py'}),
        ):
            self.assertIs(True, self.install(dict.fromkeys(entries, '')))
            files = set(self.read_packed('a')) - {'.python-version', 'package-metadata.json'}
            self.assertEqual(expected, files, entries)

        # special files are found in the root folder
        self.assertIs(True, self.install({'repo/': '', 'repo/.no-sublime-package': ''}))
        self.assertEqual({'.no-sublime-package', 'package-metadata.json'},
                         set(self.read_unpacked('a')) - {'.python-version'})

    def test_python_package_files_are_dropped(self):
        # they'd prevent ST from loading plugins, but are required within sub modules
        self.install({'repo/__init__.py': '', 'repo/__main__.py': '', 'repo/sub/__init__.py': ''})
        files = set(self.read_packed('a')) - {'.python-version'}
        self.assertEqual({'package-metadata.json', 'sub/__init__.py'}, files)

    def test_vcs_directories_are_skipped(self):
        vcs_files = (
            '.git/config', '.git/HEAD', '.GIT/hooks/pre-commit', 'sub/.Git', '.hg/hgrc', 'sub/.HG/hgrc',
            # Windows ignores trailing dots and spaces
            '.git./config', '.hg /hgrc',
        )
        other_files = {'.gitignore', '.github/a.yml', '.hgtags', 'git/a.py', 'a.git/b'}
        for marker in ('.no-sublime-package', 'plugin.py'):
            for prefix in ('', 'repo/'):
                files = dict.fromkeys(other_files.union(vcs_files), '')
                files[marker] = ''
                self.assertIs(True, self.install({prefix + name: files[name] for name in files}))
                installed = self.read_packed('a') if marker == 'plugin.py' else self.read_unpacked('a')
                self.assertEqual(
                    other_files | {marker},
                    set(installed) - {'.python-version', 'package-metadata.json'},
                    (marker, prefix)
                )
                self.assertFalse(self.manager().is_vcs_package('a'))

    def test_upgrade(self):
        self.add_packed('a', {
            'old.py': '',
            'package-metadata.json': '{"version": "1.0.0", "install_time": 1234}'
        })
        self.assertIs(True, self.install({'new.py': ''}))
        files = self.read_packed('a')
        self.assertIn('new.py', files)
        self.assertNotIn('old.py', files)
        metadata = self.metadata(files)
        self.assertEqual('2.0.0', metadata['version'])
        self.assertEqual(1234, metadata['install_time'])
        self.assertIn('upgrade_time', metadata)
        # no temporary files are left
        self.assertEqual(['a.sublime-package'], os.listdir(self.installed_packages_dir))

    def test_upgrade_keeps_overrides(self):
        self.add_packed('a', {'plugin.py': 'old'}, version='1.0.0')
        self.add_unpacked('a', {'plugin.py': 'override'})
        self.assertIs(True, self.install({'plugin.py': 'new'}))
        self.assertEqual(b'new', self.read_packed('a')['plugin.py'])
        self.assertEqual({'plugin.py': b'override'}, self.read_unpacked('a'))

    def test_upgrade_replaces_managed_directory(self):
        self.add_unpacked('a', {'plugin.py': 'old'}, version='1.0.0')
        self.assertIs(True, self.install({'plugin.py': 'new'}))
        self.assertEqual(b'new', self.read_packed('a')['plugin.py'])
        self.assertFalse(os.path.exists(self.package_path('a')))
        self.assertEqual(b'old', self.backups()['a/plugin.py'])

    def test_leftovers_of_managed_directory_are_removed_at_next_start(self):
        self.add_unpacked('a', {'plugin.py': 'old'}, version='1.0.0')
        self.lock_directory('a')
        self.assertIs(True, self.install({'plugin.py': 'new'}))
        self.assertEqual(b'new', self.read_packed('a')['plugin.py'])
        self.assertIn('package-control.cleanup', self.read_unpacked('a'))

    def test_locked_archive_is_replaced_at_next_start(self):
        self.add_packed('a', {'plugin.py': 'old'}, version='1.0.0')
        files = self.read_packed('a')
        self.lock_file(self.archive_path('a'))
        self.assertIsNone(self.install({'plugin.py': 'new'}))
        self.assertEqual(files, self.read_packed('a'))
        self.assertEqual(['a'], self.pc_settings['installed_packages'])
        self.assertEqual(
            ['a.sublime-package', 'a.sublime-package-new'],
            sorted(os.listdir(self.installed_packages_dir))
        )
        with zipfile.ZipFile(self.archive_path('a') + '-new') as fobj:
            self.assertEqual(b'new', fobj.read('plugin.py'))

    def test_deferred_upgrade_is_replaced(self):
        self.add_packed('a', {}, version='1.0.0')
        locked = self.lock_file(self.archive_path('a'))
        self.assertIsNone(self.install({'plugin.py': 'first'}))
        self.assertIsNone(self.install({'plugin.py': 'second'}))
        with zipfile.ZipFile(self.archive_path('a') + '-new') as fobj:
            self.assertEqual(b'second', fobj.read('plugin.py'))
        # it must not replace a newer version at next start
        locked.clear()
        self.assertIs(True, self.install({'plugin.py': 'third'}))
        self.assertEqual(['a.sublime-package'], os.listdir(self.installed_packages_dir))

    def test_installed_version_is_restored_if_new_one_can_not_be_moved(self):
        self.add_packed('a', {}, version='1.0.0')
        files = self.read_packed('a')
        self.lock_file(self.archive_path('a') + '-tmp')
        self.assertIsNone(self.install({'plugin.py': 'new'}))
        self.assertEqual(files, self.read_packed('a'))
        self.assertIn('a.sublime-package-new', os.listdir(self.installed_packages_dir))
        self.assertNotIn('a.sublime-package-old', os.listdir(self.installed_packages_dir))

    def test_replaced_archive_which_can_not_be_removed_is_moved_to_trash(self):
        self.add_packed('a', {}, version='1.0.0')
        remove = os.remove
        old_file = self.archive_path('a') + '-old'
        self.patch(os, 'remove', lambda path: fail() if path == old_file else remove(path))
        self.assertIs(True, self.install({'plugin.py': 'new'}))
        self.assertEqual(['a.sublime-package'], os.listdir(self.installed_packages_dir))
        self.assertEqual(1, len(os.listdir(self.trash_dir)))

    def test_failure_while_writing_archive_keeps_installed_version(self):
        self.add_packed('a', {'plugin.py': 'old'}, version='1.0.0')
        files = self.read_packed('a')
        writestr = zipfile.ZipFile.writestr

        def fail_to_write(self, name, *args):
            if name == 'plugin.py':
                raise OSError(28, 'No space left on device')
            return writestr(self, name, *args)

        content = archive({'other.py': '', 'plugin.py': 'content'})
        self.patch(zipfile.ZipFile, 'writestr', fail_to_write)
        self.assertIs(False, self.install(content))
        self.assertEqual(files, self.read_packed('a'))
        self.assertEqual(['a.sublime-package'], os.listdir(self.installed_packages_dir))


class InstallUnpackedPackageTests(InstallTestCase):
    def test_install(self):
        self.assertIs(True, self.install({
            'repo/.no-sublime-package': '', 'repo/__init__.py': '', 'repo/sub/a.txt': 'text',
        }))
        files = self.read_unpacked('a')
        self.assertEqual(b'text', files['sub/a.txt'])
        self.assertEqual('2.0.0', self.metadata(files)['version'])
        self.assertNotIn('__init__.py', files)
        self.assertFalse(os.path.exists(self.archive_path('a')))
        self.assertEqual(['a'], self.pc_settings['installed_packages'])

    def test_default_package_is_never_packed(self):
        # it would replace the built-in one completely
        self.assertIs(True, self.install({'a.txt': ''}, name='Default'))
        self.assertIn('a.txt', self.read_unpacked('Default'))
        self.assertFalse(os.path.exists(self.archive_path('Default')))

    def test_upgrade_replaces_directory(self):
        self.add_unpacked('a', {'.no-sublime-package': '', 'old.py': ''}, version='1.0.0')
        self.assertIs(True, self.install({'.no-sublime-package': '', 'new.py': ''}))
        files = self.read_unpacked('a')
        self.assertIn('new.py', files)
        self.assertNotIn('old.py', files)
        self.assertIn('a/old.py', self.backups())

    def test_upgrade_replaces_archive(self):
        self.add_packed('a', {'plugin.py': ''}, version='1.0.0')
        self.assertIs(True, self.install({'.no-sublime-package': '', 'plugin.py': ''}))
        self.assertIn('plugin.py', self.read_unpacked('a'))
        self.assertFalse(os.path.exists(self.archive_path('a')))

    def test_hidden_directory_is_not_overwritten(self):
        self.add_unpacked('a', {'.hidden-sublime-package': '', 'user.txt': 'text'})
        self.assertIs(False, self.install({'.no-sublime-package': '', 'user.txt': ''}))
        self.assertEqual({'.hidden-sublime-package': b'', 'user.txt': b'text'}, self.read_unpacked('a'))

    def test_failed_backup_aborts_upgrade(self):
        self.add_unpacked('a', {'user.txt': 'text'}, version='1.0.0')
        files = self.read_unpacked('a')
        self.patch(os, 'rename', fail)
        self.patch(shutil, 'copytree', fail)
        self.assertIs(False, self.install({'.no-sublime-package': '', 'user.txt': ''}))
        self.assertEqual(files, self.read_unpacked('a'))

    def test_failed_extraction_keeps_installed_version(self):
        makedirs = os.makedirs

        def fail_for_sub(path, **kwargs):
            if path.endswith('sub'):
                fail()
            makedirs(path, **kwargs)

        self.add_unpacked('a', {'old.py': ''}, version='1.0.0')
        files = self.read_unpacked('a')
        for owner, name, function in ((shutil, 'copyfileobj', fail), (os, 'makedirs', fail_for_sub)):
            with mock.patch.object(owner, name, function):
                self.assertIs(False, self.install({'.no-sublime-package': '', 'sub/new.py': ''}), name)
                self.assertIs(False, self.install({'.no-sublime-package': '', 'sub/new.py': ''}, name='b'), name)
            self.assertEqual(files, self.read_unpacked('a'), name)
            self.assertEqual(['a'], os.listdir(self.packages_dir), name)

    def test_failure_after_extraction_keeps_installed_version(self):
        self.add_unpacked('a', {'old.py': ''}, version='1.0.0')
        files = self.read_unpacked('a')
        self.patch(json, 'dump', fail)
        self.assertIs(False, self.install({'.no-sublime-package': '', 'new.py': ''}))
        self.assertEqual(files, self.read_unpacked('a'))

    def test_installed_version_is_copied_back(self):
        self.add_unpacked('a', {'old.py': ''}, version='1.0.0')
        files = self.read_unpacked('a')
        backup = os.path.join(self.data_dir, 'Backup')
        rename = os.rename
        self.patch(os, 'rename', lambda src, dst: fail() if src.startswith(backup) else rename(src, dst))
        with mock.patch.object(json, 'dump', fail):
            self.assertIs(False, self.install({'.no-sublime-package': '', 'new.py': ''}))
        self.assertEqual(files, self.read_unpacked('a'))

    def test_deferred_upgrade_of_locked_package(self):
        self.pc_settings['installed_packages'] = ['old']
        self.add_unpacked('old', {}, version='1.0.0')
        self.downloads[URL] = archive({'.no-sublime-package': '', 'new.py': ''})
        manager = self.manager([package('new', release('2.0.0', OLD))])
        manager.registry.packages['old'] = manager.registry.packages['new']
        self.lock_directory('new')
        self.assertIsNone(manager.install_package('old'))
        self.assertEqual({'name': 'new', 'version': '1.0.0'}, self.metadata(self.read_unpacked('new')))
        self.assertEqual({'new'}, manager.list_packages())
        # must not be removed as orphaned package at next start
        self.assertEqual(['new'], self.pc_settings['installed_packages'])

    def test_failure_while_writing_archive_does_not_rename_package(self):
        self.pc_settings['installed_packages'] = ['old']
        self.add_unpacked('old', {'old.py': ''}, version='1.0.0')
        self.downloads[URL] = archive({'new.py': ''})
        manager = self.manager([package('new', release('2.0.0', OLD))])
        manager.registry.packages['old'] = manager.registry.packages['new']
        files = self.read_unpacked('old')
        with mock.patch.object(zipfile.ZipFile, 'writestr', fail):
            self.assertIs(False, manager.install_package('old'))
        self.assertEqual(files, self.read_unpacked('old'))
        self.assertEqual(['old'], os.listdir(self.packages_dir))
        self.assertEqual([], os.listdir(self.installed_packages_dir))
        self.assertEqual(['old'], self.pc_settings['installed_packages'])

    def test_renamed_package_stays_managed_if_upgrade_fails(self):
        self.pc_settings['installed_packages'] = ['old']
        self.add_unpacked('old', {'old.py': ''}, version='1.0.0')
        self.downloads[URL] = archive({'.no-sublime-package': '', 'new.py': ''})
        manager = self.manager([package('new', release('2.0.0', OLD))])
        manager.registry.packages['old'] = manager.registry.packages['new']
        with mock.patch.object(shutil, 'copyfileobj', fail):
            self.assertIs(False, manager.install_package('old'))
        files = self.read_unpacked('new')
        self.assertEqual({'old.py', 'package-metadata.json'}, set(files))
        self.assertEqual({'name': 'new', 'version': '1.0.0'}, self.metadata(files))
        self.assertEqual(['new'], self.pc_settings['installed_packages'])

    def test_new_version_is_not_mixed_with_leftovers(self):
        self.add_unpacked('a', {'old.py': ''}, version='1.0.0')
        self.lock_directory('a')
        self.assertIsNone(self.install({'.no-sublime-package': '', 'new.py': ''}))
        files = self.read_unpacked('a')
        self.assertIn('package-control.reinstall', files)
        self.assertNotIn('new.py', files)

    @unittest.skipIf(os.name == 'nt', 'Not supported by Windows')
    def test_executable_files(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as fobj:
            for name, mode in (('.no-sublime-package', 0o644), ('run.sh', 0o755), ('a.txt', 0o644)):
                info = zipfile.ZipInfo(name)
                info.create_system = package_manager.ZIP_UNIX_SYSTEM
                info.external_attr = mode << 16
                fobj.writestr(info, '')
        self.assertIs(True, self.install(data.getvalue()))
        self.assertTrue(os.access(os.path.join(self.package_path('a'), 'run.sh'), os.X_OK))
        self.assertFalse(os.access(os.path.join(self.package_path('a'), 'a.txt'), os.X_OK))


class RejectPackageTests(InstallTestCase):

    """
    Neither installed files nor settings must be modified, if a package can't be installed.
    """

    def assert_rejected(self, *args, **kwargs):
        self.add_packed('a', {'plugin.py': ''}, version='1.0.0')
        files = read_files(self.data_dir)
        self.assertIs(False, self.install(*args, **kwargs))
        self.assertEqual(files, read_files(self.data_dir))
        self.assertEqual({}, self.pc_settings)

    def test_corrupt_duplicates_within_archive(self):
        for marker in ('other.py', '.no-sublime-package'):
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as fobj:
                fobj.writestr(marker, '')
                fobj.writestr('plugin.py', 'first copy')
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore')
                    fobj.writestr('plugin.py', 'second')
            self.assert_rejected(data.getvalue().replace(b'first copy', b'damaged...'))

    def test_files_which_are_folders(self):
        for files in (
            ('a', 'a/b.py'),
            ('a/b', 'a.py', 'a/b/c.py'),
            ('repo/a', 'repo/a/b.py'),
            ('./a', 'a//b.py'),
            # written after extraction
            ('package-metadata.json/a',),
            ('repo/.python-version/a', 'repo/b.py'),
        ):
            prefix = 'repo/' if files[0].startswith('repo/') else ''
            self.assert_rejected(dict.fromkeys(files + (prefix + '.no-sublime-package',), ''))

    def test_conflicts_do_not_matter_for_packed_packages(self):
        self.assertIs(True, self.install({'a': '', 'a/b.py': '', 'a.py': ''}))

    def test_checksum_mismatch(self):
        self.assert_rejected({'plugin.py': ''}, sha256='0' * 64)

    def test_unencrypted_download_without_checksum(self):
        for host in ('example.com', 'localhost.example.com', '127.example.com'):
            url = 'http://{}/a.zip'.format(host)
            self.downloads[url] = archive({'plugin.py': ''})
            self.assert_rejected({'plugin.py': ''}, url=url)
        self.assertEqual([], self.requests)

    def test_corrupt_archive(self):
        self.assert_rejected(b'no zip archive')

    def test_corrupt_files_within_archive(self):
        for marker in ('other.py', '.no-sublime-package'):
            # wrong checksum
            content = archive({marker: '', 'plugin.py': 'content'})
            self.assert_rejected(content.replace(b'content', b'damaged'))

            # invalid compressed data
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w', zipfile.ZIP_DEFLATED) as fobj:
                fobj.writestr(marker, '')
                fobj.writestr('plugin.py', bytes(range(256)) * 10)
                offset = fobj.getinfo('plugin.py').header_offset + 30 + len('plugin.py')
            content = data.getvalue()
            self.assert_rejected(content[:offset] + b'\xff' * 10 + content[offset + 10:])

    def test_size_limits(self):
        content = archive({'a.py': 'x' * 100, 'b.py': 'x' * 100})
        self.downloads[URL] = content
        for limit, value in (
            ('max_download_size', len(content)),
            ('max_extracted_size', 200),
            ('max_file_count', 2),
        ):
            manager = self.manager([package('a', release('2.0.0', OLD))])
            setattr(manager, limit, value - 1)
            self.assertIs(False, manager.install_package('a'), limit)
            self.assertEqual([], os.listdir(self.installed_packages_dir))
            setattr(manager, limit, value)
            self.assertIs(True, manager.install_package('a'), limit)
            manager.delete_package('a')

    def test_understated_size_within_archive(self):
        # size limits rely on declared sizes
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w', zipfile.ZIP_DEFLATED) as fobj:
            fobj.writestr('plugin.py', 'x' * 100000)
        content = data.getvalue()
        self.assertEqual(2, content.count(struct.pack('<L', 100000)))
        self.assert_rejected(content.replace(struct.pack('<L', 100000), struct.pack('<L', 10)))

    def test_failed_download(self):
        self.assert_rejected({}, url='https://example.com/missing.zip')

    def test_files_outside_of_package_directory(self):
        for name in ('../evil.py', 'sub/../../evil.py', '/evil.py', 'C:/evil.py', '..\\evil.py', 'C:\\evil.py'):
            for marker in ('plugin.py', '.no-sublime-package'):
                self.assert_rejected({marker: '', name: ''})

    def test_reserved_names(self):
        self.add_unpacked('User', {'Preferences.sublime-settings': '{}'})
        self.add_packed('Package Control', {}, version='1.0.0')
        for name in (
            '', '.', '..', 'a.', 'a ', 'User', 'user', 'USER', 'User.', 'package control', 'PACKAGE CONTROL',
            'CON', 'con', 'Aux.py', 'nul .txt', 'COM1', 'lpt9',
            # refers to "User" on case insensitive filesystems
            'U\u017fer',
        ):
            self.assert_rejected({'.no-sublime-package': '', 'Preferences.sublime-settings': ''}, name=name)
        self.assertEqual([], self.requests)

    def test_public_methods_refuse_names_referring_to_other_folders(self):
        manager = self.manager()
        files = read_files(self.data_dir)
        for name in ('', '.', '..', '../a'):
            for method in (manager.install_package, manager.remove_package, manager.delete_package):
                self.assertIs(False, method(name), name)
        self.assertEqual(files, read_files(self.data_dir))

    def test_similar_names_are_not_reserved(self):
        for name in ('Package Control', 'Default', 'Users', 'Console', 'com.example', 'nul-x', '.NET', 'a.b'):
            self.assertIs(True, self.install({'plugin.py': ''}, name=name), name)

    def test_reserved_name_of_renamed_package(self):
        self.add_packed('old', {}, version='1.0.0')
        manager = self.manager([package('User', release('2.0.0', OLD))])
        manager.registry.packages['old'] = manager.registry.packages['User']
        files = read_files(self.data_dir)
        self.assertIs(False, manager.install_package('old'))
        self.assertEqual(files, read_files(self.data_dir))

    def test_unknown_package(self):
        manager = self.manager()
        self.assertIs(False, manager.install_package('a'))
        manager.registry.unavailable_packages.add('a')
        self.assertIs(False, manager.install_package('a'))
        self.assertEqual([], self.requests)
        self.assertEqual({}, self.pc_settings)


class PythonVersionTests(InstallTestCase):
    def installed_python_version(self, files):
        version = files.get('.python-version')
        return version and version.decode('utf-8')

    def test_version_of_release(self):
        self.install({'plugin.py': ''}, python_versions=[PYTHON])
        files = self.read_packed('a')
        self.assertEqual(PYTHON, self.metadata(files)['python_version'])
        # python 3.3 is the default of ST and therefore not specified explicitly
        self.assertEqual(None if PYTHON == '3.3' else PYTHON, self.installed_python_version(files))

    def test_version_of_archive_is_preferred(self):
        self.install({'plugin.py': '', '.python-version': '3.3\n'}, python_versions=[PYTHON])
        files = self.read_packed('a')
        self.assertEqual('3.3', self.metadata(files)['python_version'])
        self.assertEqual('3.3\n', self.installed_python_version(files))

    @unittest.skipIf(PYTHON == '3.3', 'Requires a newer python version')
    def test_local_version_is_kept(self):
        self.add_packed('a', {'plugin.py': ''}, version='1.0.0')
        self.add_unpacked('a', {'.python-version': PYTHON})
        self.install({'plugin.py': ''}, python_versions=['3.3'])
        self.assertEqual(PYTHON, self.installed_python_version(self.read_packed('a')))
        # upstream information must not be changed by local settings
        self.assertEqual('3.3', self.metadata(self.read_packed('a'))['python_version'])

        self.add_unpacked('b', {'.no-sublime-package': '', '.python-version': PYTHON}, version='1.0.0')
        self.install({'.no-sublime-package': ''}, name='b', python_versions=['3.3'])
        self.assertEqual(PYTHON, self.installed_python_version(self.read_unpacked('b')))

    def test_invalid_version_of_archive(self):
        for number, content in enumerate(('3.8.x', 'latest', b'\xff\xfe3')):
            name = 'p{}'.format(number)
            self.add_unpacked(name, {'.python-version': PYTHON}, version='1.0.0')
            self.install({'plugin.py': '', '.python-version': content}, name=name)
            expected = content if isinstance(content, bytes) else content.encode('utf-8')
            self.assertEqual(expected, self.read_packed(name)['.python-version'])

    def test_invalid_version_of_installed_package(self):
        self.add_unpacked('a', {'.no-sublime-package': '', '.python-version': b'\xff'}, version='1.0.0')
        self.install({'.no-sublime-package': ''})
        self.add_packed('b', {}, version='not a version')
        self.install({'messages.json': '{"2.0.0": "msg.txt"}', 'msg.txt': 'hi'}, name='b')
        self.assertEqual('2.0.0', self.metadata(self.read_packed('b'))['version'])

    def test_get_python_version(self):
        manager = self.manager()
        self.add_packed('unspecified', {'plugin.py': ''})
        self.add_packed('supported', {'.python-version': PYTHON + '\n'})
        self.add_packed('unsupported', {'.python-version': '2.7'})
        self.assertEqual(python_versions()[0], manager.get_python_version('unspecified'))
        self.assertEqual(PYTHON, manager.get_python_version('supported'))
        self.assertEqual(PYTHON, manager.get_python_version('unsupported'))
        self.assertEqual(PYTHON, manager.get_python_version('User'))


class RenamePackageTests(InstallTestCase):
    def test_upgrade_of_renamed_package(self):
        self.pc_settings['installed_packages'] = ['b', 'old']
        self.add_packed('old', {'plugin.py': ''}, version='1.0.0')
        self.add_unpacked('old', {'override.txt': 'text'})
        self.downloads[URL] = archive({'plugin.py': ''})
        manager = self.manager([package('new', release('2.0.0', OLD))])
        manager.registry.packages['old'] = manager.registry.packages['new']

        self.assertIs(True, manager.install_package('old'))
        self.assertEqual(['new.sublime-package'], os.listdir(self.installed_packages_dir))
        self.assertEqual('new', self.metadata(self.read_packed('new'))['name'])
        self.assertEqual({'override.txt': b'text'}, self.read_unpacked('new'))
        self.assertFalse(os.path.exists(self.package_path('old')))
        self.assertEqual(['b', 'new'], self.pc_settings['installed_packages'])

    def test_upgrade_is_aborted_if_package_can_not_be_renamed(self):
        self.pc_settings['installed_packages'] = ['old']
        self.add_packed('old', {}, version='1.0.0')
        self.add_unpacked('User', {'a.txt': ''})
        self.downloads[URL] = archive({'plugin.py': ''})
        manager = self.manager([package('new', release('2.0.0', OLD))])
        manager.registry.packages['old'] = manager.registry.packages['User'] = manager.registry.packages['new']
        files = read_files(self.data_dir)

        # the user package is protected
        self.assertIs(False, manager.install_package('User'))
        # e.g. a locked file
        self.patch(os, 'rename', fail)
        self.assertIs(False, manager.install_package('old'))

        self.assertEqual(files, read_files(self.data_dir))
        self.assertEqual(['old'], self.pc_settings['installed_packages'])

    def test_change_case(self):
        self.add_packed('name', {})
        self.add_unpacked('name', {})
        self.assertTrue(self.manager().rename_package('name', 'Name'))
        self.assertEqual(['Name.sublime-package'], os.listdir(self.installed_packages_dir))
        self.assertEqual(['Name'], os.listdir(self.packages_dir))

    def test_existing_archive_is_replaced(self):
        self.add_packed('old', {})
        self.add_packed('new', {})
        self.assertTrue(self.manager().rename_package('old', 'new'))
        self.assertEqual(['new.sublime-package'], os.listdir(self.installed_packages_dir))

    def test_existing_directory_is_kept(self):
        self.add_unpacked('old', {'a.txt': 'old', 'old.txt': ''})
        self.add_unpacked('new', {'a.txt': 'new'})
        self.assertTrue(self.manager().rename_package('old', 'new'))
        self.assertEqual(['new'], os.listdir(self.packages_dir))
        self.assertEqual({'a.txt': b'new'}, self.read_unpacked('new'))
        self.assertEqual({'old/a.txt': b'old', 'old/old.txt': b''}, self.backups())

    @unittest.skipIf(os.name == 'nt', 'Creating symlinks requires privileges on Windows')
    def test_existing_directory_is_kept_if_one_is_a_symlink(self):
        target = self.make_dir('working copy')
        add_files(target, {'a.txt': 'linked'})
        for link, directory in (('old', 'new'), ('new', 'old')):
            os.symlink(target, self.package_path(link))
            self.add_unpacked(directory, {'a.txt': 'regular'})
            self.assertTrue(self.manager().rename_package('old', 'new'))
            self.assertEqual(['new'], os.listdir(self.packages_dir))
            self.assertEqual(b'regular' if directory == 'new' else b'linked', self.read_unpacked('new')['a.txt'])
            self.assertEqual({'a.txt': b'linked'}, read_files(target))
            package_manager.delete_directory(self.package_path('new'))

    def test_directory_is_kept_if_backup_fails(self):
        self.add_unpacked('old', {'a.txt': 'old'})
        self.add_unpacked('new', {'a.txt': 'new'})
        rename = os.rename
        backup_root = os.path.join(self.data_dir, 'Backup')
        self.patch(os, 'rename', lambda src, dst: fail() if dst.startswith(backup_root) else rename(src, dst))
        self.patch(shutil, 'copytree', fail)
        self.assertTrue(self.manager().rename_package('old', 'new'))
        self.assertEqual({'a.txt': b'old'}, self.read_unpacked('old'))
        self.assertEqual({'a.txt': b'new'}, self.read_unpacked('new'))

    def test_failure_is_not_ignored(self):
        self.add_unpacked('old', {'a.txt': ''})
        self.patch(os, 'rename', fail)
        with self.assertRaises(PermissionError):
            self.manager().rename_package('old', 'new')
        self.assertEqual({'a.txt': b''}, self.read_unpacked('old'))

    def test_user_package_is_protected(self):
        self.add_unpacked('User', {'a.txt': ''})
        self.assertFalse(self.manager().rename_package('User', 'new'))
        self.assertFalse(self.manager().rename_package('old', 'user'))
        self.assertEqual(['User'], os.listdir(self.packages_dir))


class RemovePackageTests(InstallTestCase):
    def test_packed_package(self):
        self.pc_settings['installed_packages'] = ['a', 'b']
        self.add_packed('a', {}, version='1.0.0')
        for path in (get_package_cache_dir('a'), get_package_module_cache_dir('a')):
            add_files(path, {'cache': ''})
        self.assertIs(True, self.manager().remove_package('a'))
        self.assertEqual({}, read_files(self.data_dir))
        self.assertEqual(['b'], self.pc_settings['installed_packages'])

    def test_deferred_upgrade_is_dropped(self):
        self.add_packed('a', {})
        shutil.copy(self.archive_path('a'), self.archive_path('a') + '-new')
        self.assertIs(True, self.manager().delete_package('a'))
        self.assertEqual([], os.listdir(self.installed_packages_dir))

    def test_unpacked_package_is_backed_up(self):
        self.add_packed('a', {}, version='1.0.0')
        self.add_unpacked('a', {'sub/a.txt': 'text'})
        self.assertIs(True, self.manager().remove_package('a'))
        self.assertEqual([], os.listdir(self.installed_packages_dir))
        self.assertEqual([], os.listdir(self.packages_dir))
        self.assertEqual({'a/sub/a.txt': b'text'}, self.backups())

    def test_directory_is_copied_if_it_can_not_be_moved(self):
        # e.g. working copies on Windows
        self.add_unpacked('a', {'.git/config': 'text', 'a.txt': 'text'})
        self.patch(os, 'rename', fail)
        self.assertIs(True, self.manager().remove_package('a'))
        self.assertEqual([], os.listdir(self.packages_dir))
        self.assertEqual({'a/.git/config': b'text', 'a/a.txt': b'text'}, self.backups())

    def test_nothing_is_removed_if_backup_fails(self):
        self.pc_settings['installed_packages'] = ['a', 'b']
        self.add_packed('a', {}, version='1.0.0')
        shutil.copy(self.archive_path('a'), self.archive_path('a') + '-new')
        self.add_unpacked('a', {'a.txt': 'text'})
        files = read_files(self.data_dir)
        self.patch(os, 'rename', fail)
        self.patch(shutil, 'copytree', fail)
        self.assertIs(False, self.manager().remove_package('a'))
        # no cleanup marker, which would delete the directory at next start
        self.assertEqual(files, read_files(self.data_dir))
        self.assertEqual(['a', 'b'], self.pc_settings['installed_packages'])

    def test_missing_package(self):
        self.assertIs(False, self.manager().remove_package('a'))

    def test_user_package_is_protected(self):
        for name in ('User', 'user'):
            self.add_unpacked(name, {'a.txt': ''})
            self.assertIs(False, self.manager().remove_package(name))
            self.assertEqual({'a.txt': b''}, self.read_unpacked(name))

    def test_locked_directory_is_removed_at_next_start(self):
        self.add_unpacked('a', {'a.txt': 'text'})
        manager = self.manager()
        self.patch(os, 'rename', fail)
        self.patch(os, 'remove', fail)
        self.assertIsNone(manager.remove_package('a'))
        self.assertIn('package-control.cleanup', self.read_unpacked('a'))
        self.assertEqual({'a/a.txt': b'text'}, self.backups())
        self.assertEqual(set(), manager.list_packages())

    def test_locked_archive_is_moved_to_trash(self):
        self.add_packed('a', {'a.txt': ''})
        self.patch(os, 'remove', fail)
        self.assertIs(True, self.manager().remove_package('a'))
        self.assertEqual([], os.listdir(self.installed_packages_dir))
        self.assertEqual(1, len(os.listdir(self.trash_dir)))

    def test_archive_which_can_not_be_removed(self):
        self.add_packed('a', {'a.txt': ''})
        self.patch(os, 'remove', fail)
        self.patch(os, 'rename', fail)
        self.assertIsNone(self.manager().remove_package('a'))
        self.assertIn('a.txt', self.read_packed('a'))

    @unittest.skipIf(os.name == 'nt', 'Creating symlinks requires privileges on Windows')
    def test_symlinked_package_is_unlinked(self):
        target = self.make_dir('working copy')
        add_files(target, {'a.txt': 'text'})
        os.symlink(target, self.package_path('a'))
        self.assertIs(True, self.manager().remove_package('a'))
        self.assertEqual([], os.listdir(self.packages_dir))
        self.assertEqual({'a.txt': b'text'}, read_files(target))
        self.assertEqual({}, self.backups())

    def test_prune_backups(self):
        yesterday = datetime.datetime.now() - datetime.timedelta(days=1)
        recent = yesterday.strftime('%Y%m%d%H%M%S')
        for name in ('20000101000000', recent, 'custom'):
            self.make_dir('Backup', name)
        self.manager(max_backup_age=2).prune_backup_dir()
        self.assertEqual({recent, 'custom'}, set(os.listdir(os.path.join(self.data_dir, 'Backup'))))
        self.manager(max_backup_age=0).prune_backup_dir()
        self.assertEqual(['custom'], os.listdir(os.path.join(self.data_dir, 'Backup')))


class PackageInformationTests(SandboxTestCase):
    def test_list_packages(self):
        self.add_packed('packed', {})
        self.add_unpacked('unpacked', {})
        self.add_unpacked('hidden', {'.hidden-sublime-package': ''})
        self.add_unpacked('User', {})
        add_files(self.default_packages_dir, {'Default.sublime-package': ''})
        manager = self.manager()
        self.assertEqual({'packed', 'unpacked'}, manager.list_packages())
        self.assertEqual({'packed'}, manager.list_packages(ignored_packages={'unpacked'}))
        self.assertEqual({'unpacked'}, manager.list_packages(unpacked_only=True))
        self.assertEqual({'packed', 'unpacked', 'hidden'}, manager.list_packages(include_hidden=True))
        self.assertEqual({'Default'}, manager.list_default_packages())
        self.assertEqual({'Default', 'packed', 'unpacked'}, manager.list_all_packages())

    def test_metadata(self):
        self.add_packed('managed', {}, version='1.0.0')
        self.add_packed('unmanaged', {})
        self.add_packed('malformed', {'package-metadata.json': '{'})
        manager = self.manager()
        self.assertEqual('1.0.0', manager.get_metadata('managed')['version'])
        self.assertEqual('1.0.0', manager.get_version('managed'))
        self.assertTrue(manager.is_managed('managed'))
        self.assertEqual({}, manager.get_metadata('unmanaged'))
        self.assertEqual('unknown version', manager.get_version('unmanaged'))
        self.assertFalse(manager.is_managed('unmanaged'))
        self.assertEqual({}, manager.get_metadata('malformed'))

    def test_malformed_metadata(self):
        manager = self.manager()
        for add_package in (self.add_packed, self.add_unpacked):
            for content in (b'', b'{', b'\xff', b'[]', b'null', b'"text"', b'1'):
                add_package('a', {'package-metadata.json': content})
                self.assertEqual({}, manager.get_metadata('a'), content)
                self.assertEqual('unknown version', manager.get_version('a'))
                self.assertEqual(set(), manager.get_libraries('a'))
                self.assertTrue(manager.is_compatible('a'))

    def test_is_compatible(self):
        manager = self.manager()
        for compatible, metadata in (
            (True, {}),
            (True, {'version': '1.0.0'}),
            (True, {'sublime_text': '*', 'platforms': ['*']}),
            (True, {'sublime_text': '>=3000', 'platforms': ['*']}),
            (False, {'sublime_text': '<3000', 'platforms': ['*']}),
            (False, {'sublime_text': '*', 'platforms': ['amiga']}),
        ):
            self.add_packed('a', {'package-metadata.json': json.dumps(metadata)})
            self.assertIs(compatible, manager.is_compatible('a'), metadata)
        self.add_packed('a', {})
        self.assertTrue(manager.is_compatible('a'))

    def test_badly_typed_metadata(self):
        manager = self.manager()
        for key in (
            'dependencies', 'description', 'install_time', 'libraries', 'platforms',
            'sublime_text', 'upgrade_time', 'url', 'version',
        ):
            self.add_packed('a', {'package-metadata.json': json.dumps({
                'sublime_text': '*', 'platforms': ['*'], key: {'a': 1},
            })})
            metadata = manager.get_metadata('a')
            self.assertNotIsInstance(metadata.get(key), dict, key)
            self.assertEqual(set(), manager.get_libraries('a'))
            # it must not be removed as incompatible package
            self.assertTrue(manager.is_compatible('a'), key)

    def test_is_vcs_package(self):
        self.add_unpacked('git', {'.git/config': ''})
        # worktrees and sub-modules
        self.add_unpacked('worktree', {'.git': 'gitdir: /path'})
        self.add_unpacked('hg', {'.hg/hgrc': ''})
        self.add_unpacked('other', {'.gitignore': ''})
        manager = self.manager()
        self.assertEqual(
            {'git', 'worktree', 'hg'},
            set(filter(manager.is_vcs_package, manager.list_packages()))
        )


class RequiredLibrariesTests(SandboxTestCase):
    def libraries(self, *names):
        return {Library(name, python_versions()[0]) for name in names}

    def test_dependencies_of_package(self):
        self.add_packed('a', {
            'dependencies.json': json.dumps({
                '*': {'<3000': ['wrong-version'], '>=3000': ['bs4', 'foo'], '*': ['fallback']},
                'amiga': {'*': ['wrong-platform']},
            }),
            'package-metadata.json': '{"libraries": ["upstream"]}',
        })
        self.assertEqual(self.libraries('beautifulsoup4', 'foo'), self.manager().get_libraries('a'))

    def test_fallback_to_metadata(self):
        manager = self.manager()
        for key in ('libraries', 'dependencies'):
            metadata = json.dumps({key: ['foo']})
            self.add_packed('a', {'package-metadata.json': metadata})
            self.assertEqual(self.libraries('foo'), manager.get_libraries('a'))
            self.add_packed('a', {'package-metadata.json': metadata, 'dependencies.json': '{'})
            self.assertEqual(self.libraries('foo'), manager.get_libraries('a'))
        self.assertEqual(set(), manager.get_libraries('unknown'))

    def test_badly_typed_dependencies(self):
        manager = self.manager()
        for dependencies in ([], 'foo', {'*': []}, {'*': {'*': 'foo'}}, {'*': {'*': 5}}):
            self.add_packed('a', {'dependencies.json': json.dumps(dependencies)})
            self.assertEqual(set(), manager.get_libraries('a'), dependencies)

        self.add_packed('a', {'dependencies.json': '{"*": {"*": [1, "foo", ["bar"], null]}}'})
        self.assertEqual(self.libraries('foo'), manager.get_libraries('a'))
        for libraries in ([1, 'foo', {}], ['foo']):
            self.add_packed('a', {'package-metadata.json': json.dumps({'libraries': libraries})})
            self.assertEqual(self.libraries('foo'), manager.find_required_libraries())

    def test_all_packages_are_considered(self):
        self.add_packed('packed', {'dependencies.json': '{"*": {"*": ["foo"]}}'})
        self.add_unpacked('hidden', {
            '.hidden-sublime-package': '', 'dependencies.json': '{"*": {"*": ["bar"]}}'
        })
        self.add_unpacked('User', {
            '.python-version': python_versions()[0], 'dependencies.json': '{"*": {"*": ["baz"]}}'
        })
        self.assertEqual(
            self.libraries('foo', 'bar') | {Library('baz', PYTHON)},
            self.manager().find_required_libraries()
        )


class InstalledPackagesSettingTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.resources.update({
            'Packages/Distribution/Package Control.sublime-settings': '{"installed_packages": ["predefined"]}',
            'Packages/Malformed/Package Control.sublime-settings': '{',
            'Packages/Wrong Type/Package Control.sublime-settings': '{"installed_packages": "abc"}',
            'Packages/User/Package Control.sublime-settings': '{"installed_packages": ["user"]}',
        })
        self.pc_settings['installed_packages'] = ['b']

    def test_predefined_packages(self):
        manager = self.manager()
        self.assertEqual({'predefined'}, manager.predefined_packages())
        self.assertEqual({'predefined', 'b'}, manager.installed_packages())

    def test_update(self):
        manager = self.manager()
        for expected, kwargs in (
            (['a', 'b'], {'add': 'a'}),
            (['a', 'b', 'C', 'd'], {'add': ['d', 'C']}),
            (['b', 'd'], {'remove': {'a', 'C'}}),
            (['e'], {'add': ('e',), 'remove': ('b', 'd')}),
        ):
            self.assertTrue(manager.update_installed_packages(**kwargs))
            self.assertEqual(expected, self.pc_settings['installed_packages'])

    def test_settings_are_saved_only_if_changed(self):
        manager = self.manager()
        self.assertFalse(manager.update_installed_packages(add='b'))
        # predefined ones don't need to be stored in user's settings
        self.assertFalse(manager.update_installed_packages(add='predefined'))
        self.assertTrue(manager.update_installed_packages(add='a', persist=False))
        self.assertEqual([], self.saved_settings)
        self.assertTrue(manager.update_installed_packages(remove='a'))
        self.assertEqual(['Package Control.sublime-settings'], self.saved_settings)


class MessagesTests(InstallTestCase):
    unpack = True

    def messages(self, old_version=None, **files):
        """
        :return:
            The messages displayed by installing or upgrading to version 2.0.0
        """

        self.manager().delete_package('a')
        self.timeouts.clear()
        if old_version:
            (self.add_unpacked if self.unpack else self.add_packed)('a', {}, version=old_version)
        contents = {
            'messages.json': json.dumps({
                'install': 'install.txt',
                '1.0.0': '1.0.0.txt',
                '1.5.0': '1.5.0.txt',
                '2.0.0': '2.0.0.txt',
                '3.0.0': '3.0.0.txt',
            })
        }
        for name in ('install', '1.0.0', '1.5.0', '2.0.0', '3.0.0'):
            contents[name + '.txt'] = 'message of ' + name
        if self.unpack:
            contents['.no-sublime-package'] = ''
        contents.update(files)
        self.assertIs(True, self.install(contents))
        self.assertEqual(self.unpack, os.path.exists(self.package_path('a')))
        # arguments of `print_message(package_name, output, unattended)`
        return [function.args[1].split('\n') for function in self.timeouts]

    def test_install(self):
        self.assertEqual([['', '  message of install', '']], self.messages())

    def test_upgrade_displays_skipped_versions_beginning_with_newest(self):
        self.assertEqual(
            [['', '  message of 2.0.0', '', '  message of 1.5.0', '']],
            self.messages(old_version='1.0.0')
        )

    def test_nothing_to_display(self):
        self.assertEqual([], self.messages(old_version='2.0.0'))
        self.assertEqual([], self.messages(**{'messages.json': '{'}))
        self.assertEqual([], self.messages(**{'messages.json': '{"install": "missing.txt"}'}))

    def test_malformed_messages_do_not_cause_install_to_fail(self):
        for content in (b'\xff', '[]', '{"install": 1}', '{"install": null}'):
            self.assertEqual([], self.messages(**{'messages.json': content}))
        self.assertEqual([], self.messages(old_version='1.0.0', **{'messages.json': '{"2.0.0": null}'}))

    def test_files_outside_of_package_are_not_displayed(self):
        add_files(self.data_dir, {'secret.txt': 'secret'})
        for path in (
            os.path.join(self.data_dir, 'secret.txt'),
            '../../secret.txt',
            '..\\..\\secret.txt',
            './messages/../../../secret.txt',
        ):
            content = json.dumps({'install': path, '2.0.0': path})
            for old_version in (None, '1.0.0'):
                messages = self.messages(old_version=old_version, **{
                    'messages.json': content, 'messages/a.txt': '',
                })
                self.assertEqual([], messages, path)

    def test_format(self):
        for path in ('messages/a.txt', './messages/a.txt', 'messages\\\\a.txt'):
            self.assertEqual([['', '  a', '  ', '  b\ufffd', '']], self.messages(**{
                'messages.json': '{"install": "' + path + '"}',
                'messages/a.txt': b'a\r\n\r\nb\xff\r\n',
            }))


class PackedPackageMessagesTests(MessagesTests):
    unpack = False


class UsageTests(InstallTestCase):
    SETTINGS = {'submit_url': 'https://old.example.com', 'submit_usage_url': 'https://new.example.com'}

    def usage_manager(self, **settings):
        manager = self.manager(**dict(self.SETTINGS, **settings))
        manager.registry.public_names.add('a')
        return manager

    def test_unknown_packages_are_not_submitted(self):
        # e.g. private or locally developed ones
        for operation in ('install', 'upgrade', 'remove'):
            self.usage_manager(submit_usage=True).record_usage({'package': 'secret', 'operation': operation})
        self.assertEqual([], self.requests)

        self.add_packed('secret', {}, version='1.0.0')
        self.assertIs(True, self.usage_manager(submit_usage=True).remove_package('secret'))
        self.assertEqual([], self.requests)

        # must be recorded, before it is listed in the default channel
        self.usage_manager(submit_usage=True).record_usage({'package': 'Package Control', 'operation': 'install'})
        self.assertEqual(2, len(self.requests))

    def test_registry_errors_do_not_cause_failures(self):
        manager = self.usage_manager(submit_usage=True)
        manager.registry.is_public_package = fail
        manager.record_usage({'package': 'a', 'operation': 'remove'})
        self.assertEqual([], self.requests)

    def test_nothing_is_submitted_if_disabled(self):
        self.manager(submit_usage=False, **self.SETTINGS).record_usage({'package': 'a', 'operation': 'install'})
        self.assertEqual([], self.requests)

    def test_submit(self):
        class Downloads(dict):
            def __missing__(self, url):
                return b'{"result": "success"}' if 'old.' in url else b'OK'

        self.downloads = Downloads()
        self.usage_manager(submit_usage=True).record_usage({'package': 'a', 'operation': 'install'})
        old, new = self.requests
        self.assertTrue(old.startswith('https://old.example.com?'))
        self.assertIn('package=a', old)
        self.assertIn('operation=install', old)
        self.assertTrue(new.startswith('https://new.example.com?'))
        self.assertIn('pkg=a', new)
        self.assertIn('type=install', new)

    def test_servers_are_independent(self):
        class Downloads(dict):
            def __missing__(self, url):
                if 'new.' in url:
                    return b'OK'
                if response is None:
                    raise KeyError(url)
                return response

        self.downloads = Downloads()
        for response in (None, b'', b'\xff', b'[]', b'{}', b'{"result": "error"}'):
            self.requests.clear()
            self.usage_manager(submit_usage=True).record_usage({'package': 'a', 'operation': 'install'})
            self.assertEqual(['https://old.example.com', 'https://new.example.com'],
                             [url.split('?')[0] for url in self.requests], response)

    def test_unreachable_server_does_not_cause_install_to_fail(self):
        self.downloads[URL] = archive({'plugin.py': ''})
        manager = self.manager([package('a', release('2.0.0', OLD))], submit_usage=True, **self.SETTINGS)
        self.assertIs(True, manager.install_package('a'))
        self.assertIn('https://old.example.com', self.requests[1])

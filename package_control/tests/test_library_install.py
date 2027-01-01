import base64
import hashlib
import os
import shutil
import unittest
from unittest import mock

import sublime

from .. import library
from ..library import Library
from ..release_age import ReleaseAgePolicy
from ._fakes import (
    FRESH,
    OLD,
    PYTHON,
    SandboxTestCase,
    add_files,
    archive,
    fake_runner,
    package,
    read_files,
    release,
)

URL = 'https://example.com/{}.zip'


def dist_info(name, version, files, metadata='', installer='Package Control\n'):
    """
    Add a valid .dist-info directory to the files of a library

    :return:
        A dict of file names and contents
    """

    root = '{}-{}.dist-info/'.format(name, version)
    files = dict(files)
    files[root + 'METADATA'] = 'Metadata-Version: 2.1\nName: {}\nVersion: {}\n{}'.format(name, version, metadata)
    if installer:
        files[root + 'INSTALLER'] = installer
    record = ''
    for path in sorted(files):
        content = files[path].encode('utf-8')
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b'=').decode('utf-8')
        record += '{},sha256={},{}\n'.format(path, digest, len(content))
    files[root + 'RECORD'] = record + root + 'RECORD,,\n'
    return files


def wheel(name, version, files, metadata=''):
    return dist_info(name, version, files, metadata, installer=None)


class LibraryTestCase(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.lib_dir = self.lib_dirs[PYTHON]
        self.foo = Library('foo', PYTHON)

    def add_library(self, *args, **kwargs):
        add_files(self.lib_dir, dist_info(*args, **kwargs))

    def names(self, libraries):
        return {lib.name for lib in libraries}


class InstalledLibraryTests(LibraryTestCase):
    def test_list(self):
        self.add_library('managed', '1.0.0', {'managed.py': ''})
        self.add_library('unmanaged', '1.0.0', {'unmanaged.py': ''}, installer='pip\n')
        add_files(self.lib_dir, {'incomplete-1.0.0.dist-info/METADATA': 'Name: incomplete', 'module.py': ''})
        self.assertEqual({'managed', 'unmanaged'}, self.names(library.list_all()))
        self.assertEqual({'unmanaged'}, self.names(library.list_unmanaged()))
        self.assertEqual({'managed'}, {lib.name for lib in library.list_all() if lib.is_managed()})

    def test_find_installed(self):
        self.add_library('Foo', '1.0.0', {'foo.py': ''})
        self.add_library('foo_bar', '2.0.0', {'foo_bar.py': ''})
        self.assertEqual('Foo', library.find_installed(self.foo).name)
        self.assertEqual('foo_bar', library.find_installed(Library('foo-bar', PYTHON)).name)
        self.assertIsNone(library.find_installed(Library('bar', PYTHON)))

    def test_malformed_library_is_removed_to_enforce_reinstallation(self):
        for metadata in ({}, {'foo-1.0.0.dist-info/METADATA': 'Version: 1.0.0\n'}):
            add_files(self.lib_dir, {'foo-1.0.0.dist-info/RECORD': ''})
            add_files(self.lib_dir, metadata)
            self.assertIsNone(library.find_installed(self.foo))
            self.assertEqual([], os.listdir(self.lib_dir))

    def test_remove(self):
        self.add_library('foo', '1.0.0', {'foo/__init__.py': '', 'foo/sub/a.py': '', 'foo_module.py': ''})
        self.add_library('bar', '1.0.0', {'bar/__init__.py': ''})
        # bytecode cache
        cache_dir = library.sys_path.python_libs_cache_path(PYTHON)
        add_files(cache_dir, {'foo/a.pyc': '', 'bar/a.pyc': ''})
        library.remove(library.find_installed(self.foo))
        self.assertEqual({'bar', 'bar-1.0.0.dist-info'}, set(os.listdir(self.lib_dir)))
        self.assertEqual({'bar/a.pyc'}, set(read_files(cache_dir)))

    @unittest.skipIf(os.name == 'nt', 'Creating symlinks requires privileges on Windows')
    def test_remove_from_symlinked_directory(self):
        lib_dir = os.path.join(self.data_dir, 'Lib')
        real_lib_dir = os.path.join(self.data_dir, 'Real Lib')
        os.rename(lib_dir, real_lib_dir)
        os.symlink(real_lib_dir, lib_dir)
        self.add_library('foo', '1.0.0', {'foo/__init__.py': '', 'foo/sub/a.py': ''})
        self.assertTrue(self.manager().remove_library(library.find_installed(self.foo)))
        self.assertEqual([], os.listdir(self.lib_dir))

    def test_remove_locked_files(self):
        # native modules can't be deleted on Windows, while being loaded
        self.add_library('foo', '1.0.0', {'foo/native.pyd': 'a', 'foo_native.pyd': 'b'})

        def remove(path):
            raise PermissionError(13, 'Permission denied')

        self.patch(os, 'remove', remove)
        library.remove(library.find_installed(self.foo))
        self.assertEqual([], os.listdir(self.lib_dir))
        self.assertTrue({b'a', b'b'} <= set(read_files(self.trash_dir).values()))

    def test_remove_supports_backslashes_in_record(self):
        self.add_library('foo', '1.0.0', {'foo/sub/a.py': '', 'foo/b.py': ''})
        record = os.path.join(self.lib_dir, 'foo-1.0.0.dist-info', 'RECORD')
        with open(record, 'r', encoding='utf-8') as fobj:
            content = fobj.read()
        with open(record, 'w', encoding='utf-8') as fobj:
            fobj.write(content.replace('/', '\\'))
        library.remove(library.find_installed(self.foo))
        self.assertEqual([], os.listdir(self.lib_dir))

    def test_remove_missing_library(self):
        self.add_library('foo', '1.0.0', {'foo.py': ''})
        lib = library.find_installed(self.foo)
        self.assertTrue(self.manager().remove_library(lib))
        self.assertFalse(self.manager().remove_library(lib))

    def test_remove_never_deletes_files_outside_of_library_directory(self):
        for path in ('../outside.txt', '../../outside.txt', '/outside.txt', 'C:/outside.txt', './outside.txt'):
            add_files(self.data_dir, {'outside.txt': '', 'Lib/outside.txt': '', 'Lib/other/module.py': ''})
            self.add_library('bar', '1.0.0', {'bar.py': ''})
            self.add_library('foo', '1.0.0', {'foo.py': ''})
            record = os.path.join(self.lib_dir, 'foo-1.0.0.dist-info', 'RECORD')
            with open(record, 'a', encoding='utf-8') as fobj:
                fobj.write(path + ',sha256=0,0\n')

            self.assertTrue(self.manager().remove_library(library.find_installed(self.foo)), path)
            self.assertIsNone(library.find_installed(self.foo))
            files = read_files(self.data_dir)
            self.assertNotIn(os.path.basename(self.lib_dir) + '/foo.py', files)
            for name in ('outside.txt', 'Lib/outside.txt', 'Lib/other/module.py'):
                self.assertIn(name, files, path)
            self.assertIsNotNone(library.find_installed(Library('bar', PYTHON)), path)


class BrokenLibraryTests(LibraryTestCase):
    def test_libraries_with_broken_metadata_are_not_listed(self):
        self.add_library('good', '1.0.0', {'good.py': ''})
        for number, metadata in enumerate((None, 'Version: 1.0.0\n', b'Name: \xff\n')):
            for installer in ('Package Control\n', 'pip\n'):
                root = 'bad{}{}-1.0.0.dist-info/'.format(number, installer[0])
                files = {root + 'RECORD': '', root + 'INSTALLER': installer}
                if metadata is not None:
                    files[root + 'METADATA'] = metadata
                add_files(self.lib_dir, files)
        self.assertEqual({'good'}, self.names(library.list_all()))
        self.assertEqual(set(), self.names(library.list_unmanaged()))

    def test_undecodable_installer(self):
        self.add_library('foo', '1.0.0', {'foo.py': ''}, installer=None)
        add_files(self.lib_dir, {'foo-1.0.0.dist-info/INSTALLER': b'\xff'})
        self.assertEqual({'foo'}, self.names(library.list_unmanaged()))
        self.assertFalse(library.find_installed(self.foo).is_managed())


class LibraryNameTests(LibraryTestCase):
    def test_spellings_of_names_are_equal(self):
        required = {Library('zope.interface', PYTHON), Library('Typing-Extensions', PYTHON)}
        self.add_library('zope_interface', '1.0.0', {'zope.py': ''})
        self.add_library('typing.extensions', '1.0.0', {'typing_extensions.py': ''})
        manager = self.manager()
        self.assertEqual(set(), manager.find_missing_libraries(required))
        self.assertEqual(set(), manager.find_orphaned_libraries(required))
        for lib in required:
            self.assertIsNotNone(library.find_installed(lib), lib)

    def test_install_dist_info_of_another_spelling(self):
        self.downloads[URL.format('zope')] = archive(wheel('zope_interface', '1.0.0', {'zope.py': ''}))
        info = dict(release('1.0.0', OLD), url=URL.format('zope'))
        manager = self.manager(libraries=[{'name': 'zope.interface', 'releases': [info]}])
        lib = Library('zope.interface', PYTHON)
        self.assertTrue(manager.install_library(lib))
        self.assertTrue(library.find_installed(lib).is_managed())


class InstallLibraryTests(LibraryTestCase):
    def install(self, files, version='1.0.0', **release_info):
        self.downloads[URL.format(version)] = files if isinstance(files, bytes) else archive(files)
        info = dict(release(version, OLD), **release_info)
        manager = self.manager(libraries=[{'name': 'foo', 'releases': [info]}], debug=True)
        return manager.install_library(self.foo)

    def installed_version(self):
        lib = library.find_installed(self.foo)
        return lib and lib.dist_info.read_metadata()['version']

    def test_wheel(self):
        self.assertTrue(self.install(wheel('foo', '1.0.0', {'foo/__init__.py': 'code', 'foo_module.py': ''})))
        files = read_files(self.lib_dir)
        self.assertEqual(b'code', files['foo/__init__.py'])
        self.assertIn('foo_module.py', files)
        lib = library.find_installed(self.foo)
        self.assertTrue(lib.is_managed())
        self.assertEqual(set(), lib.dist_info.verify_files()[1])
        self.assertIn('foo-1.0.0.dist-info/INSTALLER', [i.relative_path for i in lib.dist_info.read_record()])

    def test_broken_metadata_of_installed_library(self):
        for metadata in (
            b'Name: \xff\n',
            'Name: foo\n',
            'Name: foo\nVersion: unknown\n',
        ):
            self.install(wheel('foo', '1.0.0', {'foo.py': 'old'}))
            add_files(self.lib_dir, {'foo-1.0.0.dist-info/METADATA': metadata})
            self.assertTrue(self.install(wheel('foo', '2.0.0', {'foo.py': 'new'}), version='2.0.0'), metadata)
            self.assertEqual('2.0.0', self.installed_version(), metadata)
            self.assertEqual(b'new', read_files(self.lib_dir)['foo.py'], metadata)
            library.remove(library.find_installed(self.foo))

    def test_unexpected_error_does_not_abort_other_libraries(self):
        libraries = []
        for name in ('bar', 'foo'):
            self.downloads[URL.format(name)] = archive(wheel(name, '1.0.0', {name + '.py': ''}))
            info = dict(release('1.0.0', OLD), url=URL.format(name))
            libraries.append({'name': name, 'releases': [info]})
        manager = self.manager(libraries=libraries)
        extract = manager._extract_zip

        def broken_bar(name, *args):
            if name == 'bar':
                raise RuntimeError('broken')
            return extract(name, *args)

        with mock.patch.object(manager, '_extract_zip', broken_bar):
            required = {Library('bar', PYTHON), self.foo}
            self.assertFalse(manager.install_libraries(required, fail_early=False))
        self.assertEqual({'foo'}, self.names(library.list_all()))

    def test_record_without_final_newline_or_with_blank_lines(self):
        for number, change in enumerate((str.rstrip, lambda record: record + '\n')):
            files = wheel('foo', '1.0.0', {'foo.py': 'old'})
            files['foo-1.0.0.dist-info/RECORD'] = change(files['foo-1.0.0.dist-info/RECORD'])
            self.assertTrue(self.install(files), number)
            self.assertTrue(self.install(wheel('foo', '2.0.0', {'foo.py': 'new'}), version='2.0.0'), number)
            self.assertEqual(b'new', read_files(self.lib_dir)['foo.py'], number)
            library.remove(library.find_installed(self.foo))
            self.assertEqual({}, read_files(self.lib_dir), number)

    def test_broken_record_of_installed_library(self):
        for record in ('', 'foo.py\n'):
            self.install(wheel('foo', '1.0.0', {'foo.py': 'old'}))
            add_files(self.lib_dir, {'foo-1.0.0.dist-info/RECORD': record})
            self.assertTrue(self.install(wheel('foo', '2.0.0', {'foo.py': 'new'}), version='2.0.0'), record)
            files = read_files(self.lib_dir)
            self.assertEqual(b'new', files['foo.py'], record)
            self.assertNotIn('foo-1.0.0.dist-info/METADATA', files, record)
            library.remove(library.find_installed(self.foo))

    def test_failed_extraction_keeps_installed_library(self):
        self.assertTrue(self.install(wheel('foo', '1.0.0', {'foo.py': 'old'})))
        files = read_files(self.lib_dir)
        with mock.patch.object(shutil, 'copyfileobj', side_effect=OSError(28, 'No space left on device')):
            self.assertFalse(self.install(wheel('foo', '2.0.0', {'foo.py': 'new'}), version='2.0.0'))
        self.assertEqual(files, read_files(self.lib_dir))

    def test_interrupted_installation_is_repeated(self):
        move = shutil.move

        def fail_for_module(source, destination):
            if source.endswith('module.py'):
                raise OSError(28, 'No space left on device')
            return move(source, destination)

        files = wheel('foo', '1.0.0', {'module.py': 'code', 'another.py': ''})
        with mock.patch.object(shutil, 'move', fail_for_module):
            self.assertFalse(self.install(files))
        self.assertEqual(set(), library.list_all())
        self.assertTrue(self.install(files))
        self.assertEqual(b'code', read_files(self.lib_dir)['module.py'])

    def test_redundant_path_components_are_dropped(self):
        files = {'./' + name: content for name, content in wheel('foo', '1.0.0', {'foo.py': 'code'}).items()}
        self.assertTrue(self.install(files))
        self.assertEqual({'foo.py', 'foo-1.0.0.dist-info'}, set(os.listdir(self.lib_dir)))
        self.assertTrue(library.find_installed(self.foo).is_managed())

    def test_record_entries_outside_of_library_are_ignored(self):
        add_files(self.lib_dir, {'victim/__init__.py': '', 'victim_mod.py': ''})
        add_files(self.data_dir, {'outside.txt': ''})
        # entries of empty files, which pass verification
        digest = base64.urlsafe_b64encode(hashlib.sha256().digest()).rstrip(b'=').decode('utf-8')
        for version, path in (
            ('1.0.0', os.path.join(self.data_dir, 'outside.txt')),
            ('2.0.0', './foo/__init__.py'),
            ('3.0.0', '../foo/foo/__init__.py'),
        ):
            files = wheel('foo', version, {'foo/__init__.py': ''})
            files['foo-{}.dist-info/RECORD'.format(version)] += (
                path + ',sha256={},0\n'.format(digest)
            )
            self.assertTrue(self.install(files, version=version), path)
            self.assertEqual(version, self.installed_version())
            self.assertEqual(
                {'foo', 'foo-{}.dist-info'.format(version), 'victim', 'victim_mod.py'},
                set(os.listdir(self.lib_dir)),
                path
            )
            self.assertIn('outside.txt', os.listdir(self.data_dir))

    def test_names_leaving_the_temporary_folder_are_rejected(self):
        for name in ('.', '..', '../foo', 'foo/..'):
            lib = Library(name, PYTHON)
            manager = self.manager(libraries=[{'name': lib.dist_name, 'releases': [release('1.0.0', OLD)]}])
            self.assertIs(False, manager.install_library(lib), name)
        self.assertEqual([], self.requests)

    def test_legacy_dependency(self):
        self.assertTrue(self.install({
            'repo/all/foo/__init__.py': 'code',
            'repo/all/foo.sublime-settings': '',
            'repo/LICENSE.txt': 'license',
            'repo/unused.txt': '',
        }))
        files = read_files(self.lib_dir)
        self.assertEqual(b'code', files['foo/__init__.py'])
        self.assertEqual(b'license', files['foo-1.0.0.dist-info/LICENSE.txt'])
        self.assertNotIn('foo.sublime-settings', files)
        self.assertNotIn('unused.txt', files)
        self.assertEqual('1.0.0', self.installed_version())
        self.assertTrue(library.find_installed(self.foo).is_managed())

    def test_legacy_dependency_with_directory_entries(self):
        # e.g. zips of GitHub with a single variant folder
        self.assertTrue(self.install({
            'repo/': '', 'repo/all/': '', 'repo/all/foo/': '', 'repo/all/foo/__init__.py': 'code',
        }))
        self.assertEqual(b'code', read_files(self.lib_dir)['foo/__init__.py'])

    def test_legacy_dependency_prefers_specific_variant(self):
        files = {'all/foo.py': 'all', 'st3/foo.py': 'st3', 'st3_amiga/foo.py': 'amiga'}
        self.assertTrue(self.install(files))
        self.assertEqual(b'st3', read_files(self.lib_dir)['foo.py'])
        if int(sublime.version()) >= 4000:
            files['st4_py{}_{}/foo.py'.format(PYTHON.replace('.', ''), sublime.platform())] = 'st4'
            self.assertTrue(self.install(files, version='2.0.0'))
            self.assertEqual(b'st4', read_files(self.lib_dir)['foo.py'])

    def test_vcs_directories_are_skipped(self):
        files = {'foo/__init__.py': '', '.git/config': '', 'foo/.HG/hgrc': ''}
        self.assertTrue(self.install(wheel('foo', '1.0.0', files)))
        self.assertEqual({'foo', 'foo-1.0.0.dist-info'}, set(os.listdir(self.lib_dir)))
        self.assertEqual(['__init__.py'], os.listdir(os.path.join(self.lib_dir, 'foo')))
        lib = library.find_installed(self.foo)
        self.assertEqual(set(), lib.dist_info.verify_files()[1])

    def test_vcs_directories_of_legacy_dependency_are_skipped(self):
        self.assertTrue(self.install({
            'repo/.git/config': '', 'repo/all/.git/config': '', 'repo/all/foo/__init__.py': '',
            'repo/all/foo/.hg/hgrc': '',
        }))
        self.assertEqual({'foo', 'foo-1.0.0.dist-info'}, set(os.listdir(self.lib_dir)))
        self.assertEqual(['__init__.py'], os.listdir(os.path.join(self.lib_dir, 'foo')))

    def test_upgrade(self):
        self.assertTrue(self.install(wheel('foo', '1.0.0', {'foo/old.py': '', 'foo_old.py': ''})))
        self.assertTrue(self.install(wheel('foo', '2.0.0', {'foo/new.py': ''}), version='2.0.0'))
        self.assertEqual('2.0.0', self.installed_version())
        self.assertEqual({'foo', 'foo-2.0.0.dist-info'}, set(os.listdir(self.lib_dir)))
        self.assertEqual(['new.py'], os.listdir(os.path.join(self.lib_dir, 'foo')))

    def test_semver_prerelease(self):
        self.assertTrue(self.install({'all/foo.py': 'old'}, version='1.0.0-foo'))
        self.assertTrue(self.install({'all/foo.py': 'old'}, version='1.0.0-foo'))
        self.assertEqual([URL.format('1.0.0-foo')], self.requests)
        self.assertTrue(self.install({'all/foo.py': 'new'}, version='1.0.0'))
        self.assertEqual('1.0.0', self.installed_version())
        self.assertEqual(b'new', read_files(self.lib_dir)['foo.py'])

    def test_upgrade_repairs_damaged_library(self):
        self.add_library('foo', '1.0.0', {'foo/modified.py': '', 'foo/missing.py': '', 'foo_missing.py': ''})
        add_files(self.lib_dir, {'foo/modified.py': 'modified', 'foo/unknown.py': ''})
        os.remove(os.path.join(self.lib_dir, 'foo', 'missing.py'))
        os.remove(os.path.join(self.lib_dir, 'foo_missing.py'))
        self.assertTrue(self.install(wheel('foo', '2.0.0', {'foo/new.py': ''}), version='2.0.0'))
        self.assertEqual(['new.py'], os.listdir(os.path.join(self.lib_dir, 'foo')))

    def test_name_and_version_may_be_formatted_differently(self):
        self.assertTrue(self.install(wheel('Foo', '1.0', {'foo.py': ''}), version='1.0.0'))
        self.assertTrue(library.find_installed(self.foo).is_managed())
        self.assertEqual({'Foo-1.0.dist-info', 'foo.py'}, set(os.listdir(self.lib_dir)))

    def test_newest_release_supporting_python_version_is_installed(self):
        self.downloads[URL.format('1.0.0')] = archive(wheel('foo', '1.0.0', {'foo.py': ''}))
        releases = [dict(release('2.0.0', OLD), python_versions=['2.7']), release('1.0.0', OLD)]
        manager = self.manager(libraries=[{'name': 'foo', 'releases': releases}])
        self.assertTrue(manager.install_library(self.foo))
        self.assertEqual('1.0.0', self.installed_version())

    def test_installed_library_is_kept(self):
        for version, installer in (
            # up to date
            ('2.0.0', 'Package Control\n'),
            # newer than available
            ('3.0.0', 'Package Control\n'),
            # installed by someone else
            ('1.0.0', 'pip\n'),
        ):
            self.add_library('foo', version, {'foo.py': ''}, installer=installer)
            files = read_files(self.lib_dir)
            self.assertTrue(self.install({}, version='2.0.0'))
            self.assertEqual([], self.requests)
            self.assertEqual(files, read_files(self.lib_dir))
            library.remove(library.find_installed(self.foo))

    def test_failure_keeps_installed_version(self):
        self.add_library('foo', '1.0.0', {'foo.py': ''})
        files = read_files(self.lib_dir)
        modified = wheel('foo', '2.0.0', {'foo.py': 'original'})
        modified['foo.py'] = 'modified'
        for content, release_info in (
            (modified, {}),
            (wheel('foo', '2.0.0', {'foo.py': ''}), {'sha256': '0' * 64}),
            (wheel('foo', '2.0.0', {'foo.py': ''}), {'url': 'https://example.com/missing.zip'}),
            (wheel('foo', '2.0.0', {'foo.py': ''}, 'Requires-Python: <3.0\n'), {}),
            ({'../foo.py': '', 'all/foo.py': ''}, {}),
            (archive(wheel('foo', '2.0.0', {'foo.py': 'content'})).replace(b'content', b'damaged'), {}),
            ({'amiga/foo.py': '', 'foo.py': ''}, {}),
        ):
            self.assertFalse(self.install(content, version='2.0.0', **release_info))
            self.assertEqual(files, read_files(self.lib_dir))

    def test_unavailable_library(self):
        manager = self.manager()
        self.assertFalse(manager.install_library(self.foo))
        # available for another python version only
        self.assertFalse(self.install({}, python_versions=['2.7']))
        self.assertEqual([], self.requests)

    def test_files_which_are_folders(self):
        self.assertFalse(self.install(wheel('foo', '1.0.0', {'foo': '', 'foo/__init__.py': ''})))
        self.assertEqual([], os.listdir(self.lib_dir))

    def test_install_libraries(self):
        calls = []
        manager = self.manager()
        manager.install_library = lambda lib: calls.append(lib.name) or lib.name != 'a'
        libraries = {Library(name, PYTHON) for name in 'cba'}
        self.assertFalse(manager.install_libraries(libraries))
        self.assertEqual(['a'], calls)
        calls.clear()
        self.assertFalse(manager.install_libraries(libraries, fail_early=False))
        self.assertEqual(['a', 'b', 'c'], calls)
        self.assertTrue(manager.install_libraries({Library('b', PYTHON)}))


class RequiredLibrariesTests(LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.add_library('required', '1.0.0', {'required.py': ''})
        self.add_library('orphaned', '1.0.0', {'orphaned.py': ''})
        self.add_library('unmanaged', '1.0.0', {'unmanaged.py': ''}, installer='pip\n')
        self.add_packed('a', {
            '.python-version': PYTHON,
            'dependencies.json': '{"*": {"*": ["required", "missing"]}}',
        })

    def test_missing_libraries(self):
        self.assertEqual({'missing'}, self.names(self.manager().find_missing_libraries()))

    def test_cleanup_removes_orphaned_libraries(self):
        manager = self.manager()
        self.assertEqual({'orphaned'}, self.names(manager.find_orphaned_libraries()))
        self.assertTrue(manager.cleanup_libraries())
        self.assertEqual({'required', 'unmanaged'}, self.names(library.list_all()))
        self.assertEqual({'unmanaged'}, self.names(library.list_unmanaged()))


class LibraryUpdatesTests(LibraryTestCase):
    def setUp(self):
        super().setUp()
        names = ['current', 'fresh', 'outdated', 'unmanaged', 'unavailable', 'missing']
        for name in names[:-1]:
            installer = 'pip\n' if name == 'unmanaged' else 'Package Control\n'
            self.add_library(name, '1.0.0', {name + '.py': ''}, installer=installer)
        self.add_packed('a', {
            '.python-version': PYTHON,
            'dependencies.json': '{{"*": {{"*": ["{}"]}}}}'.format('", "'.join(names)),
        }, version='1.0.0')

        self.downloads[URL.format('2.0.0')] = archive(wheel('outdated', '2.0.0', {'outdated.py': 'new'}))
        self.libraries = [
            {'name': name, 'releases': [release(version, date)]}
            for name, version, date in (
                ('current', '1.0.0', OLD),
                ('fresh', '2.0.0', FRESH),
                ('outdated', '2.0.0', OLD),
                ('unmanaged', '2.0.0', OLD),
                ('missing', '2.0.0', OLD),
            )
        ]

    def test_find_library_updates(self):
        manager = self.manager(libraries=self.libraries)
        self.assertEqual({'fresh', 'outdated'}, self.names(manager.find_library_updates()))
        with manager.restrict_releases(ReleaseAgePolicy.from_settings({'auto_upgrade_min_age': 24})):
            self.assertEqual({'outdated'}, self.names(manager.find_library_updates()))
        self.assertEqual([], self.requests)

    def test_libraries_are_upgraded_without_package_updates(self):
        del self.libraries[1]
        manager = self.manager(packages=[package('a', release('1.0.0', OLD))], libraries=self.libraries)
        notification = mock.Mock(pending=set())
        self.assertTrue(fake_runner(manager, notification).upgrade_packages(unattended=True))
        self.assertEqual([URL.format('2.0.0')], self.requests)
        self.assertEqual(b'new', read_files(self.lib_dir)['outdated.py'])
        notification.refresh_libraries.assert_called_once_with(manager)

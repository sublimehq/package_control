import os

from .. import package_io
from ._fakes import SandboxTestCase, add_files


class ReadPackageFileTests(SandboxTestCase):
    def test_unpacked_files_override_packed_ones(self):
        self.add_packed('a', {'both.txt': 'packed', 'packed.txt': 'packed'})
        self.add_unpacked('a', {'both.txt': 'unpacked'})
        self.assertEqual('unpacked', package_io.read_package_file('a', 'both.txt'))
        self.assertEqual('packed', package_io.read_package_file('a', 'packed.txt'))

    def test_binary_content(self):
        self.add_packed('a', {'packed.bin': b'\xff'})
        self.add_unpacked('a', {'unpacked.bin': b'\xfe'})
        self.assertEqual(b'\xff', package_io.read_package_file('a', 'packed.bin', binary=True))
        self.assertEqual(b'\xfe', package_io.read_package_file('a', 'unpacked.bin', binary=True))

    def test_files_in_sub_directories(self):
        self.add_packed('packed', {'sub/a.txt': 'text'})
        self.add_unpacked('unpacked', {'sub/a.txt': 'text'})
        for package in ('packed', 'unpacked'):
            self.assertTrue(package_io.package_file_exists(package, 'sub/a.txt'))
            self.assertEqual('text', package_io.read_package_file(package, 'sub/a.txt'))

    def test_missing_files(self):
        self.add_packed('a', {'a.txt': ''})
        for package, file_name in (('a', 'b.txt'), ('b', 'a.txt'), ('a', None)):
            self.assertIs(False, package_io.read_package_file(package, file_name))
            self.assertFalse(package_io.package_file_exists(package, file_name))

    def test_unreadable_archives(self):
        with open(self.archive_path('corrupt'), 'wb') as fobj:
            fobj.write(b'no zip archive')
        self.assertIs(False, package_io.read_package_file('corrupt', 'a.txt'))
        self.assertFalse(package_io.package_file_exists('corrupt', 'a.txt'))

        self.add_packed('undecodable', {'a.txt': b'\xff'})
        self.assertIs(False, package_io.read_package_file('undecodable', 'a.txt'))

    def test_unreadable_files(self):
        self.add_unpacked('a', {'a.txt': b'\xff', 'sub/a.txt': ''})
        self.assertIs(False, package_io.read_package_file('a', 'a.txt'))
        self.assertIs(False, package_io.read_package_file('a', 'sub'))

    def test_package_file_exists(self):
        self.add_packed('a', {'packed.txt': ''})
        self.add_unpacked('a', {'unpacked.txt': ''})
        self.assertTrue(package_io.package_file_exists('a', 'packed.txt'))
        self.assertTrue(package_io.package_file_exists('a', 'unpacked.txt'))
        self.assertTrue(package_io.zip_file_exists('a', 'packed.txt'))
        self.assertFalse(package_io.zip_file_exists('a', 'unpacked.txt'))
        self.assertTrue(package_io.regular_file_exists('a', 'unpacked.txt'))
        self.assertFalse(package_io.regular_file_exists('a', 'packed.txt'))


class ListPackagesTests(SandboxTestCase):
    def list_dirs(self, **kwargs):
        return set(package_io.list_sublime_package_dirs(self.packages_dir, **kwargs))

    def list_files(self, **kwargs):
        return set(package_io.list_sublime_package_files(self.installed_packages_dir, **kwargs))

    def test_directories(self):
        self.add_unpacked('visible', {'a.py': ''})
        self.add_unpacked('hidden', {'.hidden-sublime-package': ''})
        self.add_unpacked('removed', {'package-control.cleanup': ''})
        self.add_unpacked('.git', {'config': ''})
        add_files(self.packages_dir, {'file.txt': ''})
        self.assertEqual({'visible'}, self.list_dirs())
        self.assertEqual({'visible', 'hidden'}, self.list_dirs(include_hidden=True))

    def test_archives(self):
        self.add_packed('visible', {'a.py': ''})
        self.add_packed('hidden', {'.hidden-sublime-package': ''})
        add_files(self.installed_packages_dir, {
            'corrupt.sublime-package': 'no zip archive',
            'pending.sublime-package-new': '',
            'file.txt': '',
            'directory.sublime-package/a.py': '',
        })
        # corrupt archives need to be listed, in order to be able to remove them
        self.assertEqual({'visible', 'corrupt'}, self.list_files())
        self.assertEqual({'visible', 'corrupt', 'hidden'}, self.list_files(include_hidden=True))

    def test_missing_directory(self):
        path = os.path.join(self.data_dir, 'missing')
        self.assertEqual([], list(package_io.list_sublime_package_dirs(path)))
        self.assertEqual([], list(package_io.list_sublime_package_files(path)))


class CreateEmptyFileTests(SandboxTestCase):
    def test_creates_file(self):
        path = os.path.join(self.data_dir, 'cookie')
        self.assertTrue(package_io.create_empty_file(path))
        self.assertEqual(0, os.path.getsize(path))

    def test_keeps_existing_file(self):
        add_files(self.data_dir, {'cookie': 'content'})
        path = os.path.join(self.data_dir, 'cookie')
        self.assertTrue(package_io.create_empty_file(path))
        self.assertEqual(7, os.path.getsize(path))

    def test_reports_failure(self):
        self.assertFalse(package_io.create_empty_file(os.path.join(self.data_dir, 'missing', 'cookie')))


class UntrustedPathTests(SandboxTestCase):
    def test_files_outside_of_package_are_not_read(self):
        add_files(self.data_dir, {'secret.txt': 'secret'})
        self.add_unpacked('a', {'a.txt': ''})
        for path in ('../../secret.txt', '..\\..\\secret.txt', os.path.join(self.data_dir, 'secret.txt')):
            self.assertIs(False, package_io.read_package_file('a', path), path)
            self.assertFalse(package_io.package_file_exists('a', path), path)
        for name in ('', '.', '..', 'a/b'):
            self.assertIs(False, package_io.read_package_file(name, 'secret.txt'), name)
            self.assertFalse(package_io.package_file_exists(name, 'secret.txt'), name)

    def test_package_names_can_not_refer_to_other_folders(self):
        for get_path in (
            package_io.get_package_dir,
            package_io.get_installed_package_path,
            package_io.get_package_cache_dir,
            package_io.get_package_module_cache_dir,
        ):
            for name in ('', '.', '..', '../a', 'a/b'):
                with self.assertRaises(ValueError, msg=name):
                    get_path(name)

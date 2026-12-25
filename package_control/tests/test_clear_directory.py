import os
import unittest

from ..clear_directory import clear_directory, delete_directory
from ._fakes import SandboxTestCase, add_files, read_files


def fail(*args):
    raise PermissionError(13, 'Permission denied')


class ClearDirectoryTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.dir = self.make_dir('directory')
        add_files(self.dir, {'a.txt': 'a', 'b/c.txt': 'c', 'b/d/e.txt': 'e'})

    def test_clear_keeps_directory(self):
        self.assertTrue(clear_directory(self.dir))
        self.assertEqual([], os.listdir(self.dir))

    def test_delete_removes_directory(self):
        self.assertTrue(delete_directory(self.dir))
        self.assertFalse(os.path.exists(self.dir))

    def test_missing_directory(self):
        path = os.path.join(self.data_dir, 'missing')
        self.assertTrue(clear_directory(path))
        self.assertFalse(delete_directory(path))

    def test_clear_keeps_ignored_files(self):
        ignored_file = os.path.normcase(os.path.join(self.dir, 'a.txt'))
        self.assertTrue(clear_directory(self.dir, {ignored_file}))
        self.assertEqual({'a.txt': b'a'}, read_files(self.dir))

    def test_locked_files_are_moved_to_trash(self):
        self.patch(os, 'remove', fail)
        self.assertTrue(delete_directory(self.dir))
        self.assertFalse(os.path.exists(self.dir))
        self.assertEqual([b'a', b'c', b'e'], sorted(read_files(self.trash_dir).values()))

    def test_failure(self):
        self.patch(os, 'remove', fail)
        self.patch(os, 'rename', fail)
        self.assertFalse(clear_directory(self.dir))
        self.assertFalse(delete_directory(self.dir))
        for function in (clear_directory, delete_directory):
            with self.assertRaises(PermissionError):
                function(self.dir, ignore_errors=False)
        self.assertEqual(3, len(read_files(self.dir)))

    def test_leaves_deleted_working_directory(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(os.path.join(self.dir, 'b'))
        self.assertTrue(delete_directory(self.dir))
        self.assertTrue(os.path.samefile(self.data_dir, os.getcwd()))


@unittest.skipIf(os.name == 'nt', 'Creating symlinks requires privileges on Windows')
class SymlinkTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.target = self.make_dir('target')
        add_files(self.target, {'a.txt': 'a'})

    def test_symlink_is_removed_without_its_target(self):
        link = os.path.join(self.data_dir, 'link')
        os.symlink(self.target, link)
        self.assertTrue(delete_directory(link))
        self.assertFalse(os.path.lexists(link))
        self.assertEqual({'a.txt': b'a'}, read_files(self.target))

    def test_symlinked_directory_is_not_cleared(self):
        link = os.path.join(self.data_dir, 'link')
        os.symlink(self.target, link)
        clear_directory(link)
        self.assertTrue(os.path.islink(link))
        self.assertEqual({'a.txt': b'a'}, read_files(self.target))

    def test_symlinked_parent_directory(self):
        real_parent = self.make_dir('real parent')
        parent = os.path.join(self.data_dir, 'parent')
        os.symlink(real_parent, parent)
        for function in (clear_directory, delete_directory):
            path = os.path.join(parent, 'directory')
            add_files(path, {'a.txt': '', 'b/c.txt': ''})
            os.symlink(self.target, os.path.join(path, 'link'))
            os.symlink(self.target, os.path.join(path, 'b', 'link'))
            self.assertTrue(function(path))
            self.assertEqual([] if function is delete_directory else ['directory'], os.listdir(real_parent))
            self.assertEqual({}, read_files(real_parent))
            self.assertEqual({'a.txt': b'a'}, read_files(self.target))

    def test_nested_symlink_is_removed_without_its_target(self):
        path = self.make_dir('directory')
        os.symlink(self.target, os.path.join(path, 'link'))
        self.assertTrue(delete_directory(path))
        self.assertFalse(os.path.exists(path))
        self.assertEqual({'a.txt': b'a'}, read_files(self.target))

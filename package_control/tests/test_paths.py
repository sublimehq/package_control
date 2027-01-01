import ntpath
import os
import sys
import types
import unittest

from .. import sys_path
from ..sys_path import longpath, shortpath
from ._data_decorator import data, data_decorator


@data_decorator
@unittest.skipIf(sys.platform == "win32", "Relevant only on MacOS/Linux")
class UnixPathTests(unittest.TestCase):
    @data(
        (
            # convert short -> long
            (R"folder", R"folder"),
            (R"C:\folder", R"C:\folder"),
            (R"C:/folder", R"C:/folder"),
            (R"/folder", R"/folder"),
            (R"\\localhost\folder", R"\\localhost\folder"),
            (R"\\localhost/folder", R"\\localhost/folder"),
        )
    )
    def longpath(self, input, result):
        self.assertEqual(longpath(input), result)

    @data(
        (
            # convert long -> short
            (R"folder", R"folder"),
            (R"C:\folder", R"C:\folder"),
            (R"C:/folder", R"C:/folder"),
            (R"/folder", R"/folder"),
            (R"\\localhost\folder", R"\\localhost\folder"),
        )
    )
    def shortpath(self, input, result):
        self.assertEqual(shortpath(input), result)


def windows_function(name):
    """
    Create a copy of a ``sys_path`` function, which applies Windows' path rules on all platforms

    It ensures behavior not to depend on python version, as ``ntpath`` changed over time.
    The original function is not touched, as it is used by the running plugin.
    """

    namespace = dict(
        vars(sys_path),
        PREFIX="\\\\?\\",
        UNC_PREFIX="\\\\?\\UNC\\",
        os=types.SimpleNamespace(path=ntpath),
    )
    for function in (longpath, shortpath):
        namespace[function.__name__] = types.FunctionType(function.__code__, namespace)
    return namespace[name]


@data_decorator
class WindowsPathTests(unittest.TestCase):
    @data(
        (
            # convert short -> long
            (R"folder", R"\\?\folder"),
            (R"C:\folder", R"\\?\C:\folder"),
            (R"C:/folder", R"\\?\C:\folder"),
            (R"\\localhost\folder", R"\\?\UNC\localhost\folder"),
            (R"\\localhost/folder", R"\\?\UNC\localhost\folder"),
            # long paths unchanged
            (R"\\?\C:\folder", R"\\?\C:\folder"),
            (R"\\?\UNC\localhost\folder", R"\\?\UNC\localhost\folder"),
            (R"\\?\Volume{1234}\folder", R"\\?\Volume{1234}\folder"),
            (R"\\.\folder", R"\\.\folder"),
            # long paths are normalized
            (R"\\?\C:\folder\sub/file.txt", R"\\?\C:\folder\sub\file.txt"),
            (R"\\?\C:\folder\.\sub//..\file.txt", R"\\?\C:\folder\file.txt"),
            (R"\\?\UNC\localhost\folder\sub/file.txt", R"\\?\UNC\localhost\folder\sub\file.txt"),
        )
    )
    def longpath(self, input, result):
        self.assertEqual(windows_function("longpath")(input), result)

    @data(
        (
            # convert long -> short
            (R"\\?\folder", R"folder"),
            (R"\\?\C:\folder", R"C:\folder"),
            (R"\\?\UNC\localhost\folder", R"\\localhost\folder"),
            # short paths unchanged
            (R"C:\folder", R"C:\folder"),
            (R"\\localhost\folder", R"\\localhost\folder"),
        )
    )
    def shortpath(self, input, result):
        self.assertEqual(windows_function("shortpath")(input), result)


class SafeJoinTests(unittest.TestCase):

    """
    Paths of untrusted sources must not leave their base folder
    """

    def test_relative_paths(self):
        for path, parts in (
            ('a', ['a']),
            ('a/b', ['a', 'b']),
            ('a\\b', ['a', 'b']),
            ('./a//./b/', ['a', 'b']),
            ('.hidden/a..b', ['.hidden', 'a..b']),
        ):
            self.assertEqual(os.path.join('root', *parts), sys_path.safe_join('root', path), path)

    def test_paths_leaving_base_folder(self):
        for path in (
            '', '.', './', '..', '../a', 'a/../b', 'a/..', 'a\\..\\b', 'a/.. /b', '.../a',
            '/a', '\\a', '//host/a', 'C:', 'C:/a', 'C:\\a', 'a/C:/b', 'a\0',
        ):
            with self.assertRaises(ValueError, msg=path):
                sys_path.safe_join('root', path)

    def test_child_paths(self):
        for name in ('a', 'a.b', '.a', 'a b', 'a.'):
            self.assertEqual(os.path.join('root', name), sys_path.child_path('root', name), name)
        for name in ('', '.', '..', 'a/b', '/a', '../a', 'a\0'):
            with self.assertRaises(ValueError, msg=name):
                sys_path.child_path('root', name)

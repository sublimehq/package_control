import os
import re
import sys

import sublime

PREFIX, UNC_PREFIX = ('\\\\?\\', '\\\\?\\UNC\\') if sys.platform == 'win32' else ('', '')

__executable_path = sublime.executable_path()
if not __executable_path:
    # Until ST4187 sublime.executable_path() doesn't return anything at import time.
    # On python 3.3 os.abspath() is required to return absolute path of sys.executable
    __executable_path = os.path.abspath(sys.executable)

# Default packages are located in application installation directory next to executables.
__default_packages_path = os.path.join(os.path.dirname(__executable_path), 'Packages')
if not os.path.isdir(__default_packages_path):
    # Fall back to detecting the path using the location of the module
    import Default.sort as default_module
    try:
        # python 3.8+
        __default_packages_path = os.path.dirname(os.path.dirname(default_module.__spec__.origin))
    except (AttributeError, NameError):
        # python 3.3
        __default_packages_path = os.path.dirname(os.path.dirname(default_module.__file__))

if not os.path.isdir(__default_packages_path):
    raise FileNotFoundError('Default Packages')

# Determine user's data path.
# - for portable setups resolves to __executable_path/Data
# - for Normal setups resolves to %APPDATA%\Sublime Text or ~/.config/sublime-text
# When loaded as a .sublime-package file, __file__ ends up being
# {data_dir}/Installed Packages/Package Control.sublime-package/package_control/sys_path.py
# When loaded as unpacked package, __file__ ends up being
# {data_dir}/Packages/Package Control/package_control/sys_path.py
try:
    # python 3.8+
    __data_path = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__spec__.origin))))
except (AttributeError, NameError):
    # python 3.3
    __data_path = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# Determine extracted packages path
__packages_path = os.path.join(__data_path, 'Packages')
if not os.path.isdir(__packages_path):
    # in ST development environment default package must be a directory
    if not os.path.isdir(os.path.join(__default_packages_path, 'Default')):
        raise FileNotFoundError('Packages')
    __packages_path = __default_packages_path

# Determine installed packages path
__installed_packages_path = os.path.join(__data_path, 'Installed Packages')
if not os.path.isdir(__installed_packages_path):
    __installed_packages_path = None

if __installed_packages_path is None:
    if sys.platform == 'darwin':
        __data_path = os.path.expanduser('~/Library/Application Support')
    elif sys.platform == 'win32':
        __data_path = os.environ.get('APPDATA')
    else:
        __data_path = os.environ.get('XDG_CONFIG_HOME')
        if __data_path is None:
            __data_path = os.path.expanduser('~/.config')

    if __data_path:
        for __leaf in ('Sublime Text Development', 'Sublime Text 3 Development'):
            if sys.platform not in {'win32', 'darwin'}:
                __leaf = __leaf.lower().replace(' ', '-')
            __data_path = os.path.join(__data_path, __leaf)
            __installed_packages_path = os.path.join(__data_path, 'Installed Packages')
            if not os.path.exists(__installed_packages_path):
                __installed_packages_path = None

    if __installed_packages_path is None:
        raise FileNotFoundError('Installed Packages')

assert __data_path


def add_dependency(name, first=False):
    """
    A backward compatibility dummy

    1. Satisfies 01_package_control_loader until migration is complete.
       Reduces amount of tracebacks printed to console.

    2. Some plugins such as AutomaticPackageReloader make use of it, too.
    """


def python_versions():
    """
    Return a tuple of supported python versions.

    returns
        A tuple of e.g. ("3.3", "3.8")
    """
    return tuple(lib_paths())


def cache_path():
    """
    Returns the ST cache directory

    :return:
        A string of ST's cache directory
    """
    global __cache_path

    if not __cache_path:
        cache_path = sublime.cache_path()
        if not cache_path:
            raise RuntimeError("ST API error: cache_path() returned None!")
        __cache_path = longpath(sublime.cache_path())

    return str(__cache_path)


def data_path():
    """
    Returns the ST data directory

    :return:
        A string of ST's data directory
    """

    return str(__data_path)


def lib_paths():
    """
    Returns a dict of version-specific lib folders

    CAUTION:
        Keys must be ordered by PEP440 for `python_versions()` function!
        Hence oder of adding items to dict is important!

    :return:
        A dict with the key "3.3" and possibly the key "3.8"
    """
    try:
        return lib_paths.cache
    except AttributeError:
        assert __data_path
        st_version = int(sublime.version())
        if st_version >= 4000:
            # register plugin_host-3.3
            have_py33 = st_version < 4193
            if not have_py33:
                settings = sublime.load_settings("Preferences.sublime-settings")
                have_py33 = not settings.get("disable_plugin_host_3.3", False)
                if have_py33:
                    root = os.path.dirname(__executable_path)
                    fext = ".exe" if sublime.platform() == "windows" else ""
                    have_py33 = os.path.isfile(os.path.join(root, "plugin_host-3.3" + fext))
            lib_paths.cache = {"3.3": os.path.join(__data_path, "Lib", "python33")} if have_py33 else {}
            # register plugin_host-3.xx
            if st_version >= 4203:
                lib_paths.cache["3.14"] = os.path.join(__data_path, "Lib", "python314")
            elif st_version >= 4201:
                raise ValueError("Unsupported ST build!")
            elif st_version >= 4000:
                lib_paths.cache["3.8"] = os.path.join(__data_path, "Lib", "python38")
        else:
            lib_paths.cache = {"3.3": os.path.join(__data_path, "Lib", "python3.3")}

        return lib_paths.cache


def default_packages_path():
    """
    Returns the ST default/bundled packages directory

    :return:
        A string of ST's default packages directory
    """

    return str(__default_packages_path)


def installed_packages_path():
    """
    Returns the ST installed packages directory

    :return:
        A string of ST's installed packages directory
    """

    return str(__installed_packages_path)


def packages_path():
    """
    Returns the ST packages directory

    :return:
        A string of ST's packages directory
    """

    return str(__packages_path)


def trash_path():
    """
    Returns the ST trash directory

    :return:
        A string of ST's trash directory
    """

    return str(__trash_path)


def python_libs_cache_path(python_version):
    """
    Returns the libraries' module cache directory

    :return:
        A string of ST's python cache directory of installed libraries
    """

    global __python_libs_cache_path

    if __python_libs_cache_path is None:
        if __is_portable:
            root = os.path.join(cache_path(), '__pycache__', 'install', 'Data', 'Lib')
        else:
            root = os.path.join(cache_path(), '__pycache__', 'data', 'Lib')

        __python_libs_cache_path = {
            py: None if py == "3.3" else os.path.join(root, os.path.basename(lib))
            for py, lib in lib_paths().items()
        }

    return str(__python_libs_cache_path[python_version])


def python_packages_cache_path():
    """
    Returns the packages' module cache directory

    :return:
        A string of ST's python cache directory of installed packages
    """

    global __python_packages_cache_path

    if __python_packages_cache_path is None:
        if __is_portable:
            __python_packages_cache_path = os.path.join(
                cache_path(), '__pycache__', 'install', 'Data', 'Packages'
            )
        else:
            __python_packages_cache_path = os.path.join(
                cache_path(), '__pycache__', 'data', 'Packages'
            )

    return str(__python_packages_cache_path)


def pc_cache_dir():
    """
    Returns the cache directory for Package Control files

    :return:
        A string of the Package Control cache directory
    """

    global __package_control_cache_path

    if __package_control_cache_path is None:
        __package_control_cache_path = os.path.join(cache_path(), 'Package Control')

    return str(__package_control_cache_path)


def user_config_dir():
    """
    Returns the directory for the user's config

    :return:
        A string of the User configuration directory
    """

    return str(__user_config_path)


def longpath(path):
    """
    Normalize path, eliminating double slashes, etc.

    This is a patched version of ntpath.normpath(), which

    1. replaces `/` by `\\` on Windows, even if the absolute path specified is
       already prefixed by \\\\?\\ or \\\\.\\ to make sure to avoid WinError 123
       when calling functions like ntpath.realpath().

    2. always prepends \\\\?\\ on Windows to enable long paths support.

    This is to workaround some shortcomings of python stdlib.

    :param path:
        The absolute path to normalize

    :returns:
        A normalized path string
    """
    if PREFIX:
        # Older python versions don't normalize already prefixed paths.
        path = shortpath(path.replace('/', '\\'))

    path = os.path.normpath(path)

    if PREFIX and not path.startswith('\\\\.\\'):
        if path.startswith('\\\\'):
            return UNC_PREFIX + path[2:]
        return PREFIX + path
    return path


def shortpath(path):
    """
    Return unprefixed absolute path

    :param path:
        The absolute path to remove prefix from

    :returns:
        An unprefixed path string
    """
    if PREFIX:
        if path.startswith(UNC_PREFIX):
            return '\\\\' + path[len(UNC_PREFIX):]
        if path.startswith(PREFIX):
            return path[len(PREFIX):]
    return path


def split_path(path):
    """
    Split a relative path of an untrusted source into its components

    Both separators are recognized on all platforms, as the path may have been
    created on any of them.

    :param path:
        A relative path

    :returns:
        A list of components, without empty and "." ones

    :raises:
        ValueError, if the path is absolute or may refer to a parent directory
    """
    parts = re.split(r'[/\\]', path)
    if len(parts) > 1 and not parts[0]:
        raise ValueError('Absolute path: {!r}'.format(path))

    parts = [part for part in parts if part not in ('', '.')]
    for part in parts:
        # Windows may ignore trailing dots and spaces, so ".. " is unsafe, too
        if not part.rstrip('. ') or '\0' in part or re.match(r'[a-zA-Z]:\Z', part) or os.path.splitdrive(part)[0]:
            raise ValueError('Unsafe path: {!r}'.format(path))

    return parts


def safe_join(root, path):
    """
    Join a folder and a relative path of an untrusted source

    :param root:
        The absolute path of the folder

    :param path:
        The relative path of a file or folder within ``root``

    :returns:
        An absolute path within ``root``

    :raises:
        ValueError, if the path doesn't refer to anything within ``root``
    """
    parts = split_path(path)
    if not parts:
        raise ValueError('Unsafe path: {!r}'.format(path))
    return os.path.join(root, *parts)


def is_child_name(name):
    """
    Whether a name refers to a direct child of whatever folder it is joined with

    :param name:
        A file or folder name

    :returns:
        A bool
    """
    return (
        name not in ('', os.curdir, os.pardir)
        and '\0' not in name
        and os.path.basename(name) == name
        and not os.path.splitdrive(name)[0]
    )


def child_path(root, name):
    """
    Join a folder and the name of one of its direct children

    :param root:
        The absolute path of the folder

    :param name:
        The name of a file or folder in ``root``

    :returns:
        An absolute path

    :raises:
        ValueError, if the name refers to anything else
    """
    if not is_child_name(name):
        raise ValueError('Unsafe name: {!r}'.format(name))
    return os.path.join(root, name)


if PREFIX:
    __data_path = longpath(__data_path)
    __default_packages_path = longpath(__default_packages_path)
    __installed_packages_path = longpath(__installed_packages_path)
    __packages_path = longpath(__packages_path)

__cache_path = None
__package_control_cache_path = None
__python_libs_cache_path = None
__python_packages_cache_path = None
__trash_path = os.path.join(__data_path, "Trash")
__user_config_path = os.path.join(__packages_path, 'User')
__is_portable = __data_path == os.path.join(os.path.dirname(__executable_path), "Data")

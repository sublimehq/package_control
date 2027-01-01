import os
import re
import shutil
from datetime import datetime
from hashlib import sha1

import sublime

from . import distinfo, sys_path
from .clear_directory import delete_directory
from .console_write import console_write

BUILTIN_LIBRARIES = {
    "3.3": {},
    "3.8": {"enum34", "pathlib", "typing"},
    "3.14": {"enum34", "pathlib", "typing"},
}
"""3rd-party libraries, which are part of stdlib as of certain python version"""

DEPENDENCY_NAME_MAP = {
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "enum": "enum34",
    "pymdownx": "pymdown-extensions",
    "python-jinja2": "Jinja2",
    "python-markdown": "Markdown",
    "python-pywin32": "pywin32",
    "python-six": "six",
    "python-toml": "toml",
    "pyyaml": "PyYAML",
    "ruamel-yaml": "ruamel.yaml",
    "serial": "pyserial",
}
"""
Most legacy dependency are simply re-packed python packages.
Some of them had been given different names, which would cause issues, when
installing them directly from pypi.org. They are therefore translated, using
the following name map. This way legacy and maybe unmaintained packages
which still request old dependencies are pointed to the new ones,
which should reduce friction when moving on to python 3.8 onwards.
"""

PEP491_NAME_PATTERN = re.compile(r"[^\w.]+", re.UNICODE)
"""PEP491 package name escape pattern."""


def escape_name(name):
    """
    Escape library name according to PEP491

    :param name:
        library name

    :returns:
        PEP491 escaped distribution name
    """
    return PEP491_NAME_PATTERN.sub("_", name)


def _normalize_name(name):
    """
    Names only differing in case or by ".", "-" and "_" refer to the same
    distribution according to PEP503. The "dist-info" folder of the library
    "zope.interface" may be called "zope_interface-1.0.dist-info" for example.

    :param name:
        library name

    :returns:
        The normalized distribution name
    """
    return re.sub(r"[-_.]+", "_", escape_name(name)).lower()


def dist_info_pattern(dist_name):
    """
    :param dist_name:
        The distribution name of a library

    :returns:
        A regular expression matching the "dist-info" folder of any spelling of the name
    """
    parts = _normalize_name(dist_name).split("_")
    return r"{}-\S+\.dist-info".format("[-_.]+".join(map(re.escape, parts)))


def difference(libraries, others):
    """
    :param libraries:
        A set of ``Library`` objects

    :param others:
        A set of ``Library`` objects

    :returns:
        The set of ``libraries``, which are not part of ``others`` in any spelling
    """

    def key(lib):
        return _normalize_name(lib.dist_name), lib.python_version

    known = set(map(key, others))
    return {lib for lib in libraries if key(lib) not in known}


def translate_name(name):
    """
    Translate old dependency name to real pypi library name

    :param name:
        Legacy Sublime Text dependency name

    :returns:
        PyPI complient library name.
    """
    return DEPENDENCY_NAME_MAP.get(name, name)


def names_to_libraries(names, python_version):
    """
    Convert a set of dependency names into libraries.

    :param names:
        The iteratable of possibly legacy dependency or library names.

    :param python_version:
        The python version to built the set for.

    :returns:
        A generator object of ``Library`` objects.
    """
    builtins = BUILTIN_LIBRARIES.get(python_version, set())

    for name in names:
        name = translate_name(name)
        if name not in builtins:
            yield Library(name, python_version)

    return None


class Library:
    __slots__ = ["name", "dist_name", "python_version"]

    def __init__(self, name, python_version):
        if not isinstance(name, str):
            raise TypeError("name must be a unicode string")
        if not name:
            raise ValueError("name must not be empty")

        if not isinstance(python_version, str):
            raise TypeError("python_version must be a unicode string")
        if python_version not in BUILTIN_LIBRARIES:
            raise ValueError(
                "python_version must be one of {}, not {!r}".format(
                    sys_path.python_versions(), python_version
                )
            )

        self.name = name
        self.dist_name = escape_name(self.name).lower()
        self.python_version = python_version

    def __repr__(self):
        return "{}({!r}, {!r})".format(self.__class__.__name__, self.name, self.python_version)

    def __str__(self):
        return self.name

    def __hash__(self):
        return hash(self._to_tuple())

    def __eq__(self, rhs):
        return self._to_tuple() == rhs._to_tuple()

    def __ne__(self, rhs):
        return self._to_tuple() != rhs._to_tuple()

    def __gt__(self, rhs):
        return self._to_tuple() > rhs._to_tuple()

    def __lt__(self, rhs):
        return self._to_tuple() < rhs._to_tuple()

    def _to_tuple(self):
        return (self.dist_name, self.python_version)


class InstalledLibrary(Library):
    __slots__ = ["dist_info"]

    def __init__(self, install_root, dist_info_dir, python_version):
        self.dist_info = distinfo.DistInfoDir(install_root, dist_info_dir)
        self.name = self.dist_info.read_metadata()["name"]
        self.dist_name = dist_info_dir[: dist_info_dir.find("-")].lower()
        self.python_version = python_version

    def is_managed(self):
        """
        Library was installed and is therefore managed by Package Control.
        """
        return self.dist_info.read_installer() == self.dist_info.generate_installer().strip()


# errors raised by ``InstalledLibrary()`` due to a missing or broken "METADATA"
METADATA_ERRORS = (FileNotFoundError, KeyError, ValueError)


def _add_installed(libraries, install_root, dist_info_dir, python_version):
    """
    Add an ``InstalledLibrary`` to a set, unless its "METADATA" can't be read

    A broken one is treated like a missing one, so it is installed again, if it
    is required.
    """

    try:
        libraries.add(InstalledLibrary(install_root, dist_info_dir, python_version))
    except METADATA_ERRORS as e:
        console_write('Ignoring broken library "%s": %r', (os.path.join(install_root, dist_info_dir), e))


def list_all():
    """
    List all dependencies installed

    :return:
        A set of InstalledLibrary() object
    """

    out = set()
    for python_version, install_root in sys_path.lib_paths().items():
        for fname in os.listdir(install_root):
            if not fname.endswith(".dist-info"):
                continue
            record_path = os.path.join(install_root, fname, "RECORD")
            if not os.path.isfile(record_path):
                continue
            _add_installed(out, install_root, fname, python_version)

    return out


def list_unmanaged():
    """
    List all dependencies installed that Package Control didn't install

    :return:
        A set of InstalledLibrary() objects
    """

    out = set()
    for python_version, install_root in sys_path.lib_paths().items():
        for fname in os.listdir(install_root):
            if not fname.lower().endswith(".dist-info"):
                continue
            installer_path = os.path.join(install_root, fname, "INSTALLER")
            if not os.path.isfile(installer_path):
                continue

            # We ignore what we've installed since we want unmanaged libraries
            if distinfo.DistInfoDir(install_root, fname).read_installer().startswith("Package Control"):
                continue

            _add_installed(out, install_root, fname, python_version)

    return out


def find_installed(lib):
    """
    Find a library by name in given directory.

    :param library_name:
        An unicode string of the library name

    :param python_version:
        A unicode string of "3.3" or "3.8"

    returns:
        An InstalledLibrary() object
    """
    pattern = re.compile(dist_info_pattern(lib.dist_name), re.IGNORECASE)
    install_root = sys_path.lib_paths()[lib.python_version]
    for fname in os.listdir(install_root):
        if pattern.match(fname):
            try:
                return InstalledLibrary(install_root, fname, lib.python_version)
            except METADATA_ERRORS:
                # remove malformed dist-info dir to enforce library re-installation
                #   METADATA missing, not readable or does not contain "name"
                delete_directory(os.path.join(install_root, fname))
                break

    return None


def convert_dependency(dependency_path, python_version, name, version, description, url):
    """
    Modifies a directory containing an old-style dependency into a library,
    in-place. This adds the .dist-info dir inside of the dependency_path
    so that the top-level files and dirs can be copied to the final
    destination.

    :param dependency_path:
        A unicode path the dependency was installed or extracted into.
        This directory will contain one of the following folders:
         - "all"
         - "st3"
         - "st3_{OS}"
         - "st3_{OS}_{ARCH}"
         - "st4"
         - "st4_{PY}"
         - "st4_{PY}_{OS}"
         - "st4_{PY}_{OS}_{ARCH}"

    :param python_version:
        A unicode string of "3.3", "3.8" or "3.14"

    :param name:
        A unicode string of the library name

    :param version:
        A unicode string of a PEP 440 version

    :param description:
        An optional unicode string of a description of the library

    :param url:
        An optional unicode string of the homepage for the library
    """

    # convert legacy dependency names to official pypi package names
    name = translate_name(name)

    py = python_version.replace(".", "")
    plat = sublime.platform()
    arch = sublime.arch()

    install_rel_paths = []

    # include st4 dependencies on ST4, only
    if int(sublime.version()) >= 4000:
        # platform / arch specific releases must exactly match requested python version
        # as they are expected to contain compiled libraries
        install_rel_paths.append(("st4_arch", "st4_py{}_{}_{}".format(py, plat, arch)))
        install_rel_paths.append(("st4_plat", "st4_py{}_{}".format(py, plat)))
        # pure python releases for python 3.8+
        install_rel_paths.append(("st4_py", "st4_py38"))
        install_rel_paths.append(("st4", "st4"))

    # platform/arch specific st3 dependencies are most likely only compatible with python 3.3
    if python_version == "3.3":
        install_rel_paths.append(("st3_arch", "st3_{}_{}".format(plat, arch)))
        install_rel_paths.append(("st3_plat", "st3_{}".format(plat)))

    # commonly supported variants
    install_rel_paths.append(("st3", "st3"))
    install_rel_paths.append(("all", "all"))

    # Find source paths
    # 1. Begin with st4 and fallback to st3 dependencies.
    # 2. Begin with most specific followed by more generic variants.
    src_dir = None
    plat_specific = False
    for variant, rel_path in install_rel_paths:
        install_path = os.path.join(dependency_path, rel_path)
        if os.path.exists(install_path):
            src_dir = install_path
            plat_specific = variant in ("st3_arch", "st3_plat", "st4_arch", "st4_plat")
            break

    if not src_dir:
        raise ValueError("Unrecognized or incompatible source archive layout")

    did_name = "{}-{}.dist-info".format(escape_name(name), version)
    did = distinfo.DistInfoDir(src_dir, did_name)
    did.ensure_exists()
    did.write_metadata(name, version, description, url)
    did.write_installer()
    did.write_wheel(python_version, plat_specific)

    extra_filenames = did.extra_files()
    shared_exts = did.shared_lib_extensions()

    # We filter the list of files in dependencies to remove things like
    # .sublime-* files since they aren't supported when located in the
    # library folder.
    package_dirs = []
    package_files = []
    for fname in os.listdir(src_dir):
        path = os.path.join(src_dir, fname)
        ext = os.path.splitext(fname)[-1]
        lf = fname.lower()
        if os.path.isdir(path):
            package_dirs.append(fname)
        elif ext in {".py", ".pyc"}:
            package_files.append(fname)
        elif ext in shared_exts:
            package_files.append(fname)
        elif lf in extra_filenames:
            # Extra files in the root need to be put into the
            # .dist-info dir since that is the only place we can
            # ensure there won't be name conflicts
            new_path = os.path.join(src_dir, did_name, fname)
            shutil.copy(path, new_path)
            # We don't add the paths to package_files, since the RECORD
            # automatically includes everything in the .dist-info dir

    # Also look in the root of the package for the extra files since most
    # dependencies put the files there
    for fname in os.listdir(dependency_path):
        if fname.lower() in extra_filenames:
            path = os.path.join(dependency_path, fname)
            new_path = os.path.join(src_dir, did_name, fname)
            shutil.copy(path, new_path)

    did.write_record(package_dirs, package_files)

    return did


def install(dist_info, new_install_root):
    """
    :param dist_info:
        A distinfo.DistInfoDir() object of the package to install

    :param new_install_root:
        A unicode path to the directory to move the dist_info into
    """

    # "dist-info" is moved last, so an interrupted installation is not listed as
    # installed, but repeated.
    for rel_path in sorted(dist_info.top_level_paths(), key=lambda path: path == dist_info.dir_name):
        # Never replace Lib/pythonXY itself or anything outside of it.
        # Note: ``top_level_paths()`` returns "..", "" or "C:", if RECORD contains
        # relative paths pointing to parent directories or absolute paths.
        rel_path = os.path.normpath(rel_path)
        if not sys_path.is_child_name(rel_path):
            continue

        src_path = os.path.join(dist_info.install_root, rel_path)
        dest_path = os.path.join(new_install_root, rel_path)
        dest_parent = os.path.dirname(dest_path)
        os.makedirs(dest_parent, exist_ok=True)
        # shutil.move() will nest folders if the destination exists already
        if os.path.isdir(src_path):
            if os.path.exists(dest_path):
                delete_directory(dest_path, ignore_errors=False)
            dest_path = dest_parent
        shutil.move(src_path, dest_path)


def remove(installed_library):
    """
    Deletes all of the files from a library

    :param install_root:
        A unicode string of directory libraries are installed in

    :param installed_library:
        A InstalledLibrary object representing the library to remove

    :raises:
        OSError - when a permission error occurs trying to remove a file
    """

    dist_info = installed_library.dist_info
    if not dist_info.exists():
        raise distinfo.DistInfoNotFoundError()

    # Bytecode cache directory and extension
    python_version = installed_library.python_version
    cache_dir = sys_path.python_libs_cache_path(python_version)
    cache_ext = ".cpython-{}.opt-1.pyc".format(python_version.replace(".", ""))

    # use timestamp as session id, in case library is installed/removed
    # multiple times to avoid naming conflicts, when moving to trash.
    session_id = str(datetime.now())

    # Especially on Windows, files may be locked and therefore can't be removed,
    # while loaded. They can however be renamed, thus moving them to trash directory is
    # possible in order to simulate deletion for the sense of managing packages/libraries.
    trash_dir = sys_path.trash_path()
    os.makedirs(trash_dir, exist_ok=True)

    def remove_file(path):
        try:
            os.remove(path)
        except OSError:
            trash_path = os.path.join(
                trash_dir,
                sha1((session_id + path).encode('utf-8')).hexdigest().lower()
            )
            os.rename(path, trash_path)

    try:
        top_level_paths = dist_info.top_level_paths()
    except (FileNotFoundError, ValueError) as e:
        # the files are unknown, so only forget about the library
        console_write(
            '''
            Only removing "dist-info" of the library "%s" for Python %s, as "RECORD" is broken: %s
            ''',
            (installed_library.name, python_version, e)
        )
        top_level_paths = []

    for rel_path in top_level_paths:
        # Remove the .dist-info dir last so we have info for clean-up in case
        # we hit an error along the way
        if rel_path == dist_info.dir_name:
            continue

        # Prevent removal of Lib/pythonXY itself and anything outside of it.
        rel_path = os.path.normpath(rel_path)
        if not sys_path.is_child_name(rel_path):
            continue

        abs_path = os.path.join(dist_info.install_root, rel_path)

        if os.path.isdir(abs_path):
            delete_directory(abs_path, ignore_errors=False)

            # remove bytecode cache
            if cache_dir:
                delete_directory(os.path.join(cache_dir, rel_path))

        elif os.path.isfile(abs_path):
            remove_file(abs_path)

            # remove bytecode cache
            if cache_dir and abs_path.endswith(".py"):
                try:
                    remove_file(os.path.join(cache_dir, rel_path[:-3] + cache_ext))
                except OSError:
                    pass

    # remove .dist-info directory
    delete_directory(dist_info.path, ignore_errors=False)

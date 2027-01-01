import contextlib
import datetime
import errno
import functools
import hashlib
import json
import os
import posixpath
import re
import shutil
import tempfile
import time
import traceback
import zipfile
from functools import partial
from io import BytesIO
from stat import S_IXUSR
from threading import RLock
from urllib.parse import urlencode

import sublime

from . import __version__, library, pep440, sys_path
from .cache import clear_cache, get_cache, set_cache
from .clear_directory import clear_directory, delete_directory, is_symlink
from .console_write import console_write
from .download_manager import http_get, is_download_allowed
from .downloaders.download_size_limit import MAX_DOWNLOAD_SIZE
from .downloaders.downloader_exception import DownloaderException
from .failures import Failures
from .package_io import (
    create_empty_file,
    get_installed_package_path,
    get_package_cache_dir,
    get_package_dir,
    get_package_module_cache_dir,
    is_valid_file_name,
    is_valid_package_name,
    list_sublime_package_dirs,
    list_sublime_package_files,
    package_file_exists,
    read_package_file,
    regular_file_exists,
    zip_file_exists,
)
from .package_registry import PackageRegistry
from .package_version import PackageVersion, parse_version, version_sort
from .release_age import ReleaseAgePolicy
from .selectors import (
    get_compatible_platform,
    is_compatible_platform,
    is_compatible_version,
)
from .settings import load_list_setting, pc_settings_filename
from .upgraders.git_upgrader import GitUpgrader
from .upgraders.hg_upgrader import HgUpgrader

ZIP_UNIX_SYSTEM = 3

# entry of an archive kept for next start, which tells how to install it
DEFERRED_INFO = 'package-control.deferred.json'

# Expected types of values of package-metadata.json and replacements of invalid ones,
# whereby ``None`` means to drop the value.
METADATA_TYPES = (
    ('dependencies', list, None),
    ('description', str, None),
    ('install_time', (int, float), None),
    ('libraries', list, None),
    ('platforms', (list, str), ['*']),
    ('sublime_text', str, '*'),
    ('upgrade_time', (int, float), None),
    ('url', str, None),
    ('version', str, None),
)


def _library_version(version):
    """
    Libraries are versioned according to PEP440. Some use SemVer pre-release tags,
    which only ``PackageVersion`` understands. It must not be used for all of them,
    as it treats date based versions differently.
    """

    try:
        return pep440.PEP440Version(version)
    except pep440.PEP440InvalidVersionError:
        return PackageVersion(version)


def _installed_library_version(installed_library):
    """
    :param installed_library:
        A library.InstalledLibrary object

    :return:
        Its version or ``None``, if unknown, which causes it to be re-installed
    """

    return parse_version(installed_library.dist_info.read_metadata().get('version'), _library_version)


def _is_newer_library_release(release, installed_version):
    return installed_version is None or _library_version(release['version']) > installed_version


def _fail_on_error(method):
    """
    Let only the affected package or library fail, if installing it raises an
    unexpected error, e.g. due to broken files, instead of the whole batch.
    """

    @functools.wraps(method)
    def wrapper(self, item, *args, **kwargs):
        try:
            return method(self, item, *args, **kwargs)
        except Exception:
            console_write(
                '''
                Failed to install "%s":
                %s
                ''',
                (getattr(item, 'name', item), traceback.format_exc())
            )
            return False

    return wrapper


class PackageManager:

    """
    Allows downloading, creating, installing, upgrading, and deleting packages

    Delegates metadata retrieval to the CHANNEL_PROVIDERS classes.
    Uses VcsUpgrader-based classes for handling git and hg repositories in the
    Packages folder. Downloader classes are utilized to fetch contents of URLs.

    Also handles displaying package messaging, and sending usage information to
    the usage server.
    """

    lock = RLock()

    release_policy = ReleaseAgePolicy()
    """Restricts which releases are used to update packages and libraries"""

    # Generous limits of archives, to not exhaust memory or disk space
    max_download_size = MAX_DOWNLOAD_SIZE
    max_extracted_size = 2 * 1024 * 1024 * 1024
    max_file_count = 100000

    def __init__(self):
        """
        Constructs a new instance.
        """

        self.session_time = datetime.datetime.now()

        self.settings = {}
        settings = sublime.load_settings(pc_settings_filename())
        setting_names = [
            'auto_migrate',
            'auto_upgrade',
            'auto_upgrade_frequency',
            'auto_upgrade_ignore',
            'auto_upgrade_min_age',
            'cache_length',
            'channels',
            'debug',
            'dirs_to_ignore',
            'downloader_precedence',
            'files_to_ignore',
            'files_to_include',
            'git_binary',
            'git_update_command',
            'hg_binary',
            'hg_update_command',
            'http_basic_auth',
            'http_cache',
            'http_cache_length',
            'http_proxy',
            'https_proxy',
            'ignore_vcs_packages',
            'install_missing',
            'install_prereleases',
            'max_backup_age',
            'package_destination',
            'package_name_map',
            'package_profiles',
            'print_messages',
            'proxy_password',
            'proxy_username',
            'remove_orphaned',
            'remove_orphaned_environments',
            'repositories',
            'submit_url',
            'submit_usage',
            'submit_usage_url',
            'timeout',
            'unverified_http_downloads',
            'user_agent'
        ]
        for setting in setting_names:
            value = settings.get(setting)
            if value is not None:
                self.settings[setting] = value

        # https_proxy will inherit from http_proxy unless it is set to a
        # string value or false
        no_https_proxy = self.settings.get('https_proxy') in ["", None]
        if no_https_proxy and self.settings.get('http_proxy'):
            self.settings['https_proxy'] = self.settings.get('http_proxy')
        if self.settings.get('https_proxy') is False:
            self.settings['https_proxy'] = ''

        # Fetch least required information from code hosters to save some time
        # and fetch more packages/libraries before hitting rate limits.
        self.settings['min_api_calls'] = True
        self.settings['max_releases'] = 1

        self.registry = PackageRegistry(self.settings)
        # errors, which occurred downloading packages or libraries
        self.download_failures = Failures()

        # Use the cache to see if settings have changed since the last
        # time the package manager was created, and clearing any cached
        # values if they have.
        previous_settings = get_cache('filtered_settings', {})

        # Reduce the settings down to exclude channel info since that will
        # make the settings always different
        filtered_settings = self.settings.copy()
        for key in ('cache', 'package_name_map'):
            if key in filtered_settings:
                del filtered_settings[key]

        if filtered_settings != previous_settings:
            if previous_settings:
                console_write(
                    '''
                    Settings change detected, clearing cache
                    '''
                )
                clear_cache()
            set_cache('filtered_settings', filtered_settings)

    @contextlib.contextmanager
    def restrict_releases(self, policy):
        """
        Temporarily apply a ``ReleaseAgePolicy`` to all updates
        """

        previous = self.release_policy
        self.release_policy = policy
        try:
            yield
        finally:
            self.release_policy = previous

    def get_package_update(self, package_name):
        """
        The registry record to update an installed package with

        :param package_name:
            The name of the installed package

        :return:
            A package record providing releases permitted by ``release_policy``
            or ``None``
        """

        package = self.registry.get_package(package_name)
        if package is None:
            return None
        return self.release_policy.restrict(package)

    def get_metadata(self, package_name):
        """
        Returns the package metadata for an installed package

        :param package_name:
            The name of the package

        :return:
            A dict with the keys:
                version
                url
                description
            or an empty dict on error
        """

        metadata_json = read_package_file(package_name, 'package-metadata.json')
        if metadata_json:
            try:
                metadata = json.loads(metadata_json)
                if isinstance(metadata, dict):
                    # badly typed values must not break operations on all packages
                    for key, types, replacement in METADATA_TYPES:
                        if key in metadata and not isinstance(metadata[key], types):
                            if replacement is None:
                                del metadata[key]
                            else:
                                metadata[key] = replacement
                    return metadata
            except (ValueError):
                pass

            console_write(
                '''
                Failed to parse package metadata for "%s"
                ''',
                package_name
            )

        return {}

    def get_libraries(self, package_name):
        """
        Returns a list of libraries for the specified package on the
        current machine

        :param package_name:
            The name of the package

        :return:
            A set of library.Library() objects
        """

        python_version = self.get_python_version(package_name)

        names = None

        lib_info_json = read_package_file(package_name, 'dependencies.json')
        if lib_info_json:
            try:
                selected = self.select_libraries(json.loads(lib_info_json))
                if not isinstance(selected, list):
                    raise ValueError('not a list of libraries')
                names = selected
            except (AttributeError, TypeError, ValueError):
                console_write(
                    '''
                    Failed to parse the dependencies.json for "%s"
                    ''',
                    package_name
                )

        if names is None:
            metadata = self.get_metadata(package_name)
            # "dependencies" key is for backwards compatibility
            names = metadata.get('libraries', metadata.get('dependencies', []))

        if not names:
            return set()

        names = [name for name in names if isinstance(name, str)]
        return set(library.names_to_libraries(names, python_version))

    def get_python_version(self, package_name):
        """
        Returns the version of python a package runs under

        :param package_name:
            The name of the package

        :return:
            A unicode string of "3.3" or "3.8"
        """
        supported_python_versions = sys_path.python_versions()

        # package runs on latest available python version
        if len(supported_python_versions) == 1 or package_name.lower() == "user":
            return supported_python_versions[-1]

        python_version = read_package_file(package_name, ".python-version")
        if python_version:
            python_version = python_version.strip()
            # if requested version is supported, use it
            if python_version in supported_python_versions:
                return python_version

            # otherwise, use latest python version
            return supported_python_versions[-1]

        # package runs on earliest available python
        return supported_python_versions[0]

    def get_version(self, package_name):
        """
        Determines the current version for a package

        :param package_name:
            The package name
        """

        version = self.get_metadata(package_name).get('version')

        if version:
            return version

        upgrader = self.instantiate_upgrader(package_name)
        if upgrader:
            version = upgrader.latest_commit()
            if version:
                return '{} commit {}'.format(upgrader.cli_name, version)

        return 'unknown version'

    def is_compatible(self, package_name):
        """
        Detects if a package is compatible with the current Sublime Text install

        :param package_name:
            A package's name string to check for compatibility

        :return:
            If the package is compatible
        """

        metadata = self.get_metadata(package_name)
        if not metadata:
            # unmanaged or unable to parse meta data
            # can't say something about compatibility, assume the best
            return True

        sublime_text = metadata.get('sublime_text')
        platforms = metadata.get('platforms', [])

        # This indicates the metadata is old, so we assume a match
        if not sublime_text and not platforms:
            return True

        return is_compatible_platform(platforms) and is_compatible_version(sublime_text)

    def is_managed(self, package_name):
        """
        Check if package is managed by Package Control.

        :param package_name:
            A package's name string to check for compatibility

        :return:
            ``True`` If the package is managed, ``False`` otherwise.
        """

        return package_file_exists(package_name, 'package-metadata.json')

    def _is_git_package(self, package_name):
        """
        :param package_name:
            The package name

        :return:
            If the package is installed via git
        """

        git_dir = os.path.join(get_package_dir(package_name), '.git')
        return os.path.isdir(git_dir) or os.path.isfile(git_dir)

    def _is_hg_package(self, package_name):
        """
        :param package_name:
            The package name

        :return:
            If the package is installed via hg
        """

        hg_dir = os.path.join(get_package_dir(package_name), '.hg')
        return os.path.isdir(hg_dir)

    def is_vcs_package(self, package_name):
        """
        If the package is installed via git or hg

        :param package_name:
            The package to check

        :return:
            bool
        """

        return self._is_git_package(package_name) or self._is_hg_package(package_name)

    def instantiate_upgrader(self, package_name):
        """
        Creates an HgUpgrader or GitUpgrader object to run operations on a VCS-
        based package

        :param package_name:
            The name of the package

        :return:
            GitUpgrader, HgUpgrader or None
        """

        if self._is_git_package(package_name):
            return GitUpgrader(
                self.settings['git_binary'],
                self.settings['git_update_command'],
                get_package_dir(package_name),
                self.settings['cache_length'],
                self.settings['debug']
            )

        if self._is_hg_package(package_name):
            return HgUpgrader(
                self.settings['hg_binary'],
                self.settings['hg_update_command'],
                get_package_dir(package_name),
                self.settings['cache_length'],
                self.settings['debug']
            )

        return None

    def select_libraries(self, library_info):
        """
        Takes the a dict from a dependencies.json file and returns the
        library names that are applicable to the current machine

        :param library_info:
            A dict from a dependencies.json file

        :return:
            A list of library names
        """

        platforms = list(library_info.keys())
        platform_selector = get_compatible_platform(platforms)
        if platform_selector:
            platform_library = library_info[platform_selector]

            # Sorting reverse will give us >, < then *
            versions = sorted(platform_library.keys(), reverse=True)
            for version_selector in versions:
                if is_compatible_version(version_selector):
                    return platform_library[version_selector]

        # If there were no matches in the info, but there also weren't any
        # errors, then it just means there are not libraries for this machine
        return []

    # The following methods are not used by Package Control itself, but are kept
    # for other packages, which rely on the API of Package Control 4.2.

    def get_mapped_name(self, package_name):
        """:return: The name of the package after passing through mapping rules"""

        return self.settings.get('package_name_map', {}).get(package_name, package_name)

    def select_releases(self, package_name, releases):
        """
        Returns all releases in the list of releases that are compatible with
        the current platform and version of Sublime Text

        :param package_name:
            The name of the package

        :param releases:
            A list of release dicts

        :return:
            A list of release dicts
        """

        install_prereleases = self.settings.get('install_prereleases')
        allow_prereleases = (
            install_prereleases is True
            or isinstance(install_prereleases, list) and package_name in install_prereleases
        )

        return [
            release for release in releases
            if is_compatible_platform(release['platforms'])
            and is_compatible_version(release['sublime_text'])
            and (allow_prereleases or PackageVersion(release['version']).is_final)
        ]

    def get_failures(self):
        """
        :return:
            A ``Failures`` object with all errors, which occurred fetching
            information or downloading packages and libraries
        """

        return self.registry.failures.merged(self.download_failures)

    def list_repositories(self):
        """
        Returns a master list of all repositories pulled from all sources

        These repositories come from the channels specified in the
        "channels" setting, plus any repositories listed in the
        "repositories" setting.

        :return:
            A list of all available repositories
        """

        return self.registry.get_repositories()

    def fetch_available(self):
        """
        Fetch available packages and libraries from available sources, if not done yet
        """

        self.registry.ensure_fetched()

    def list_available_libraries(self):
        """
        Returns a master list of every available library from all sources that
        are compatible with this platform and version of Sublime Text

        :return:
            A dict of normalized library names and their records
        """

        self.registry.ensure_fetched()
        return dict(self.registry.libraries)

    def list_available_packages(self):
        """
        Returns a master list of every available package from all sources

        :return:
            A dict of package names and their records
        """

        self.registry.ensure_fetched()
        return dict(self.registry.packages)

    def list_libraries(self):
        """
        :return:
            A list of library.Library() objects for all installed libraries
        """

        return library.list_all()

    def list_packages(self, ignored_packages=None, unpacked_only=False, include_hidden=False):
        """
        List installed packages on the machine

        :param ignored_packages:
            A list of packages to ignore in returned result.
            The default value ``None`` or an empty list disables filtering.

        :param unpacked_only:
            Only list packages that are not inside of .sublime-package files

        :param include_hidden:
            If True, also return hidden packages

        :return:
            A set of all installed or overridden default package names
        """

        packages = set(list_sublime_package_dirs(sys_path.packages_path(), include_hidden))
        if unpacked_only is False:
            packages |= set(list_sublime_package_files(sys_path.installed_packages_path(), include_hidden))
        if ignored_packages:
            packages -= ignored_packages
        packages -= {'User'}
        return packages

    def list_default_packages(self):
        """
        Lists all built-in packages shipped with ST

        Packages can be packed as *.sublime-package or being extracted.

        :return:
            A set of default package names
        """

        default_packages_path = sys_path.default_packages_path()
        packages = set(list_sublime_package_dirs(default_packages_path, True))
        packages |= set(list_sublime_package_files(default_packages_path, True))
        packages -= {'User'}
        return packages

    def list_all_packages(self, include_hidden=False):
        """
        Lists all packages on the machine

        :param include_hidden:
            If True, also return hidden packages

        :return:
            A set of all package names, including default packages
        """

        return self.list_packages(include_hidden=include_hidden) | self.list_default_packages()

    def predefined_packages(self):
        """
        Return a set of predefined package names from registry.

        This method merges values of ``installed_packages`` settings from all
        Package Control.sublime-settings files found in any but the ``User`` package.

        It enables 3rd-party packages to ship predefined lists of packages to maintain
        available by Package Control via their own Package Control.sublime-settings.

        :returns:
            A set of ``installed_packages``.
        """

        merged = set()

        for file_name in sublime.find_resources('Package Control.sublime-settings'):
            if file_name.startswith('Packages/User/'):
                continue

            try:
                content = sublime.decode_value(sublime.load_resource(file_name))
                package_namess = content.get('installed_packages')
                if isinstance(package_namess, list):
                    merged |= set(package_namess)

            except (AttributeError, FileNotFoundError, ValueError) as e:
                console_write('Unable to load "%s": %s', (file_name, e))

        return merged

    def installed_packages(self):
        """
        Return a set of installed package names from registry.

        :returns:
            A set of ``installed_packages``.
        """

        with PackageManager.lock:
            settings = sublime.load_settings(pc_settings_filename())
            return (
                self.predefined_packages() |
                load_list_setting(settings, 'installed_packages')
            )

    def update_installed_packages(self, add=None, remove=None, persist=True):
        """
        Add and/or remove packages to installed package registry.

        :param add:
            A list/tuple/set of or a unicode string with the packages
            to add to the list of installed packages.

        :param remove:
            A list/tuple/set of or a unicode string with the packages
            to remove from the list of installed packages.

        :param persist:
            Save changed settings to disk.

        :returns:
            ``True`` if list of installed packages was updated
            ``False`` if list of installed packages was already up-to-date
        """

        with PackageManager.lock:
            file_name = pc_settings_filename()
            settings = sublime.load_settings(file_name)
            names_at_start = load_list_setting(settings, 'installed_packages')
            names = names_at_start.copy()

            if add:
                if isinstance(add, str):
                    add = {add}
                elif isinstance(add, (list, tuple)):
                    add = set(add)
                names |= add

            if remove:
                if isinstance(remove, str):
                    remove = {remove}
                elif isinstance(remove, (list, tuple)):
                    remove = set(remove)
                names -= remove

            names -= self.predefined_packages()

            result = names != names_at_start
            if result:
                settings.set('installed_packages', sorted(names, key=lambda s: s.lower()))
                if persist:
                    sublime.save_settings(file_name)

            return result

    def find_required_libraries(self):
        """
        Find all of the libraries required by the installed packages,
        ignoring the specified package.

        :return:
            A set of library.Library() objects for the libraries required by
            the installed packages
        """

        output = set()
        for package in self.list_packages(include_hidden=True):
            output |= self.get_libraries(package)

        output |= self.get_libraries('User')
        return output

    def find_missing_libraries(self, required_libraries=None):
        """
        Find missing libraries.

        :param required_libraries:
            All required libraries, for speed-up purposes.

        :return:
            A set of library.Library() objects for missing libraries
        """

        installed_libraries = self.list_libraries()
        if required_libraries is None:
            required_libraries = self.find_required_libraries()
        return library.difference(required_libraries, installed_libraries)

    def find_orphaned_libraries(self, required_libraries=None):
        """
        Find orphaned libraries.

        :param required_libraries:
            All required libraries, for speed-up purposes.

        :return:
            A set of library.Library() objects for no longer needed libraries
        """

        installed_libraries = self.list_libraries()
        if required_libraries is None:
            required_libraries = self.find_required_libraries()

        return {lib for lib in library.difference(installed_libraries, required_libraries) if lib.is_managed()}

    def _download_zip_file(self, name, url, sha256=None):
        try:
            if not sha256 and not is_download_allowed(url, self.settings):
                console_write(
                    '''
                    Rejected download for "%s", because "%s" is not encrypted and
                    the release does not provide a "sha256" checksum. To download it
                    nevertheless, add the domain to the "unverified_http_downloads"
                    setting.
                    ''',
                    (name, url)
                )
                return False

            content = http_get(url, self.settings, '')
            if sha256:
                content_hash = hashlib.sha256(content).hexdigest()
                if content_hash.lower() != sha256.lower():
                    console_write('Rejected download for "%s" due to checksum mismatch!', name)
                    return False

            if len(content) > self.max_download_size:
                console_write('Rejected download for "%s" as it is too large!', name)
                return False

            package_zip = zipfile.ZipFile(BytesIO(content))

            # Note: `zipfile` never extracts more than the declared size of a file
            files = package_zip.infolist()
            if (
                len(files) > self.max_file_count
                or sum(info.file_size for info in files) > self.max_extracted_size
            ):
                console_write('Rejected download for "%s" as its content is too large!', name)
                return False

            # Verify all files in advance, as an error while extracting them would
            # leave an incomplete package, after the installed one has been removed.
            # Note: `testzip()` checks only the last one of files with the same name.
            for info in package_zip.infolist():
                with package_zip.open(info) as fobj:
                    while fobj.read(1 << 20):
                        pass

            return package_zip

        except DownloaderException as e:
            self.download_failures[url] = e
            console_write(
                '''
                Unable to download "%s": %s
                ''',
                (name, e)
            )
            return False

        except Exception as e:
            # Note: Depending on compression, `zipfile` raises various exceptions.
            console_write(
                '''
                Failed to unzip the file for "%s": %s
                ''',
                (name, e)
            )
            return False

    def _common_folder(self, name, zf):
        """
        If all files in a zip file are contained in a single folder

        Empty and "." path components are removed from file names, so all of them
        start with the returned folder name.

        :param name:
            The name of the package or library

        :param zf:
            The zipfile instance

        :return:
            False if an error occurred, or a unicode string of the common
            folder name. If no common folder, a blank string is returned. If
            a folder name is returned, it will end in "/".
        """

        sep = '/'
        curdir = '.'

        split_paths = []

        for info in zf.infolist():
            path = info.filename

            if not path:
                continue

            split_path = [c for c in path.split(sep) if c and c != curdir]

            # Directory entries aren't extracted, but tell which folder contains
            # everything, even if it is a single file or folder only.
            if path.endswith("/"):
                # the root of the archive, e.g. "./", doesn't restrict it
                if split_path:
                    split_paths.append(split_path)
                continue

            # Make sure there are no paths that look like security vulnerabilities
            try:
                sys_path.split_path(path)
            except ValueError:
                console_write(
                    '''
                    The archive for "%s" contains files that may traverse outside
                    of package root and cannot be safely installed, aborting
                    ''',
                    name
                )
                return False

            # only folders can be a common folder, not the file itself
            split_paths.append(split_path[:-1])

            # Note: `zipfile` uses `ZipInfo.orig_filename` to verify the archive
            info.filename = sep.join(split_path)
            zf.NameToInfo[info.filename] = info

        # An archive containing a single file or folder only is not stripped
        if len(split_paths) < 2:
            return ''

        s1 = min(split_paths)
        s2 = max(split_paths)
        common = s1
        for i, c in enumerate(s1):
            if c != s2[i]:
                common = s1[:i]
                break

        return sep.join(common) + sep if common else ''

    def _has_conflicting_files(self, name, zf, additional_files=()):
        """
        Whether extraction of an archive would fail, as it contains a path, which
        needs to be a file and a folder at the same time

        :param name:
            The name of the package or library

        :param zf:
            The zipfile instance, whose file names are normalized by ``_common_folder()``

        :param additional_files:
            A list of files, which are written after extraction

        :return:
            A bool
        """

        paths = [path for path in zf.namelist() if not path.endswith('/')]
        paths.extend(additional_files)
        if sublime.platform() in ('windows', 'osx'):
            paths = [path.lower() for path in paths]

        # all files within a folder directly follow the folder itself
        paths = sorted(path.split('/') for path in paths)
        for path, other in zip(paths, paths[1:]):
            if len(other) > len(path) and other[:len(path)] == path:
                console_write(
                    '''
                    The archive for "%s" contains "%s" as file and folder, aborting
                    ''',
                    (name, '/'.join(path))
                )
                return True

        return False

    def _extract_zip(self, name, zf, src_dir, dest_dir, exclude=[]):
        """
        Extracts a zip to a folder

        :param name:
            A unicode string of the package or library name

        :param zf:
            A zipfile instance to extract

        :param src_dir:
            A unicode string of the source directory to extract.
            If empty, all members are extracted.

        :param dest_dir:
            A unicode string of the destination directory

        :param exclude:
            Files not to extract.

        :return:
            ``True``, if all files were extracted, ``False`` otherwise.
        """

        is_win = os.name == 'nt'

        # Here we don't use .extractall() since it was having issues on OS X
        for info in zf.infolist():
            source = info.filename

            if not source or source.endswith("/"):
                continue

            if source in exclude or is_vcs_path(source[len(src_dir):]):
                continue

            if is_win and any(c in source for c in ':*?"<>|'):
                console_write(
                    '''
                    Skipping file "%s" from archive for "%s" due to an invalid filename
                    ''',
                    (source, name)
                )
                continue

            # If there was only a single directory in the package, we remove
            # that folder name from the paths as we extract entries
            dest = os.path.join(dest_dir, os.path.normpath(source[len(src_dir):]))

            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(info) as fsrc, open(dest, 'wb') as fdst:
                    shutil.copyfileobj(fsrc, fdst)

                # Restore executable permissions
                if (info.create_system == ZIP_UNIX_SYSTEM
                        and (info.external_attr >> 16) & S_IXUSR):
                    os.chmod(dest, os.stat(dest).st_mode | S_IXUSR)

            except OSError as e:
                console_write(
                    '''
                    Unable to extract file "%s" from archive for "%s": %s
                    ''',
                    (source, name, e)
                )
                return False

        return True

    def _library_releases(self, lib):
        """
        :param lib:
            A library.Library object

        :return:
            A list of all releases of a library, which are compatible with its
            python version, the latest one first.
        """

        available_library = self.registry.get_library(lib.dist_name)
        if not available_library:
            return []

        return [r for r in available_library['releases'] if lib.python_version in r['python_versions']]

    def find_library_updates(self, required_libraries=None):
        """
        Find installed libraries, ``install_library()`` would upgrade.

        Nothing is modified.

        :param required_libraries:
            All required libraries, for speed-up purposes.

        :return:
            A set of library.Library() objects for outdated libraries
        """

        if required_libraries is None:
            required_libraries = self.find_required_libraries()
        missing_libraries = self.find_missing_libraries(required_libraries=required_libraries)

        updates = set()
        for lib in required_libraries - missing_libraries:
            try:
                installed_library = library.find_installed(lib)
                if not installed_library or not installed_library.is_managed():
                    continue

                release = self.release_policy.newest_mature(self._library_releases(lib))
                if release and _is_newer_library_release(release, _installed_library_version(installed_library)):
                    updates.add(lib)

            except Exception:
                console_write(
                    '''
                    Failed to search updates for library "%s":
                    %s
                    ''',
                    (lib.name, traceback.format_exc())
                )

        return updates

    def install_libraries(self, libraries, fail_early=True):
        """
        Ensures a list of libraries are installed and up-to-date

        :param libraries:
            A list of library.Library() objects

        :param fail_early:
            Whether to abort installation if a library installation fails.

        :return:
            A boolean indicating if the libraries are properly installed
        """

        error = False
        for lib in sorted(libraries):
            if not self.install_library(lib):
                if fail_early:
                    return False
                error = True

        return not error

    @_fail_on_error
    def install_library(self, lib):
        """
        Install a library

        :param lib:
            The library.Library object to install

        :returns:
            True, if the library is successfully installed or upgraded
            False, if library could not be installed
        """

        debug = self.settings.get('debug')

        # the name may be requested by a package and is used to create folders
        if not is_valid_file_name(lib.name):
            console_write('The library "%s" can not be installed, as its name is invalid', lib.name)
            return False

        installed_version = None
        installed_library = library.find_installed(lib)
        if installed_library:
            installed_version = _installed_library_version(installed_library)

        is_upgrade = installed_library is not None
        if is_upgrade and not installed_library.is_managed():
            if debug:
                console_write(
                    'The library "%s" for Python %s was not installed by Package Control; leaving alone',
                    (lib.name, lib.python_version)
                )
            return True

        release = None
        available_version = None

        candidates = self._library_releases(lib)
        if candidates:
            # first found one is latest available
            release = candidates[0]
            available_version = _library_version(release['version'])

        if available_version is None:
            is_unavailable = lib.name in self.registry.unavailable_libraries
            if is_upgrade and is_unavailable:
                message = '''
                    The library "%s" is installed, but not available for Python %s
                    on this platform, or for this version of Sublime Text; leaving alone
                    '''
            elif is_upgrade:
                message = '''
                    The library "%s" is installed, but not available for Python %s; leaving alone
                    '''
            elif is_unavailable:
                message = '''
                    The library "%s" is not available for Python %s on this platform,
                    or this version of Sublime Text
                    '''
            else:
                message = 'The library "%s" is not available for Python %s'

            console_write(message, (lib.name, lib.python_version))
            return False

        if not _is_newer_library_release(release, installed_version):
            if debug:
                console_write(
                    'The library "%s" for Python %s is installed and up to date',
                    (lib.name, lib.python_version)
                )
            return True

        if is_upgrade:
            release = self.release_policy.newest_mature(candidates)
            if release is None or not _is_newer_library_release(release, installed_version):
                console_write(
                    'Holding back update of library "%s" for Python %s, until it is old enough',
                    (lib.name, lib.python_version)
                )
                return True
            available_version = _library_version(release['version'])

        lib_path = sys_path.lib_paths()[lib.python_version]
        tmp_dir = sys_path.longpath(tempfile.mkdtemp(''))
        tmp_library_dir = os.path.join(tmp_dir, lib.name)

        # This is refers to the zipfile later on, so we define it here so we can
        # close the zip file if set during the finally clause
        library_zip = None

        try:
            library_zip = self._download_zip_file(lib.name, release['url'], release.get("sha256"))
            if library_zip is False:
                return False

            common_folder = self._common_folder(lib.name, library_zip)
            if common_folder is False:
                return False

            if self._has_conflicting_files(lib.name, library_zip):
                return False

            if not self._extract_zip(lib.name, library_zip, common_folder, tmp_library_dir):
                return False

            # search '<name>-<version>.dist-info/RECORD' directory in archive
            # be permissive with version part as it may have a different format as `available_version`
            new_did_name = None
            pattern = re.compile('({})/RECORD'.format(library.dist_info_pattern(lib.dist_name)), re.IGNORECASE)
            for i in library_zip.infolist():
                match = pattern.match(i.filename)
                if match:
                    new_did_name = match.group(1)
                    break

            if new_did_name:
                temp_did = library.distinfo.DistInfoDir(tmp_library_dir, new_did_name)
                # they haven't been extracted
                temp_did.remove_from_record(is_vcs_path)
                _, modified_ris = temp_did.verify_files()
                modified_paths = {mri.absolute_path for mri in modified_ris}
                if modified_paths:
                    console_write(
                        '''
                        Unable to %s library "%s" for Python %s because files in the archive have been modified:
                          %s
                        ''',
                        (
                            'upgrade' if is_upgrade else 'install',
                            lib.name,
                            lib.python_version,
                            '\n  '.join(sorted(map(sys_path.shortpath, modified_paths), key=lambda s: s.lower()))
                        )
                    )
                    return False

                temp_did.write_installer()
                temp_did.add_installer_to_record()

                try:
                    temp_did.verify_python_version(lib.python_version)
                except OSError as e:
                    console_write(e)
                    return False

            else:
                available_library = self.registry.get_library(lib.dist_name)
                try:
                    temp_did = library.convert_dependency(
                        tmp_library_dir,
                        lib.python_version,
                        lib.name,
                        available_version,
                        available_library.get('description'),
                        available_library.get('homepage')
                    )
                except ValueError as e:
                    console_write(
                        '''
                        Failed to install the library "%s" for Python %s: %s
                        ''',
                        (lib.name, lib.python_version, e)
                    )
                    return False

            # raises, if "RECORD" of the new version is broken, before removing the old one
            temp_did.top_level_paths()

            if is_upgrade:
                try:
                    library.remove(installed_library)
                except OSError as e:
                    console_write(
                        '''
                        Failed to upgrade the library "%s" for Python %s: %s
                        ''',
                        (lib.name, lib.python_version, e)
                    )
                    return False

            library.install(temp_did, lib_path)

            if is_upgrade:
                console_write(
                    'Upgraded library "%s" from %s to %s for Python %s',
                    (lib.name, installed_version or 'unknown version', available_version, lib.python_version))
            else:
                console_write(
                    'Installed library "%s" %s for Python %s',
                    (lib.name, available_version, lib.python_version))

            return True

        finally:
            # We need to make sure the zipfile is closed to
            # help prevent permissions errors on Windows
            if library_zip:
                library_zip.close()

            # Try to remove the tmp dir after a second to make sure
            # a virus scanner is holding a reference to the zipfile
            # after we close it.
            sublime.set_timeout(lambda: delete_directory(tmp_dir), 1000)

    def cleanup_libraries(self, required_libraries=None):
        """
        Remove all not needed libraries by the installed packages,
        ignoring the specified package.

        :param required_libraries:
            All required libraries, for speed-up purposes.

        :return:
            Boolean indicating the success of the removals.
        """

        orphaned_libraries = self.find_orphaned_libraries(required_libraries)

        error = False
        for lib in sorted(orphaned_libraries):
            if not self.remove_library(lib):
                error = True

        return not error

    def remove_library(self, lib):
        """
        Deletes a library

        :param lib:
            The library.InstalledLibrary() to delete

        :return:
            bool if the library was successfully deleted
        """

        try:
            library.remove(lib)

        except library.distinfo.DistInfoNotFoundError:
            console_write(
                '''
                The library specified, "%s" for Python %s, is not installed
                ''',
                (lib.name, lib.python_version)
            )
            return False

        except OSError:
            # THe way library.remove() works is that the .dist-info dir is
            # removed last. This means that any permissions errors will happen
            # before we remove the metadata, and thus we'll still think the
            # library is installed when ST restarts, and we can try removing
            # it again in the future.
            console_write(
                '''
                Failed to remove the library "%s" for Python %s -
                deferring until next start
                ''',
                (lib.name, lib.python_version)
            )
            return False

        else:
            console_write(
                '''
                Removed orphaned library "%s" for Python %s
                ''',
                (lib.name, lib.python_version)
            )
            return True

    @_fail_on_error
    def install_package(self, package_name, unattended=False):
        """
        Downloads and installs (or upgrades) a package

        Uses the self.registry.get_package() method to determine where to
        retrieve the package file from.

        The install process consists of:

        1. Finding the package
        2. Downloading the .sublime-package/.zip file
        3. Extracting the package file
        4. Showing install/upgrade messaging
        5. Submitting usage info
        6. Recording that the package is installed

        :param package_name:
            The package to download and install

        :param unattended:
            If ``True`` suppress message dialogs and don't focus "Package Control Messages".

        :return: bool if the package was successfully installed or None
                 if the package needs to be cleaned up on the next restart
                 and should not be re-enabled.
                 ``False`` is also returned, if pulling changes of a VCS package
                 failed, no matter whether an overridden package was upgraded.
        """

        if not sys_path.is_child_name(package_name):
            console_write('The package "%s" can not be installed, as its name is invalid', package_name)
            return False

        # Handle VCS packages first as those might not be registered
        # in one of the repositories or channels.
        vcs_result = True
        upgrader = self.instantiate_upgrader(package_name)
        if upgrader:
            # We explicitly don't support the "libraries" key when dealing
            # with packages installed via VCS
            to_ignore = self.settings.get('ignore_vcs_packages')
            if to_ignore is True:
                console_write(
                    '''
                    Skipping %s package "%s" since the setting
                    "ignore_vcs_packages" is set to true
                    ''',
                    (upgrader.cli_name, package_name)
                )
                return False

            if isinstance(to_ignore, list) and package_name in to_ignore:
                console_write(
                    '''
                    Skipping %s package "%s" since it is listed in the
                    "ignore_vcs_packages" setting
                    ''',
                    (upgrader.cli_name, package_name)
                )
                return False

            vcs_result = upgrader.run()

            # We are done here, if the package is an unmanaged VCS package.
            # Otherwise the package might just be an override. Its *.sublime-package
            # is upgraded even if pulling failed, as it may be incompatible or outdated.
            if not zip_file_exists(package_name, 'package-metadata.json'):
                console_write('Upgraded %s' if vcs_result else 'Failed to upgrade %s', package_name)
                return vcs_result

        # package is to be renamed during upgrade
        old_package_name = package_name
        old_metadata = self.get_metadata(old_package_name)
        old_version = old_metadata.get('version')
        is_upgrade = old_version is not None

        package = self.registry.get_package(package_name)
        if package is None:
            if package_name in self.registry.unavailable_packages:
                console_write(
                    '''
                    The package "%s" is either not available on this platform or for
                    this version of Sublime Text
                    ''',
                    package_name
                )
            else:
                console_write('The package "%s" is not available', package_name)

            return False

        if is_upgrade:
            package = self.get_package_update(package_name)
            if package is None:
                console_write('Holding back update of package "%s", until it is old enough', old_package_name)
                return False

        package_name = package["name"]
        if not is_valid_package_name(package_name):
            console_write(
                '''
                The package "%s" can not be installed, as its name is invalid or reserved
                ''',
                package_name
            )
            return False

        release = package['releases'][0]
        new_version = release['version']

        package_dir = get_package_dir(package_name)
        package_file = get_installed_package_path(package_name)

        package_zip = self._download_zip_file(package_name, release['url'], release.get("sha256"))
        if package_zip is False:
            return False

        common_folder = self._common_folder(package_name, package_zip)
        if common_folder is False:
            return False

        # By default, ST prefers .sublime-package files since this allows
        # overriding files in the Packages/{package_name}/ folder.
        #
        # Exceptions:
        # 1. `Packages/Default` must not be overridden completely,
        #    to prevent core functionality breaking.
        # 2. Package maintainer wants it being installed as unpacked folder
        #    by adding a .no-sublime-package ile
        unpack = package_name.lower() == 'default'
        if not unpack:
            try:
                package_zip.getinfo(common_folder + '.no-sublime-package')
                unpack = True
            except KeyError:
                unpack = False

        if unpack and self._has_conflicting_files(
            package_name,
            package_zip,
            [common_folder + 'package-metadata.json', common_folder + '.python-version']
        ):
            return False

        python_version = "3.3"
        have_python_version_file = False

        try:
            python_version_file = common_folder + '.python-version'
            python_version = package_zip.read(python_version_file).decode('utf-8', errors='replace').strip()
            have_python_version_file = True
        except KeyError:
            # no .python-version found in archive,
            # get best matching python version from upstream release data
            python_versions = release.get("python_versions")
            if python_versions:
                matched = set(python_versions) & set(sys_path.python_versions())
                if matched:
                    python_version_raw = str(max(map(pep440.PEP440Version, matched)))
                    if python_version_raw:
                        python_version = python_version_raw

        original_python_version = python_version

        # Try to read .python-version from existing unpacked package directory to respect local
        # opt-in to certain plugin_host and to install correct libraries.
        try:
            python_version_file = os.path.join(get_package_dir(old_package_name), '.python-version')
            with open(python_version_file, 'r', encoding='utf-8', errors='replace') as fobj:
                python_version_raw = fobj.read().strip()
                required_version = parse_version(python_version, pep440.PEP440Version)
                if python_version_raw in sys_path.python_versions() and (
                    unpack
                    or required_version is None
                    or pep440.PEP440Version(python_version_raw) > required_version
                ):
                    python_version = python_version_raw
        except FileNotFoundError:
            pass

        # Create and add package-metadata.json to downloaded package file.
        now = time.time()
        metadata = {
            "name": package_name,
            "version": new_version,
            "sublime_text": release['sublime_text'],
            "platforms": release['platforms'],
            "python_version": original_python_version,
            "url": package['homepage'],
            "issues": package['issues'],
            "author": package['author'],
            "description": package['description'],
            "labels": package['labels'],
            "libraries": release.get('libraries', []),
            "install_time": old_metadata.get("install_time", now),
            "release_time": release['date'],
        }
        if is_upgrade:
            metadata['upgrade_time'] = now

        # files to ignore from downloaded archives
        ignored_files = [
            common_folder + "__init__.py",
            common_folder + "__main__.py",
            # must not override the metadata created above
            common_folder + "package-metadata.json",
        ]

        new_package_file = package_file + '-tmp'
        # content of a ".python-version" file to add to an unpacked package
        added_python_version = None
        if python_version != '3.3' and not have_python_version_file:
            added_python_version = python_version

        try:
            # Write the new archive completely, before anything installed is touched.
            if not unpack:
                # write archive to disk as new zipfile, to ensure modified metadata is updated
                with zipfile.ZipFile(new_package_file, 'w', zipfile.ZIP_DEFLATED) as pkg:
                    if added_python_version:
                        pkg.writestr('.python-version', added_python_version)
                    pkg.writestr('package-metadata.json', json.dumps(metadata))
                    for zipinfo in package_zip.infolist():
                        path = zipinfo.filename
                        if (
                            path and not path.endswith("/") and path not in ignored_files
                            and not is_vcs_path(path[len(common_folder):])
                        ):
                            pkg.writestr(
                                zipinfo.filename[len(common_folder):],
                                package_zip.read(zipinfo),
                                zipfile.ZIP_STORED if zipinfo.file_size < 512 else None
                            )

            try:
                extra_pc_settings_json = package_zip.read(common_folder + 'Package Control.sublime-settings')
                extra_pc_settings = json.loads(extra_pc_settings_json.decode('utf-8'))
            except (KeyError):
                pass
            except (ValueError):
                console_write(
                    '''
                    Failed to parse the Package Control.sublime-settings for "%s"
                    ''',
                    package_name
                )
            else:
                wanted_packages = set(extra_pc_settings.get('installed_packages') or [])
                pc_settings = sublime.load_settings(pc_settings_filename())
                in_process_packages = load_list_setting(pc_settings, 'in_process_packages')
                additional_packages = wanted_packages - in_process_packages - self.installed_packages()
                if additional_packages:
                    console_write(
                        '''
                        Failed to install %s -
                        deferring until next start to install additional packages
                        ''',
                        package_name
                    )
                    return None

            if package_name != old_package_name:
                try:
                    renamed = self.rename_package(old_package_name, package_name)
                except OSError as e:
                    console_write(
                        '''
                        Unable to rename package "%s" to "%s": %s
                        ''',
                        (old_package_name, package_name, e)
                    )
                    renamed = False
                if not renamed:
                    return False
                self._record_rename(old_package_name, package_name)

            if unpack:
                # Make sure not to overwrite existing hidden packages or package overrides
                #
                # A hidden unpacked package is expected to have been created locally,
                # either manually by user or dynamically by a plugin.
                #
                # It may serve as:
                # a) override for a *.sublime-package file.
                # b) invisible helper package, which can't be enabled/disabled/removed
                #    by user via API/GUI (if no corresponding *.sublime-package file exists)
                if regular_file_exists(package_name, '.hidden-sublime-package'):
                    console_write(
                        '''
                        Failed to %s %s -
                        Overwriting existing hidden package not allowed.
                        ''',
                        ('upgrade' if is_upgrade else 'install', package_name)
                    )
                    return False

                # symlinked directories are only unlinked
                has_backup = os.path.isdir(package_dir) and not is_symlink(package_dir)

                backup_result = self.move_package_dir_to_backup(package_name)
                if backup_result is False:
                    return False

                # If the old package directory could not be removed completely, don't
                # mix the new version with its leftovers, but defer to next start.
                if backup_result is None:
                    # No need to handle symlink at this stage it was already removed
                    # and we are not working with symlink here any more.
                    clear_directory(package_dir)

                    # the new version is installed at next start, even if offline then
                    self._keep_archive(package_dir, package_zip, {
                        'common_folder': common_folder,
                        'ignored_files': ignored_files,
                        'metadata': metadata,
                        'python_version': added_python_version,
                    })

                    if is_upgrade:
                        self._defer_upgrade(old_package_name, package_name, old_metadata)

                    console_write(
                        '''
                        Failed to upgrade %s -
                        deferring until next start
                        ''',
                        package_name
                    )
                    return None

                installed = False
                try:
                    installed = self._unpack_package(
                        package_name, package_zip, common_folder, package_dir, ignored_files,
                        metadata, added_python_version
                    )

                finally:
                    # never leave an incomplete package behind
                    if not installed:
                        self._restore_package_dir(package_name, has_backup)

                if not installed:
                    return False

                # If we extracted directly into the Packages/{package_name}/
                # we probably need to remove an old Installed Packages/{package_name].sublime-package
                self._remove_replaced_archive(package_file)

            else:
                # If we already have a package-metadata.json file in
                # Packages/{package_name}/, but the package no longer contains
                # a .no-sublime-package file, then we want to clear the unpacked
                # dir and install as a .sublime-package file. Since we are only
                # clearing if a package-metadata.json file exists, we should never
                # accidentally delete user's customizations. However, we still
                # create a backup just in case.
                #
                # Note: move_package_dir_to_backup() already moves (and therefore removes)
                #       loosen package directory.
                if regular_file_exists(package_name, 'package-metadata.json'):
                    backup_result = self.move_package_dir_to_backup(package_name)
                    if backup_result is False:
                        return False
                    if backup_result is None:
                        # remove leftovers of the unpacked package on next start
                        create_empty_file(os.path.join(package_dir, 'package-control.cleanup'))

                # replace possibly existing <name>.sublime-package with <name>.sublime-package-tmp
                replaced = self._replace_package_file(new_package_file, package_file)
                if replaced is False:
                    return False

                if replaced is None:
                    # Must be listed, to not be removed as orphaned package at next start.
                    self.update_installed_packages(
                        add=package_name,
                        remove=old_package_name if package_name != old_package_name else None,
                        persist=False
                    )
                    console_write(
                        '''
                        Failed to %s %s -
                        deferring until next start
                        ''',
                        ('upgrade' if is_upgrade else 'install', package_name)
                    )
                    return None

        finally:
            # never leave an incomplete or obsolete archive behind
            self._discard_file(new_package_file)

        # a previously deferred upgrade is obsolete now
        self._discard_file(package_file + '-new')

        # Record the install in the settings file so that you can move
        # settings across computers and have the same packages installed
        self.update_installed_packages(
            add=package_name,
            remove=old_package_name if package_name != old_package_name else None,
            persist=False
        )

        self._report_installed(package_name, is_upgrade, old_version, new_version, unattended)

        return vcs_result

    def _unpack_package(self, package_name, package_zip, common_folder, package_dir, ignored_files,
                        metadata, python_version):
        """
        Extract an archive into a package directory and add the files describing it

        :param package_name:
            The name of the package

        :param package_zip:
            A zipfile instance to extract

        :param common_folder:
            The folder within the archive, which contains the package

        :param package_dir:
            The directory to extract to

        :param ignored_files:
            Names of files in the archive not to extract

        :param metadata:
            The content of "package-metadata.json"

        :param python_version:
            The content of ".python-version" to add or ``None``

        :return:
            ``True``, if all files were written
        """

        if not self._extract_zip(package_name, package_zip, common_folder, package_dir, ignored_files):
            return False

        package_metadata_file = os.path.join(package_dir, 'package-metadata.json')
        with open(package_metadata_file, 'w', encoding='utf-8') as fp:
            json.dump(metadata, fp)

        # Create .python-version file to opt-in to certain plugin_host.
        # It enables unmaintained packages/plugins to be opted-in to newer python version
        # via upstream release information or via local settings.
        if python_version:
            try:
                with open(os.path.join(package_dir, '.python-version'), 'x') as fobj:
                    fobj.write(python_version)
            except FileExistsError:
                pass

        return True

    def _keep_archive(self, package_dir, package_zip, info):
        """
        Mark a package directory to be reinstalled at next start and keep the archive
        to install in the marker file, so it needs not to be downloaded again

        :param package_dir:
            The directory of the package

        :param package_zip:
            The downloaded and verified zipfile instance

        :param info:
            A dict, which tells how to install the archive
        """

        reinstall_file = os.path.join(package_dir, 'package-control.reinstall')
        try:
            with open(reinstall_file, 'wb') as fobj:
                fobj.write(package_zip.fp.getvalue())
            with zipfile.ZipFile(reinstall_file, 'a') as pkg:
                pkg.writestr(DEFERRED_INFO, json.dumps(info))
        except OSError as e:
            console_write('Unable to keep the archive to reinstall in "%s": %s', (package_dir, e))
            # download it at next start instead
            create_empty_file(reinstall_file)

    @_fail_on_error
    def install_deferred_package(self, package_name):
        """
        Install a package from the archive, which was kept, as its directory couldn't
        be replaced. No network connection is required.

        :param package_name:
            The name of the package

        :return:
            ``True``, if the package was installed.
            ``False``, if that failed and is to be repeated at next start.
            ``None``, if no archive was kept, so the package is to be downloaded.
        """

        package_dir = get_package_dir(package_name)
        reinstall_file = os.path.join(package_dir, 'package-control.reinstall')
        with open(reinstall_file, 'rb') as fobj:
            content = fobj.read()

        try:
            package_zip = zipfile.ZipFile(BytesIO(content))
            info = json.loads(package_zip.read(DEFERRED_INFO).decode('utf-8'))
        except (KeyError, ValueError, zipfile.BadZipFile):
            return None

        old_version = self.get_metadata(package_name).get('version')

        # the archive is kept until everything succeeded, to be able to try again
        metadata_file = os.path.join(package_dir, 'package-metadata.json')
        if not clear_directory(package_dir, {os.path.normcase(reinstall_file), os.path.normcase(metadata_file)}):
            console_write(
                '''
                Unable to clear package directory "%s" for re-install.
                A restart of your computer may be required to unlock files.
                ''',
                package_name
            )
            return False

        if not self._unpack_package(
            package_name, package_zip, info['common_folder'], package_dir,
            info['ignored_files'] + [DEFERRED_INFO], info['metadata'], info['python_version']
        ):
            return False

        os.remove(reinstall_file)
        self._remove_replaced_archive(get_installed_package_path(package_name))
        self.update_installed_packages(add=package_name, persist=False)
        self._report_installed(
            package_name, old_version is not None, old_version, info['metadata']['version'], True
        )
        return True

    def _remove_replaced_archive(self, package_file):
        """
        Remove a *.sublime-package, which is replaced by an unpacked package

        :param package_file:
            The path of the archive, which doesn't need to exist
        """

        try:
            os.remove(package_file)
        except FileNotFoundError:
            pass
        except OSError as e:
            console_write(
                '''
                Unable to remove "%s" after upgrade to unpacked package: %s
                ''',
                (os.path.basename(package_file), e)
            )

    def _report_installed(self, package_name, is_upgrade, old_version, new_version, unattended):
        """
        Display messages and record usage of an installed or upgraded package
        """

        self.print_messages(package_name, is_upgrade, old_version, new_version, unattended)

        if is_upgrade:
            self.record_usage(
                {
                    'package': package_name,
                    'operation': 'upgrade',
                    'version': new_version,
                    'old_version': old_version
                }
            )
            console_write(
                'Upgraded package "%s" from %s to %s',
                (package_name, old_version, new_version)
            )

        else:
            self.record_usage(
                {
                    'package': package_name,
                    'operation': 'install',
                    'version': new_version
                }
            )
            console_write(
                'Installed package "%s" %s',
                (package_name, new_version)
            )

    def _replace_package_file(self, new_file, package_file):
        """
        Replace a *.sublime-package file

        If it is locked, the new one is kept as *.sublime-package-new, which
        ``PackageCleanup`` moves into place at next start.

        :param new_file:
            The path of the new archive

        :param package_file:
            The path of the archive to replace, which doesn't need to exist

        :return:
            ``True``, if the file was replaced.
            ``None``, if it is going to be replaced at next start.
            ``False``, if neither was possible.
        """

        old_file = package_file + '-old'
        self._discard_file(old_file)

        try:
            try:
                os.rename(package_file, old_file)
            except FileNotFoundError:
                # 1. new package installed
                # 2. loosen package replaced by sublime-package file
                pass

            os.rename(new_file, package_file)

        except OSError as e:
            console_write('Unable to replace "%s": %s', (package_file, e))
            try:
                # restore the installed version
                if os.path.exists(old_file) and not os.path.exists(package_file):
                    os.rename(old_file, package_file)
                os.replace(new_file, package_file + '-new')
            except OSError as e:
                console_write('Unable to defer replacing "%s": %s', (package_file, e))
                return False
            return None

        self._discard_file(old_file)
        return True

    def _discard_file(self, path):
        """
        Delete an obsolete file, if it exists

        Locked files are moved to trash, which is cleared at next start.

        :param path:
            The absolute path of the file
        """

        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            try:
                trash_dir = sys_path.trash_path()
                os.makedirs(trash_dir, exist_ok=True)
                name = hashlib.sha1((str(datetime.datetime.now()) + path).encode('utf-8')).hexdigest()
                os.rename(path, os.path.join(trash_dir, name))
            except OSError as e:
                console_write('Unable to remove "%s": %s', (path, e))

    def _record_rename(self, old_package_name, package_name):
        """
        Refer to a renamed package by its new name, even if upgrading it fails
        afterwards. Otherwise it was removed as orphaned package or turned into an
        unmanaged one at next start.

        :param old_package_name:
            The previous name of the package

        :param package_name:
            The new name of the package
        """

        if regular_file_exists(package_name, 'package-metadata.json'):
            metadata = self.get_metadata(package_name)
            if metadata:
                metadata['name'] = package_name
                metadata_file = os.path.join(get_package_dir(package_name), 'package-metadata.json')
                try:
                    with open(metadata_file, 'w', encoding='utf-8') as fp:
                        json.dump(metadata, fp)
                except OSError as e:
                    console_write('Unable to keep metadata of package "%s": %s', (package_name, e))

        self.update_installed_packages(add=package_name, remove=old_package_name)

    def _restore_package_dir(self, package_name, has_backup):
        """
        Remove an incompletely extracted package directory and move back the
        installed version, if there was one

        :param package_name:
            The name of the package

        :param has_backup:
            Whether a directory has been moved to backup before extracting
        """

        package_dir = get_package_dir(package_name)
        delete_directory(package_dir)
        if not has_backup:
            return

        backup_dir = self._package_backup_dir(package_name)
        try:
            try:
                os.rename(backup_dir, package_dir)
            except OSError:
                # the backup had to be copied, e.g. as "Packages" is on another file system
                shutil.copytree(backup_dir, package_dir)
        except OSError as e:
            console_write('Unable to restore package "%s" from "%s": %s', (package_name, backup_dir, e))

    def _defer_upgrade(self, old_package_name, package_name, old_metadata):
        """
        Keep information about the replaced version, so it is still handled as upgrade,
        when the package is reinstalled at next start.

        :param old_package_name:
            The name of the replaced package

        :param package_name:
            The name of the package to be reinstalled

        :param old_metadata:
            The metadata of the replaced package
        """

        # Requirements don't matter, as there are no files left, which could be incompatible.
        metadata = {k: v for k, v in old_metadata.items() if k not in ('platforms', 'sublime_text')}
        metadata['name'] = package_name
        metadata_file = os.path.join(get_package_dir(package_name), 'package-metadata.json')
        try:
            with open(metadata_file, 'w', encoding='utf-8') as fp:
                json.dump(metadata, fp)
        except OSError as e:
            console_write('Unable to keep metadata of package "%s": %s', (package_name, e))

        # The directory has already been renamed and must not be removed as orphaned package.
        if package_name != old_package_name:
            self.update_installed_packages(add=package_name, remove=old_package_name, persist=False)

    def rename_package(self, package_name, new_package_name):
        """
        Rename a package

        :param package_name:
            The package name
        :param new_package_name:
            The new package name

        :returns:
            ``True`` on success
            ``False`` if package can not be renamed
        """

        # User package needs to be checked as it exists in Data/Packages/
        if package_name.lower() == 'user' or new_package_name.lower() == 'user':
            console_write(
                '''
                The package "%s" can not be renamed
                ''',
                package_name
            )
            return False

        case_insensitive_fs = sublime.platform() in ('windows', 'osx')
        changing_case = case_insensitive_fs and package_name.lower() == new_package_name.lower()

        def do_rename(old, new):
            # Windows will not allow you to rename to the same name with
            # a different case, so we work around that with a temporary name
            if changing_case:
                temp_path = os.path.join(os.path.dirname(sublime.packages_path()), new + "-renaming")
                os.rename(old, temp_path)
                old = temp_path

            os.rename(old, new)

        package_file = get_installed_package_path(package_name)

        try:
            do_rename(package_file, get_installed_package_path(new_package_name))
        except FileNotFoundError:
            # package file does not exist, nothing to do
            pass
        except FileExistsError:
            # delete source file if destination already exists
            try:
                os.remove(package_file)
            except OSError as e:
                if self.settings.get('debug'):
                    console_write(
                        '''
                        Unable to remove package "%s" -
                        deferring until next start: %s
                        ''',
                        (package_name, e)
                    )

        package_dir = get_package_dir(package_name)

        try:
            do_rename(package_dir, get_package_dir(new_package_name))
        except FileNotFoundError:
            # package dir does not exist, nothing to do
            pass
        except OSError as e:
            # Note: Only Windows raises `FileExistsError`. Others report a not empty destination
            #       or a mismatch, if one of both is a symlink.
            if e.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR, errno.ENOTDIR):
                raise

            # delete source dir if destination already exists
            #
            # Note: move_package_dir_to_backup() already moves (and therefore removes)
            #       loosen package directory.
            backup_result = self.move_package_dir_to_backup(package_name)
            if backup_result is False:
                # The package file has been renamed already, so don't abort.
                console_write(
                    '''
                    Keeping the directory of package "%s", as it could not be backed up
                    ''',
                    package_name
                )
            elif backup_result is None:
                if self.settings.get('debug'):
                    console_write(
                        '''
                        Unable to remove directory for package "%s" -
                        deferring until next start
                        ''',
                        package_name
                    )
                create_empty_file(os.path.join(package_dir, 'package-control.cleanup'))

        # Remove optionally present cache if exists
        # ST will recreate cache for renamed packages, automatically
        delete_directory(get_package_cache_dir(package_name))
        delete_directory(get_package_module_cache_dir(package_name))

        return True

    def remove_package(self, package_name):
        """
        Deletes a package

        The deletion process consists of:

        1. Removing the package from the list of installed packages
        2. Deleting the directory (or marking it for deletion if deletion fails)
        3. Submitting usage info

        :param package_name:
            The package to delete

        :return:
            ``True`` if the package was successfully deleted
            ``False`` if the package doesn't exist or can not be deleted
            ``None`` if the package needs to be cleaned up on the next restart
            and should not be re-enabled
        """

        if not sys_path.is_child_name(package_name):
            console_write('The package "%s" can not be removed, as its name is invalid', package_name)
            return False

        was_listed = package_name in self.installed_packages()
        self.update_installed_packages(remove=package_name, persist=False)

        version = self.get_metadata(package_name).get('version')

        result = self.delete_package(package_name)
        if result is False:
            # keep packages, which could not be removed
            if was_listed and os.path.exists(get_package_dir(package_name)):
                self.update_installed_packages(add=package_name, persist=False)
        else:
            self.record_usage({
                'package': package_name,
                'operation': 'remove',
                'version': version
            })

            # Remove libraries that are no longer needed
            self.cleanup_libraries()

        return result

    def delete_package(self, package_name):
        """
        Delete package resources from filesystem.

        The method removes all package related files and directories without
        manipulating any metadata such as installed_packages or uploading usage data.

        :param package_name:
            The package to delete

        :return:
            ``True`` if the package was successfully deleted
            ``False`` if the package doesn't exist or can not be deleted
            ``None`` if the package needs to be cleaned up on the next restart
            and should not be re-enabled
        """

        # User package needs to be checked as it exists in Data/Packages/
        if package_name.lower() == 'user' or not sys_path.is_child_name(package_name):
            console_write(
                '''
                The package "%s" can not be removed
                ''',
                package_name
            )
            return False

        package_file = get_installed_package_path(package_name)
        package_dir = get_package_dir(package_name)

        can_delete_dir = os.path.exists(package_dir)

        # Back up the directory first, so nothing is removed, if that fails.
        #
        # Note: move_package_dir_to_backup() already moves (and therefore removes)
        #       loosen package directory.
        backup_result = True
        if can_delete_dir:
            backup_result = self.move_package_dir_to_backup(package_name)
            if backup_result is False:
                console_write('The package "%s" is not removed', package_name)
                return False

        # drop a deferred upgrade, which would restore the package at next start
        self._discard_file(package_file + '-new')

        can_delete_file = os.path.exists(package_file)

        if not can_delete_file and not can_delete_dir:
            console_write(
                '''
                The package "%s" is not installed
                ''',
                package_name
            )
            return False

        result = True

        if can_delete_file:
            try:
                os.remove(package_file)
            except OSError:
                try:
                    trash_path = sys_path.trash_path()
                    os.makedirs(trash_path, exist_ok=True)
                    # Try to move file to "Trash" directory.
                    # Required for e.g. Sublime Merge to unload the package and unlock the file.
                    # Note: Locked files on Windows OS can still be renamed.
                    trash_path = os.path.join(
                        trash_path,
                        hashlib.sha1(
                            (str(self.session_time) + package_file).encode('utf-8')
                        ).hexdigest().lower()
                    )
                    os.rename(package_file, trash_path)
                except OSError as e:
                    if self.settings.get('debug'):
                        console_write(
                            '''
                            Unable to remove package "%s" -
                            deferring until next start: %s
                            ''',
                            (package_name, e)
                        )
                    result = None

        if backup_result is None:
            if self.settings.get('debug'):
                console_write(
                    '''
                    Unable to remove directory for package "%s" -
                    deferring until next start
                    ''',
                    package_name
                )
            create_empty_file(os.path.join(package_dir, 'package-control.cleanup'))
            result = None

        # remove optionally present cache if exists
        delete_directory(get_package_cache_dir(package_name))
        delete_directory(get_package_module_cache_dir(package_name))

        message = 'Removed package "{}"'.format(package_name)
        if result is None:
            message += ' and scheduled clean up on next restart'
        console_write(message)

        return result

    def _package_backup_dir(self, package_name):
        """
        :return:
            The path a package directory is moved to as backup
        """

        return os.path.join(
            sys_path.data_path(), 'Backup', self.session_time.strftime('%Y%m%d%H%M%S'), package_name
        )

    def move_package_dir_to_backup(self, package_name):
        """
        Does a full backup of the Packages/{package}/ dir to Backup/

        :param package_name:
            The name of the package to back up

        :return:
            ``True``, if the package directory was moved to backup or does not exist.
            ``False``, if the backup failed and the package directory was left untouched.
            ``None``, if the backup succeeded, but the package directory could not be
            removed completely, e.g. due to locked files.
        """

        package_dir = get_package_dir(package_name)
        if not os.path.exists(package_dir):
            return True

        package_backup_dir = self._package_backup_dir(package_name)
        backup_dir = os.path.dirname(package_backup_dir)

        try:
            # Target directory is in genral not expected to exist, but remove
            # it just in case it does, to avoid os.rename() failing.
            delete_directory(package_backup_dir, ignore_errors=False)
        except FileNotFoundError:
            pass
        except OSError as e:
            console_write(
                '''
                Failed to backup the package directory for "%s": %s
                ''',
                (package_name, e)
            )
            return False

        if is_symlink(package_dir):
            # Symlinked packages are not backed up, just unlinked.
            if delete_directory(package_dir):
                return True
            console_write(
                '''
                Failed to remove symlinked package directory for "%s"
                ''',
                package_name
            )
            return False

        try:
            os.makedirs(backup_dir, exist_ok=True)
            os.rename(package_dir, package_backup_dir)
            return True
        except OSError:
            pass

        try:
            shutil.copytree(package_dir, package_backup_dir)
        except OSError as e:
            console_write(
                '''
                Failed to backup the package directory for "%s": %s
                ''',
                (package_name, e),
            )
            return False

        if delete_directory(package_dir):
            return True

        console_write(
            '''
            Backed up the package directory for "%s", but failed to remove it completely
            ''',
            package_name
        )
        return None

    def prune_backup_dir(self):
        """
        Remove all backups older than ``max_backup_age`` days.
        """

        age = max(0, self.settings.get('max_backup_age', 14))
        today = datetime.datetime.now().date()
        backup_dir = os.path.join(sys_path.data_path(), 'Backup')

        if not os.path.isdir(backup_dir):
            return

        for fname in os.listdir(backup_dir):
            package_backup_dir = os.path.join(backup_dir, fname)
            if not os.path.isdir(package_backup_dir):
                continue

            try:
                date = datetime.date(int(fname[:4]), int(fname[4:6]), int(fname[6:8]))
                if (today - date).days > age:
                    delete_directory(package_backup_dir)
            except ValueError:
                continue

    def print_messages(self, package_name, is_upgrade, old_version, new_version, unattended):
        """
        Prints out package install and upgrade messages

        The functionality provided by this allows package maintainers to
        show messages to the user when a package is installed, or when
        certain version upgrade occur.

        :param package_name:
            The name of the package the message is for

        :param is_upgrade:
            If the install was actually an upgrade

        :param old_version:
            The string version of the package before the upgrade occurred

        :param new_version:
            The new (string) version of the package

        :param unattended:
            If ``True`` don't focus "Package Control Messages".
        """

        if self.settings["print_messages"] == "disabled":
            return
        elif self.settings["print_messages"] == "background":
            unattended = True
        elif self.settings["print_messages"] == "foreground":
            unattended = False

        messages_json = read_package_file(package_name, 'messages.json', binary=True)
        if messages_json is False:
            return

        try:
            message_info = json.loads(messages_json.decode('utf-8'))
            if not isinstance(message_info, dict):
                raise ValueError('not an object')
        except (ValueError):
            console_write(
                '''
                Error parsing messages.json for %s
                ''',
                package_name
            )
            return

        def read_message(message_path):
            message = False
            if message_path and isinstance(message_path, str):
                # names must match exactly within archives
                message_path = posixpath.normpath(message_path.replace('\\', '/'))
                message = read_package_file(package_name, message_path, binary=True)
            if message is False:
                raise FileNotFoundError(message_path)
            message = message.decode('utf-8', errors='replace').replace('\r\n', '\n').replace('\r', '\n')
            return '\n  {}\n'.format(message.rstrip().replace('\n', '\n  '))

        output = ''
        if not is_upgrade:
            install_file = message_info.get('install')
            if install_file:
                try:
                    output += read_message(install_file)
                except (FileNotFoundError):
                    console_write(
                        '''
                        Error opening install message for %s from %s
                        ''',
                        (package_name, install_file)
                    )

        elif is_upgrade and parse_version(old_version) is not None:
            old_version_cmp = PackageVersion(old_version)
            new_version_cmp = PackageVersion(new_version)

            for version in version_sort(set(message_info) - {'install'}, reverse=True):
                version_cmp = PackageVersion(version)
                if version_cmp <= old_version_cmp:
                    break
                # If the package developer sets up release notes for future
                # versions, we don't want to show them for every release
                if version_cmp > new_version_cmp:
                    continue

                upgrade_file = message_info.get(version)

                try:
                    output += read_message(upgrade_file)
                except (FileNotFoundError):
                    console_write(
                        '''
                        Error opening %s message for %s from %s
                        ''',
                        (version, package_name, upgrade_file)
                    )

        if not output:
            return

        def print_message(package_name, output, unattended):
            """
            Prints a message in UI thread

            By running in UI thread, the active view keeps focused, when optionally creating
            or updating the Package Control Messages output view in background.

            :param package_name:
                The package name to print update message for.

            :param output:
                string to print

            :param unattended:
                If `True` the message view is created in background without stealing focus
                of active view.
            """
            output = "\n\n{}\n{}\n{}".format(package_name, '-' * len(package_name), output)

            window = None
            view = None
            view_name = 'Package Control Messages'

            for _window in sublime.windows():
                for _view in _window.views():
                    if _view.name() == view_name:
                        window = _window
                        view = _view
                        break

            if view is None:
                window = sublime.active_window()
                if not window:
                    window = sublime.windows()[0]

                active_view = window.active_view()

                view = window.new_file()
                window.set_view_index(view, 0, 0)

                if unattended and active_view:
                    window.focus_view(active_view)

                view.set_name(view_name)
                view.set_scratch(True)
                settings = view.settings()
                settings.set('auto_complete', False)
                settings.set('auto_indent', False)
                settings.set('gutter', False)
                settings.set('tab_width', 2)
                settings.set('word_wrap', True)

            # As 'package_control_message' command is not available during
            # Package Control upgrade, fallback to built-in commands to insert message
            if package_name == 'Package Control':
                output = "{}\n{}\n{}".format(view_name, '=' * len(view_name), output)
                view.run_command('move_to', {'to': 'eof'})
                view.run_command('move_to', {'to': 'bof', 'extend': True})
                view.set_read_only(False)
                view.run_command('insert', {'characters': output})
                view.set_read_only(True)
                view.run_command('move_to', {'to': 'bof'})
                return

            # append message to view without touching scroll position or selection
            view.run_command('package_control_message', {'message': output})

        sublime.set_timeout(partial(print_message, package_name, output, unattended))

    def record_usage(self, params):
        """
        Submits install, upgrade and delete actions to a usage server

        The usage information is currently displayed on the Package Control
        website at https://packagecontrol.io

        :param params:
            A dict of the information to submit
        """

        if not self.settings.get('submit_usage'):
            return

        # names of private or locally developed packages must not be sent
        if params['package'] != 'Package Control':
            try:
                if not self.registry.is_public_package(params['package']):
                    return
            except Exception as e:
                console_write('Not submitting usage information: %s', e)
                return

        params['package_control_version'] = __version__
        params['sublime_platform'] = sublime.platform()
        params['sublime_version'] = sublime.version()

        # packagecontrol.io
        url = self.settings.get('submit_url', '')
        if url:
            url += '?' + urlencode(params)

            try:
                result = http_get(url, self.settings, 'Error submitting usage information.')
                result = json.loads(result.decode('utf-8'))
                if result['result'] != 'success':
                    raise ValueError()
            except (DownloaderException) as e:
                console_write(e)
            except (KeyError, TypeError, ValueError):
                console_write(
                    '''
                    Error submitting usage information for %s
                    ''',
                    params['package']
                )

        # stats.sublimetext.io
        url = self.settings.get('submit_usage_url', '')
        if url:
            # rename some parameters
            params["pkg"] = params["package"]
            del params["package"]
            params["type"] = params["operation"]
            del params["operation"]
            # create url
            url += '?' + urlencode(params)

            try:
                result = http_get(url, self.settings, 'Error submitting usage information.')
            except (DownloaderException) as e:
                console_write(e)
                return

            if result.strip() != b'OK':
                console_write(
                    '''
                    Error submitting usage information for %s
                    ''',
                    params['pkg']
                )


def is_vcs_path(path):
    """
    Whether a file of an archive belongs to a git or hg repository

    Those must never be installed, as the configuration of a repository can make
    ``git`` and ``hg`` execute arbitrary commands, while looking for updates.

    :param path:
        The path of the file, using "/" as separator

    :return:
        A bool
    """

    # Note: Windows ignores trailing dots and spaces, as well as case
    return any(c.rstrip('. ').lower() in ('.git', '.hg') for c in path.split('/'))

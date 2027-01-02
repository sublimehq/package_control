"""
Test doubles, which keep tests away from the real Sublime Text installation.
"""

import datetime
import io
import json
import os
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

import sublime

from .. import package_disabler, package_manager, package_registry, sys_path
from ..downloaders.downloader_exception import DownloaderException
from ..failures import Failures
from ..operation_lock import OperationLock
from ..package_manager import PackageManager
from ..release_age import ReleaseAgePolicy
from ..settings import pc_settings_filename, preferences_filename
from ..sys_path import python_versions
from ..package_tasks import PackageTaskRunner
from ..providers import channel_provider, release_resolver

OLD = '2000-01-01 00:00:00'
FRESH = '2999-01-01 00:00:00'
# a python version supported by the host running the tests
PYTHON = python_versions()[-1]


def patch_in_this_thread(target, name, replacement):
    """
    Like ``mock.patch.object()``, but other threads keep using the original function.

    Tests are run within ST, while Package Control's own start-up clean-up may still
    be active in background. If it e.g. looked for packages in a test's temporary
    directory, it would find Package Control missing and re-install it over the
    files being tested.
    """

    original = getattr(target, name)
    owner = threading.current_thread()

    def dispatch(*args, **kwargs):
        func = replacement if threading.current_thread() is owner else original
        return func(*args, **kwargs)

    return mock.patch.object(target, name, dispatch)


def fetch_one_by_one(providers):
    """
    Replaces concurrent fetching, as worker threads are not redirected to fakes
    """

    for provider in providers:
        provider.fetch()


def release(version, date):
    return {
        'version': version,
        'date': date,
        'url': 'https://example.com/{}.zip'.format(version),
        'platforms': ['*'],
        'python_versions': [PYTHON],
        'sublime_text': '*',
    }


def package(name, *releases):
    return {
        'name': name,
        'description': '',
        'homepage': '',
        'issues': '',
        'author': [],
        'labels': [],
        'last_modified': None,
        'releases': list(releases),
    }


class FakeRegistry:
    def __init__(self, packages=(), libraries=()):
        self.packages = {p['name']: p for p in packages}
        self.libraries = {lib['name']: lib for lib in libraries}
        self.unavailable_packages = set()
        self.unavailable_libraries = set()
        self.failures = Failures()
        # names known to the default channel
        self.public_names = set(self.packages)

    def is_public_package(self, name):
        return name in self.public_names

    def get_package_names(self):
        return set(self.packages)

    def get_packages(self):
        return list(self.packages.values())

    def get_package(self, name):
        return self.packages.get(name)

    def get_library(self, name):
        return self.libraries.get(name)


def fake_manager(installed=None, packages=(), libraries=(), settings=None):
    """
    A ``PackageManager`` with in-memory data, which records downloads and
    fails them, so nothing is ever written to disk.

    :param installed:
        A dict of installed package names and their versions.
    """

    installed = installed or {}
    manager = PackageManager.__new__(PackageManager)
    manager.settings = dict(settings or {})
    manager.release_policy = ReleaseAgePolicy.from_settings(manager.settings)
    manager.registry = FakeRegistry(packages, libraries)
    manager.download_failures = Failures()
    manager.downloads = []

    def download(name, url, sha256=None):
        manager.downloads.append(url)
        return False

    manager.list_packages = lambda *args, **kwargs: set(installed)
    manager.list_libraries = lambda: set()
    manager.find_required_libraries = lambda: set()
    manager._download_zip_file = download
    manager.get_metadata = lambda name: {'version': installed[name]} if name in installed else {}
    manager.instantiate_upgrader = lambda name: None
    return manager


def fake_runner(manager, notification, lock=None):
    """
    A ``PackageTaskRunner``, which doesn't touch ``ignored_packages``.

    It doesn't share the plugin's ``operation_lock``, as tests are run by ST's main
    thread, which must not wait for Package Control's own start-up clean-up.
    """

    runner = PackageTaskRunner(manager, notification)
    runner.operation_lock = lock or OperationLock()
    runner.ignored_packages = lambda: set()
    runner.disable_packages = lambda packages: None
    runner.reenable_packages = lambda packages: None
    return runner


class FakeView:
    def __init__(self):
        self.status = {}

    def set_status(self, key, value):
        self.status[key] = value

    def erase_status(self, key):
        self.status.pop(key, None)


class UnsharedLock:

    """
    Replaces a lock of Package Control, so the thread running the tests never waits for it

    Tests are run by ST's main thread. If it waited for Package Control's own start-up
    clean-up, which calls ST's API while holding the lock, both would block forever.
    """

    def __init__(self, lock):
        self.lock = lock
        self.owner = threading.current_thread()

    def __enter__(self):
        if threading.current_thread() is not self.owner:
            self.lock.acquire()

    def __exit__(self, *args):
        if threading.current_thread() is not self.owner:
            self.lock.release()


class WorkerLock(UnsharedLock):

    """
    A lock, which must not be acquired by the thread running the tests, i.e. ST's main thread
    """

    def __enter__(self):
        if threading.current_thread() is self.owner:
            raise AssertionError('Main thread must not wait for worker threads!')
        super().__enter__()


class FakeSettings(dict):

    """
    In-memory replacement of a ``sublime.Settings`` object
    """

    def set(self, key, value):
        self[key] = value

    def erase(self, key):
        self.pop(key, None)


def archive(files):
    """
    :param files:
        A dict of file names and their (unicode or binary) contents.

    :return:
        The binary content of a zip archive
    """

    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as fobj:
        for name in sorted(files):
            fobj.writestr(name, files[name])
    return data.getvalue()


class SandboxTestCase(unittest.TestCase):

    """
    Runs Package Control's real file operations in a temporary data directory.

    Settings are kept in memory and downloads are served from ``downloads``, so neither
    the running Sublime Text nor its installed packages are modified. Only the thread
    running the tests is redirected, see ``patch_in_this_thread()``.

    :ivar downloads:
        A dict of urls and the binary content to return for them. Others fail.

    :ivar requests:
        A list of all requested urls

    :ivar resources:
        A dict of resource paths and their unicode contents to be found by ST's API

    :ivar preferences:
        The ``FakeSettings`` of Preferences.sublime-settings

    :ivar pc_settings:
        The ``FakeSettings`` of Package Control.sublime-settings

    :ivar saved_settings:
        A list of settings file names in the order they were written to disk

    :ivar events:
        A list of ``(event_type, package, version)`` tuples packages were notified about

    :ivar timeouts:
        A list of functions passed to ``sublime.set_timeout()``. They are never called.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Temporary directories are symlinked on MacOS and may be short 8.3 paths on
        # Windows. Resolve them, as tests compare paths.
        self.data_dir = sys_path.longpath(os.path.realpath(tmp.name))
        self.packages_dir = self.make_dir('Packages')
        self.installed_packages_dir = self.make_dir('Installed Packages')
        self.default_packages_dir = self.make_dir('Default Packages')
        self.trash_dir = self.make_dir('Trash')
        self.lib_dirs = {
            version: self.make_dir('Lib', 'python' + version.replace('.', ''))
            for version in python_versions()
        }

        for name, path in (
            ('data_path', self.data_dir),
            ('packages_path', self.packages_dir),
            ('installed_packages_path', self.installed_packages_dir),
            ('default_packages_path', self.default_packages_dir),
            ('trash_path', self.trash_dir),
            ('lib_paths', self.lib_dirs),
            ('cache_path', self.make_dir('Cache')),
            ('pc_cache_dir', self.make_dir('Cache', 'Package Control')),
            ('python_packages_cache_path', self.make_dir('Cache', '__pycache__', 'Packages')),
        ):
            self.patch(sys_path, name, lambda path=path: path)
        # imported by name
        self.patch(package_disabler, 'pc_cache_dir', sys_path.pc_cache_dir)
        # directories created by `tempfile` are to be deleted with a delay, which never happens
        mkdtemp = tempfile.mkdtemp
        temp_dir = self.make_dir('Temp')
        self.patch(tempfile, 'mkdtemp', lambda suffix='': mkdtemp(suffix, dir=temp_dir))
        libs_cache_dir = self.make_dir('Cache', '__pycache__', 'Lib')
        self.patch(sys_path, 'python_libs_cache_path', lambda version: libs_cache_dir)

        for owner in (package_manager.PackageManager, package_disabler.PackageDisabler):
            patcher = mock.patch.object(owner, 'lock', UnsharedLock(owner.lock))
            patcher.start()
            self.addCleanup(patcher.stop)

        self.downloads = {}
        self.requests = []
        self.patch(package_manager, 'http_get', self.http_get)
        for module in (package_registry, channel_provider):
            self.patch(module, 'fetch_all', fetch_one_by_one)
        self.patch(release_resolver, 'map_concurrently', lambda function, items: list(map(function, items)))

        self.events = []
        self.patch(package_disabler.events, 'add', lambda *event: self.events.append(event))
        self.patch(package_disabler.events, 'clear', lambda *event, future=False: None)

        self.preferences = FakeSettings()
        self.pc_settings = FakeSettings()
        self.saved_settings = []
        self.timeouts = []
        self.resources = {'Packages/Default/Preferences.sublime-settings': '{}'}
        settings = {
            preferences_filename(): self.preferences,
            pc_settings_filename(): self.pc_settings,
        }
        for name, replacement in (
            ('packages_path', lambda: self.packages_dir),
            ('load_settings', settings.__getitem__),
            ('save_settings', self.saved_settings.append),
            ('find_resources', self.find_resources),
            ('load_resource', self.resources.__getitem__),
            ('set_timeout', lambda function, delay=0: self.timeouts.append(function)),
            ('set_timeout_async', lambda function, delay=0: self.timeouts.append(function)),
        ):
            self.patch(sublime, name, replacement)

    def patch(self, target, name, replacement):
        patcher = patch_in_this_thread(target, name, replacement)
        patcher.start()
        self.addCleanup(patcher.stop)

    def find_resources(self, file_name):
        return sorted(path for path in self.resources if path.endswith('/' + file_name))

    def http_get(self, url, settings, error_message=''):
        self.requests.append(url)
        try:
            return self.downloads[url]
        except KeyError:
            raise DownloaderException('HTTP error 404 downloading {}'.format(url))

    def manager(self, packages=(), libraries=(), **settings):
        """
        A ``PackageManager`` with a fake registry

        ``PackageManager()`` isn't called, as it clears the cache shared with the plugin.
        """

        manager = PackageManager.__new__(PackageManager)
        manager.session_time = datetime.datetime.now()
        manager.settings = {'print_messages': 'background'}
        manager.settings.update(settings)
        manager.release_policy = ReleaseAgePolicy.from_settings(manager.settings)
        manager.registry = FakeRegistry(packages, libraries)
        manager.download_failures = Failures()
        return manager

    def make_dir(self, *parts):
        path = os.path.join(self.data_dir, *parts)
        os.makedirs(path, exist_ok=True)
        return path

    def package_path(self, name):
        return os.path.join(self.packages_dir, name)

    def archive_path(self, name):
        return os.path.join(self.installed_packages_dir, name + '.sublime-package')

    def add_unpacked(self, name, files, version=None):
        """
        Create a package directory, which is managed by Package Control if ``version`` is given
        """

        add_files(self.package_path(name), self.with_metadata(name, files, version))

    def add_packed(self, name, files, version=None):
        """
        Create a *.sublime-package, which is managed by Package Control if ``version`` is given
        """

        with open(self.archive_path(name), 'wb') as fobj:
            fobj.write(archive(self.with_metadata(name, files, version)))

    @staticmethod
    def with_metadata(name, files, version):
        files = dict(files)
        if version:
            files['package-metadata.json'] = json.dumps({'name': name, 'version': version})
        return files

    def read_packed(self, name):
        """
        :return:
            A dict of file names and binary contents of a *.sublime-package
        """

        with zipfile.ZipFile(self.archive_path(name)) as fobj:
            return {i.filename: fobj.read(i) for i in fobj.infolist()}

    def read_unpacked(self, name):
        """
        :return:
            A dict of file names and binary contents of a package directory
        """

        return read_files(self.package_path(name))


def add_files(root, files):
    """
    Write a dict of relative file names and their (unicode or binary) contents to disk
    """

    os.makedirs(root, exist_ok=True)
    for name, content in files.items():
        path = os.path.join(root, *name.split('/'))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as fobj:
            fobj.write(content.encode('utf-8') if isinstance(content, str) else content)


def read_files(root):
    """
    :return:
        A dict of all relative file names within a directory and their binary contents
    """

    files = {}
    for path, _, names in os.walk(root):
        for name in names:
            name = os.path.join(path, name)
            with open(name, 'rb') as fobj:
                files[os.path.relpath(name, root).replace(os.sep, '/')] = fobj.read()
    return files

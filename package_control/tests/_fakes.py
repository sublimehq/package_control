"""
Test doubles, which keep tests away from the real Sublime Text installation.
"""

import threading
from unittest import mock

from ..operation_lock import OperationLock
from ..package_manager import PackageManager
from ..sys_path import python_versions
from ..package_tasks import PackageTaskRunner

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
        'last_modified': None,
        'releases': list(releases),
    }


class FakeRegistry:
    def __init__(self, packages=(), libraries=()):
        self.packages = {p['name']: p for p in packages}
        self.libraries = {lib['name']: lib for lib in libraries}
        self.unavailable_packages = set()
        self.unavailable_libraries = set()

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
    manager.registry = FakeRegistry(packages, libraries)
    manager.downloads = []

    def download(name, url, sha256=None):
        manager.downloads.append(url)
        return False

    manager.list_packages = lambda *args, **kwargs: set(installed)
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

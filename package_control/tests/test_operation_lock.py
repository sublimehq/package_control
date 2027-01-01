import functools
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from .. import package_tasks
from ..automatic_upgrader import InstallUpdates
from ..commands import satisfy_libraries_command, upgrade_package_command
from ..operation_lock import OperationLock, exclusive, operation_lock
from ..package_tasks import PackageTaskRunner
from ..package_cleanup import PackageCleanup
from ..update_notification import PendingUpdates, UpdateNotification, UpdateStatusBar
from ._fakes import OLD, fake_manager, fake_runner, package, release

TIMEOUT = 5
"""Seconds to wait for something expected to happen"""

BLOCKED = 0.1
"""Seconds to wait for something expected to not happen"""


class Worker(threading.Thread):

    """
    Calls a function in another thread

    :ivar entered:
        An event to be set by the function, once it owns the lock

    :ivar error:
        The exception raised by the function
    """

    def __init__(self, function, *args):
        super().__init__(daemon=True)
        self.function = function
        self.args = args
        self.entered = threading.Event()
        self.error = None
        self.start()

    def run(self):
        try:
            self.function(*self.args)
        except BaseException as e:
            self.error = e

    def finish(self):
        self.join(TIMEOUT)
        return not self.is_alive()


class OperationLockTests(unittest.TestCase):
    def setUp(self):
        self.lock = OperationLock()
        patcher = mock.patch('sublime.status_message')
        self.status_message = patcher.start()
        self.addCleanup(patcher.stop)

    def worker(self, progress=None):
        def enter():
            with self.lock.acquire(progress):
                worker.entered.set()

        # `enter()` can't run before `worker` is assigned
        with self.lock.acquire():
            worker = Worker(enter)
            self.assertFalse(worker.entered.wait(BLOCKED))
        return worker

    def test_waits_for_other_threads(self):
        worker = self.worker()
        self.assertTrue(worker.finish())
        self.assertTrue(worker.entered.is_set())

    def test_nested_operations_do_not_wait(self):
        with self.lock.acquire():
            with self.lock.acquire():
                pass
            # still owned by this thread
            worker = Worker(self.lock.acquire().__enter__)
            worker.join(BLOCKED)
            self.assertTrue(worker.is_alive())
        self.assertTrue(worker.finish())

    def test_failed_operation_releases_lock(self):
        with self.assertRaises(ValueError):
            with self.lock.acquire():
                raise ValueError()
        self.assertTrue(self.worker().finish())

    def test_close_cancels_waiting_threads(self):
        entered = []

        def enter():
            with self.lock.acquire():
                entered.append(True)

        with self.lock.acquire():
            workers = [Worker(enter) for _ in range(2)]
            for worker in workers:
                worker.join(BLOCKED)
            self.lock.close()
            # they don't even wait for the active operation
            for worker in workers:
                self.assertTrue(worker.finish())
                # sub-classes would cause a traceback to be printed
                self.assertIs(SystemExit, type(worker.error))
        self.assertEqual([], entered)

    def test_close_does_not_interrupt_active_operation(self):
        with self.lock.acquire():
            self.lock.close()
            with self.lock.acquire():
                pass
        # but prevents new ones, e.g. picked from a quick panel of the unloaded plugin
        with self.assertRaises(SystemExit):
            with self.lock.acquire():
                pass

    def test_progress_is_paused_while_waiting(self):
        progress = mock.Mock()
        with self.lock.acquire(progress):
            self.assertEqual([], progress.mock_calls)
        self.assertFalse(self.status_message.called)

        self.assertTrue(self.worker(progress).finish())
        self.assertEqual([mock.call.stop(), mock.call.start()], progress.mock_calls)
        self.assertEqual(1, self.status_message.call_count)

    def test_exclusive_method(self):
        class Runner:
            operation_lock = mock.Mock()

            @exclusive
            def method(self, a, progress=None, b=2):
                """Docs"""
                return a, progress, b

        self.assertEqual('Docs', Runner.method.__doc__)
        acquire = Runner.operation_lock.acquire
        for args, kwargs in (((1, 'progress', 3), {}), ((1,), {'b': 3, 'progress': 'progress'})):
            acquire.reset_mock()
            acquire.return_value = self.lock.acquire()
            self.assertEqual((1, 'progress', 3), Runner().method(*args, **kwargs))
            acquire.assert_called_once_with('progress')

    def test_runners_share_a_single_lock(self):
        self.assertIs(operation_lock, PackageTaskRunner(mock.Mock()).operation_lock)
        self.assertIs(operation_lock, PackageCleanup.operation_lock)


class ConcurrentOperationsTests(unittest.TestCase):
    """
    The fake manager "installs" version 2.0.0 of packages by updating ``self.installed``
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.notification = UpdateNotification(
            PendingUpdates(os.path.join(tmp.name, 'pending_updates.json')), UpdateStatusBar(lambda: [])
        )
        self.lock = OperationLock()
        self.installed = {'a': '1.0.0', 'b': '1.0.0'}
        self.log = []
        self.active = 0
        self.max_active = 0

        for patcher in (
            # don't delay tests
            mock.patch.object(package_tasks, 'time'),
            mock.patch('sublime.status_message'),
            # don't inform about nothing to be done
            mock.patch.object(package_tasks, 'show_message'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def runner(self):
        packages = [package(name, release('2.0.0', OLD)) for name in 'abc']
        manager = fake_manager(self.installed, packages)

        def modify(change):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            time.sleep(0.02)
            change()
            self.active -= 1
            return True

        def install_package(name, unattended=False):
            self.log.append('install ' + name)
            return modify(lambda: self.installed.update({name: '2.0.0'}))

        def remove_package(name):
            self.log.append('remove ' + name)
            return modify(lambda: self.installed.pop(name, None))

        manager.install_package = install_package
        manager.remove_package = remove_package
        manager.predefined_packages = manager.find_required_libraries = set
        manager.find_missing_libraries = lambda required_libraries=None: set()
        manager.install_libraries = manager.cleanup_libraries = mock.Mock()
        manager.installed_packages = lambda: {'b', 'c'}
        manager.is_managed = lambda name: True
        return fake_runner(manager, self.notification, self.lock)

    def upgrade_automatically(self):
        InstallUpdates(self.notification).run(self.runner(), None)

    def finish(self, *workers):
        for worker in workers:
            self.assertTrue(worker.finish())
            self.assertIsNone(worker.error)
        self.assertEqual(1, self.max_active)

    def test_automatic_and_manual_upgrade(self):
        def upgrade_manually(packages=None):
            self.runner().upgrade_packages(packages, unattended=True)

        self.finish(
            Worker(self.upgrade_automatically),
            Worker(upgrade_manually),
            Worker(upgrade_manually, ['a']),
        )
        self.assertEqual({'a': '2.0.0', 'b': '2.0.0'}, self.installed)
        self.assertEqual(['install a', 'install b'], sorted(self.log))

    def test_removed_package_is_not_restored_by_automatic_upgrade(self):
        with self.lock.acquire():
            workers = [
                Worker(self.upgrade_automatically),
                Worker(lambda: self.runner().remove_packages(['b'])),
            ]
        self.finish(*workers)
        self.assertEqual({'a': '2.0.0'}, self.installed)

    def test_tasks_of_quick_panel_are_checked_before_upgrade(self):
        for meanwhile, expected in (
            ({'a': '1.0.0', 'b': '1.0.0'}, ['install a', 'install b']),
            # upgraded
            ({'a': '2.0.0', 'b': '1.0.0'}, ['install b']),
            # removed
            ({'b': '1.0.0'}, ['install b']),
            # replaced by an unmanaged package
            ({'a': None, 'b': '1.0.0'}, ['install b']),
            ({'a': '2.0.0', 'b': '2.0.0'}, []),
        ):
            self.log.clear()
            self.installed.clear()
            self.installed.update({'a': '1.0.0', 'b': '1.0.0'})
            runner = self.runner()
            tasks = runner.find_updates()
            self.assertEqual(['a', 'b'], [task.package_name for task in tasks])

            self.installed.clear()
            self.installed.update(meanwhile)
            progress = mock.Mock()
            self.assertTrue(runner.run_upgrade_tasks(tasks, progress))
            self.assertEqual(expected, self.log, repr(meanwhile))
            self.assertEqual(1, progress.finish.call_count)

    def test_tasks_of_quick_panel_are_checked_before_install(self):
        # "a" is an unmanaged package, which is to be overwritten
        self.installed.update({'a': None})
        runner = self.runner()
        tasks = runner.create_package_tasks((runner.INSTALL, runner.OVERWRITE))
        self.assertEqual(['a', 'c'], [task.package_name for task in tasks])
        runner.run_install_tasks(tasks)
        self.assertEqual(['install a', 'install c'], self.log)
        # both are installed, now
        progress = mock.Mock()
        runner.run_install_tasks(tasks, progress)
        self.assertEqual(['install a', 'install c'], self.log)
        self.assertEqual(1, progress.finish.call_count)

    def test_pulling_vcs_packages_is_skipped_only_if_removed(self):
        runner = self.runner()
        tasks = [package_tasks.PackageInstallTask(runner.PULL, name) for name in ('a', 'removed')]
        runner.run_upgrade_tasks(tasks)
        self.assertEqual(['install a'], self.log)

    def test_fetching_channels_does_not_block_manual_operations(self):
        fetching, proceed = threading.Event(), threading.Event()
        runner = self.runner()
        get_package_names = runner.manager.registry.get_package_names

        def fetch():
            fetching.set()
            proceed.wait(TIMEOUT)
            return get_package_names()

        runner.manager.registry.get_package_names = fetch
        automatic = Worker(InstallUpdates(self.notification).run, runner, None)
        self.assertTrue(fetching.wait(TIMEOUT))
        self.finish(Worker(lambda: self.runner().remove_packages(['b'])))
        self.assertEqual(['remove b'], self.log)
        proceed.set()
        self.finish(automatic)
        self.assertEqual({'a': '2.0.0'}, self.installed)

    def assert_waits(self, function, called):
        """
        :param function:
            The function to run in background, while another operation is active

        :param called:
            The mock, which must not be called before the operation has finished
        """

        with self.lock.acquire():
            worker = Worker(function)
            worker.join(BLOCKED)
            self.assertEqual([], called.mock_calls, 'did not wait')
        self.assertTrue(worker.finish())
        self.assertNotEqual([], called.mock_calls)

    def test_modifying_methods_wait(self):
        for name, args in (
            ('install_packages', (['c'],)),
            ('upgrade_packages', ()),
            ('remove_packages', (['a'],)),
            ('satisfy_packages', ()),
            ('run_install_tasks', ([],)),
            ('run_upgrade_tasks', ([],)),
        ):
            runner = self.runner()
            runner.manager = mock.Mock(wraps=runner.manager)
            self.assert_waits(functools.partial(getattr(runner, name), *args), runner.manager)

    def test_updating_libraries_automatically_waits(self):
        runner = self.runner()
        self.assert_waits(
            lambda: InstallUpdates(self.notification).run(runner, None), runner.manager.install_libraries
        )

    def test_cleanup_waits(self):
        cleaner = PackageCleanup.__new__(PackageCleanup)
        cleaner.manager = mock.Mock()
        cleaner.operation_lock = self.lock
        # stop right at the beginning
        cleaner.manager.update_installed_packages.side_effect = SystemExit
        self.assert_waits(cleaner.cleanup, cleaner.manager.update_installed_packages)

    def run_command(self, command):
        """
        :return:
            A function, which synchronously executes a command's background thread
        """

        def run():
            with mock.patch('threading.Thread') as thread:
                command.run()
            thread.call_args[1]['target']()

        return run

    def test_searching_updates_for_quick_panel_waits(self):
        module = upgrade_package_command
        with mock.patch.object(module, 'PackageTaskRunner') as runner, \
                mock.patch.object(module, 'ActivityIndicator'), \
                mock.patch.object(module, 'show_message') as show_message:
            runner.return_value.operation_lock = self.lock
            find_updates = runner.return_value.find_updates
            find_updates.return_value = []
            runner.return_value.upgrade_libraries.return_value = None
            self.assert_waits(self.run_command(module.UpgradePackageCommand()), find_updates)
        self.assertEqual(1, show_message.call_count)

    def test_satisfying_libraries_waits(self):
        module = satisfy_libraries_command
        with mock.patch.object(module, 'PackageManager') as manager, \
                mock.patch.object(module, 'operation_lock', self.lock), \
                mock.patch.object(module, 'update_notification'), \
                mock.patch.object(module, 'ActivityIndicator'):
            find_required_libraries = manager.return_value.find_required_libraries
            self.assert_waits(self.run_command(module.SatisfyLibrariesCommand()), find_required_libraries)

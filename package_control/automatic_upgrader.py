import datetime
import json
import os
import threading
import time
import traceback

import sublime
import sublime_plugin

from . import sys_path
from .activity_indicator import ActivityIndicator
from .console_write import console_write
from .package_manager import PackageManager
from .package_tasks import PackageTaskRunner
from .release_age import ReleaseAgePolicy
from .settings import load_list_setting
from .show_error import show_message
from .update_notification import update_notification

DISABLED = 'disabled'
INSTALL = 'install'
NOTIFY = 'notify'
STARTUP = 'startup'


def upgrade_mode(settings, at_start=False):
    """
    Interpret the `auto_upgrade` setting

    :param at_start:
        Whether it is to be applied to the run after start of ST

    :return:
        ``DISABLED``, ``NOTIFY`` or ``INSTALL``
    """

    value = settings.get('auto_upgrade')
    if value is None or value is False or value == DISABLED:
        return DISABLED
    if value is True or value == INSTALL:
        return INSTALL
    if value == STARTUP:
        return INSTALL if at_start else NOTIFY
    if value != NOTIFY:
        console_write(
            '''
            Unknown value %r of setting "auto_upgrade", only informing about updates
            ''',
            (value,)
        )
    return NOTIFY


def upgrade_frequency(settings):
    """
    :return:
        The number of hours between two automatic upgrades
    """

    try:
        return int(settings.get('auto_upgrade_frequency', 24))
    except Exception:
        return 24


class UpdateStrategy:

    """
    Base class of all strategies

    :param notification:
        The ``UpdateNotification`` to keep up to date
    """

    def __init__(self, notification=update_notification):
        self.notification = notification
        # the plugin is reloaded then, so remaining work is up to the new one
        self.updated_package_control = False

    def run(self, runner, progress):
        """
        Process available updates

        :param runner:
            A ``PackageTaskRunner`` instance

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :return:
            ``True``, if the run was completed.
            ``False``, if it needs to be repeated, e.g. with next start, as
            servers couldn't be reached.
        """

        raise NotImplementedError

    def ignored_packages(self, runner):
        return load_list_setting(runner.manager.settings, 'auto_upgrade_ignore')


class InstallUpdates(UpdateStrategy):

    """
    Upgrades all libraries and packages
    """

    def run(self, runner, progress):
        manager = runner.manager

        # fetch channels in advance, so a slow connection doesn't block manual operations
        manager.registry.get_package_names()

        with runner.operation_lock.acquire(progress):
            self.notification.clear()

            # upgrade existing libraries
            required_libraries = manager.find_required_libraries()
            missing_libraries = manager.find_missing_libraries(required_libraries=required_libraries)
            manager.install_libraries(libraries=required_libraries - missing_libraries, fail_early=False)
            # following operations forget about failed downloads
            network_failed = manager.get_failures().is_network_failure

            # run updater synchronously to delay any "You must restart ST" dialogues
            completed = runner.upgrade_packages(
                ignore_packages=self.ignored_packages(runner),
                unattended=True,
                progress=progress
            )
            network_failed = network_failed or manager.get_failures().is_network_failure
            self.updated_package_control = not completed

        # deferred packages stay disabled until restart, so the user needs to know
        if runner.deferred_packages:
            show_message(
                'Sublime Text needs to be restarted to complete pending package operations on "%s".',
                '", "'.join(sorted(runner.deferred_packages, key=lambda s: s.lower()))
            )

        return completed and not network_failed


class NotifyUpdates(UpdateStrategy):

    """
    Only informs about available package and library updates, without modifying anything
    """

    def run(self, runner, progress):
        with self.notification.lock:
            self.notification.discarded.clear()

        tasks = runner.create_package_tasks(
            actions=(runner.PULL, runner.UPGRADE),
            ignore_packages=self.ignored_packages(runner) | runner.ignored_packages()
        )
        # no packages available, most likely a connection error
        if tasks is False:
            runner.report_unavailable('upgrade', progress, unattended=True)
            return not runner.manager.registry.failures.is_network_failure

        # libraries are not reliably found, while being modified by another operation
        with runner.operation_lock.acquire(progress):
            libraries = sorted(
                {lib.name for lib in runner.manager.find_library_updates()}, key=lambda s: s.lower())

            # packages may have been upgraded or removed manually, while searching
            with self.notification.lock:
                names = [t.package_name for t in tasks if t.package_name not in self.notification.discarded]
                self.notification.publish(names, libraries)

        if names:
            console_write('Updates available for: %s', ', '.join(names))
        if libraries:
            console_write('Library updates available for: %s', ', '.join(libraries))

        return not runner.manager.registry.failures.is_network_failure


STRATEGIES = {
    INSTALL: InstallUpdates,
    NOTIFY: NotifyUpdates,
}


def update_strategy_for(settings, notification=update_notification, at_start=False):
    """
    :return:
        The ``UpdateStrategy`` to apply or ``None``, if disabled
    """

    strategy = STRATEGIES.get(upgrade_mode(settings, at_start))
    return strategy(notification) if strategy else None


class StartOfST:

    """
    Remembers, whether the run after start of ST has been completed.

    Reloading the plugin, e.g. after having upgraded Package Control, starts
    another scheduler. Therefore it is stored in ``sublime_plugin``, which outlives plugins.

    :param namespace:
        The object to store the state in
    """

    def __init__(self, namespace=sublime_plugin):
        self.namespace = namespace

    def is_pending(self):
        return not getattr(self.namespace, '_package_control_started', False)

    def finish(self):
        self.namespace._package_control_started = True


class AutomaticUpgrader:

    """
    Automatically checks for updated packages and installs them or informs
    about them. Controlled by the `auto_upgrade`, `auto_upgrade_ignore`,
    `auto_upgrade_frequency` and `auto_upgrade_min_age` settings.

    This class decides when to run, an ``UpdateStrategy`` decides what to do.
    """

    def __init__(self, manager=None, notification=update_notification, clock=time.time, start_of_st=None):
        # a new manager reads current settings and package lists
        self.manager = manager or PackageManager()
        self.notification = notification
        self.clock = clock
        self.start_of_st = start_of_st or StartOfST()
        self.at_start = False
        self.updated_package_control = False
        self.attempted = None
        self.last_run = 0
        self.last_version = 0
        self.next_run = 0
        self.current_version = int(sublime.version())

    def run(self, periodic=False, last_attempt=None):
        """
        Upgrade, if due.

        :param periodic:
            ``False`` for the run after start of ST, ``True`` for repeated ones

        :param last_attempt:
            The timestamp of the previous attempt of this session or ``None``.
            The time of this attempt is stored in ``attempted``.
        """

        self.at_start = not periodic and self.start_of_st.is_pending()
        try:
            self._run_if_due(periodic, last_attempt)
        finally:
            # upgrading the remaining packages is still part of start of ST
            if not self.updated_package_control:
                self.start_of_st.finish()

    def _run_if_due(self, periodic, last_attempt):
        settings = self.manager.settings
        if upgrade_mode(settings) == DISABLED:
            return

        # a frequency of 0 means "at every start", not "continuously"
        if periodic and upgrade_frequency(settings) <= 0:
            return

        self.load_last_run()

        if not self.is_due(last_attempt):
            if not periodic:
                self.report_skipped()
            return

        if self.last_version not in (0, self.current_version):
            console_write(
                '''
                Detected Sublime Text update, looking for package updates
                '''
            )

        self.attempted = self.clock()
        self.upgrade_packages()

    def is_due(self, last_attempt=None):
        """
        Whether an upgrade is to be run, according to the loaded last run
        """

        now = self.clock()

        # An upgrade, which failed or was not completed, remains due.
        # Don't retry it before the next interval.
        frequency = upgrade_frequency(self.manager.settings)
        if last_attempt is not None and now - last_attempt < frequency * 60 * 60:
            return False

        if self.last_version not in (0, self.current_version):
            return True

        if self.next_run <= now:
            return True

        # The last run may have installed updates or failed to find any, because
        # of being offline. Without a list to restore, a search is required.
        # Not so in "startup" mode, whose last run is always an upgrade.
        if self.manager.settings.get('auto_upgrade') == STARTUP:
            return False

        return not self.notification.is_known() and upgrade_mode(self.manager.settings) == NOTIFY

    def report_skipped(self):
        last_run = datetime.datetime.fromtimestamp(self.last_run)
        next_run = datetime.datetime.fromtimestamp(self.next_run)
        date_format = '%Y-%m-%d %H:%M:%S'
        console_write(
            '''
            Skipping automatic upgrade, last run at %s, next run at %s or after
            ''',
            (last_run.strftime(date_format), next_run.strftime(date_format))
        )
        if upgrade_mode(self.manager.settings) == NOTIFY:
            self.notification.restore(
                self.manager.list_packages(),
                {lib.name for lib in self.manager.list_libraries()}
            )

    def load_last_run(self):
        """
        Loads the last run time from disk into memory
        """

        try:
            with open(os.path.join(sys_path.pc_cache_dir(), 'last_run.json')) as fobj:
                last_run_data = json.load(fobj)
            self.last_run = int(last_run_data['timestamp'])
            self.last_version = int(last_run_data['st_version'])
        except (FileNotFoundError, ValueError, TypeError):
            pass

        frequency = upgrade_frequency(self.manager.settings)
        if frequency > 0 and self.last_run:
            self.next_run = int(self.last_run) + (frequency * 60 * 60)

    def save_last_run(self):
        """
        Saves a record of when the last run was
        """

        with open(os.path.join(sys_path.pc_cache_dir(), 'last_run.json'), 'w') as fobj:
            json.dump({
                'timestamp': int(time.time()),
                'st_version': self.current_version
            }, fp=fobj)

    def strategy(self):
        return update_strategy_for(self.manager.settings, self.notification, self.at_start)

    def create_runner(self):
        return PackageTaskRunner(self.manager, self.notification)

    def upgrade_packages(self):
        """
        Processes all packages that are not currently upgraded to the latest
        version, which is old enough.
        """

        policy = ReleaseAgePolicy.from_settings(self.manager.settings)
        strategy = self.strategy()
        with ActivityIndicator('Searching updates...') as progress, self.manager.restrict_releases(policy):
            completed = strategy.run(self.create_runner(), progress)
        self.updated_package_control = strategy.updated_package_control

        if completed:
            # In "startup" mode the last run limits upgrading at start of ST, which
            # checks, repeated while it is running, must not delay.
            if self.manager.settings.get('auto_upgrade') != STARTUP or isinstance(strategy, InstallUpdates):
                self.save_last_run()
        elif self.is_offline():
            # try again with next check, rather than after a whole interval
            self.attempted = None

    def is_offline(self):
        """
        Whether no source of packages could be reached
        """

        registry = self.manager.registry
        return registry.failures.is_network_failure and not registry.get_package_names()


class AutomaticUpgradeScheduler:

    """
    Runs the automatic upgrade once after start and repeats it, while ST is
    running, each time ``auto_upgrade_frequency`` hours have elapsed.

    A ticker based on ``sublime.set_timeout_async`` triggers the work, which is
    done in a worker thread to not block ST's async thread. The next tick is
    scheduled after the work has finished, hence upgrades never overlap.

    Time is polled instead of waiting for the whole interval, as timers don't
    advance, while the computer is suspended.

    :param create_upgrader:
        A callable returning a new ``AutomaticUpgrader``

    :param set_timeout:
        A callable like ``sublime.set_timeout_async``

    :param poll_seconds:
        How often to ask the upgrader to run
    """

    def __init__(
        self,
        create_upgrader=AutomaticUpgrader,
        set_timeout=sublime.set_timeout_async,
        poll_seconds=600,
    ):
        self.create_upgrader = create_upgrader
        self.set_timeout = set_timeout
        self.poll_seconds = poll_seconds
        self.last_attempt = None
        self._started = False
        self._stopped = False

    def start(self):
        """
        Schedule the initial upgrade, unless already started or stopped.
        """

        if self._started or self._stopped:
            return

        self._started = True
        self._schedule(False, 0)

    def stop(self):
        """
        Stop scheduling for good. A running upgrade is not interrupted, as
        upgrading Package Control itself unloads the plugin and thus stops it.
        """

        self._stopped = True

    def check(self, periodic=True):
        """
        Let a new upgrader run, if it is due
        """

        try:
            upgrader = self.create_upgrader()
            try:
                upgrader.run(periodic, self.last_attempt)
            finally:
                if upgrader.attempted is not None:
                    self.last_attempt = upgrader.attempted
        except Exception:
            traceback.print_exc()

    def _schedule(self, periodic, delay_seconds):
        def fire():
            if self._stopped:
                return None

            thread = threading.Thread(target=self._run, args=(periodic,))
            thread.start()
            return thread

        self.set_timeout(fire, int(delay_seconds * 1000))

    def _run(self, periodic):
        self.check(periodic)
        if not self._stopped:
            self._schedule(True, self.poll_seconds)


upgrade_scheduler = AutomaticUpgradeScheduler()
"""The scheduler of this plugin instance"""

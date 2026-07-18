import asyncio
import datetime
import json
import os
import time
import traceback

import sublime
import sublime_aio

from . import sys_path
from .activity_indicator import ActivityIndicator
from .console_write import console_write
from .package_manager import PackageManager
from .package_tasks import PackageTaskRunner
from .release_age import ReleaseAgePolicy
from .settings import load_list_setting
from .update_notification import update_notification

DISABLED = 'disabled'
INSTALL = 'install'
NOTIFY = 'notify'


def upgrade_mode(settings):
    """
    Interpret the `auto_upgrade` setting

    :return:
        ``DISABLED``, ``NOTIFY`` or ``INSTALL``
    """

    value = settings.get('auto_upgrade')
    if value is None or value is False or value == DISABLED:
        return DISABLED
    if value is True or value == INSTALL:
        return INSTALL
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

    async def run(self, runner, progress):
        """
        Process available updates

        :param runner:
            A ``PackageTaskRunner`` instance

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :return:
            ``True``, if the run was completed.
            ``False``, if it needs to be repeated with next start.
        """

        raise NotImplementedError

    def ignored_packages(self, runner):
        return load_list_setting(runner.manager.settings, 'auto_upgrade_ignore')


class InstallUpdates(UpdateStrategy):

    """
    Upgrades all libraries and packages
    """

    async def run(self, runner, progress):
        self.notification.clear()

        # upgrade existing libraries
        manager = runner.manager
        required_libraries = await manager.find_required_libraries()
        missing_libraries = await manager.find_missing_libraries(required_libraries=required_libraries)
        await manager.install_libraries(libraries=required_libraries - missing_libraries, fail_early=False)

        # run updater synchronously to delay any "You must restart ST" dialogues
        return await runner.upgrade_packages(
            ignore_packages=self.ignored_packages(runner),
            unattended=True,
            progress=progress,
        )


class NotifyUpdates(UpdateStrategy):

    """
    Only informs about available package updates, without modifying anything
    """

    async def run(self, runner, progress):
        self.notification.discarded.clear()
        tasks = await runner.create_package_tasks(
            actions=(runner.PULL, runner.UPGRADE),
            ignore_packages=self.ignored_packages(runner) | runner.ignored_packages()
        )
        # no packages available, most likely a connection error
        if tasks is False:
            return True

        # packages may have been upgraded or removed manually, while searching
        names = [t.package_name for t in tasks if t.package_name not in self.notification.discarded]
        self.notification.publish(names)
        if names:
            console_write('Updates available for: %s', ', '.join(names))

        return True


STRATEGIES = {
    INSTALL: InstallUpdates,
    NOTIFY: NotifyUpdates,
}


def update_strategy_for(settings, notification=update_notification):
    """
    :return:
        The ``UpdateStrategy`` to apply or ``None``, if disabled
    """

    strategy = STRATEGIES.get(upgrade_mode(settings))
    return strategy(notification) if strategy else None


class AutomaticUpgrader:

    """
    Automatically checks for updated packages and installs them or informs
    about them. Controlled by the `auto_upgrade`, `auto_upgrade_ignore`,
    `auto_upgrade_frequency` and `auto_upgrade_min_age` settings.

    This class decides when to run, an ``UpdateStrategy`` decides what to do.
    """

    def __init__(self, manager=None, notification=update_notification, clock=time.time):
        # a new manager reads current settings and package lists
        self.manager = manager or PackageManager()
        self.notification = notification
        self.clock = clock
        self.attempted = None
        self.last_run = 0
        self.last_version = 0
        self.next_run = 0
        self.current_version = int(sublime.version())

    async def run(self, periodic=False, last_attempt=None):
        """
        Upgrade, if due.

        :param periodic:
            ``False`` for the run after start of ST, ``True`` for repeated ones

        :param last_attempt:
            The timestamp of the previous attempt of this session or ``None``.
            The time of this attempt is stored in ``attempted``.
        """

        settings = self.manager.settings
        if upgrade_mode(settings) == DISABLED:
            return

        # a frequency of 0 means "at every start", not "continuously"
        if periodic and upgrade_frequency(settings) <= 0:
            return

        await sublime_aio.run_in_worker(self.load_last_run)

        if not self.is_due(last_attempt):
            if not periodic:
                await self.report_skipped()
            return

        if self.last_version not in (0, self.current_version):
            console_write(
                '''
                Detected Sublime Text update, looking for package updates
                '''
            )

        self.attempted = self.clock()
        await self.upgrade_packages()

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
        return not self.notification.is_known() and upgrade_mode(self.manager.settings) == NOTIFY

    async def report_skipped(self):
        last_run = datetime.datetime.fromtimestamp(self.last_run)
        next_run = datetime.datetime.fromtimestamp(self.next_run)
        date_format = '%Y-%m-%d %H:%M:%S'
        console_write(
            '''
            Skipping automatic upgrade, last run at %s, next run at %s or after
            ''',
            (last_run.strftime(date_format), next_run.strftime(date_format))
        )
        if isinstance(self.strategy(), NotifyUpdates):
            self.notification.restore(await self.manager.list_packages())

    def load_last_run(self):
        """
        Loads the last run time from disk into memory
        """

        try:
            with open(os.path.join(sys_path.pc_cache_dir(), 'last_run.json'), 'rb') as fobj:
                last_run_data = json.loads(fobj.read())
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
            fobj.write(json.dumps({
                'timestamp': int(time.time()),
                'st_version': self.current_version
            }))

    def strategy(self):
        return update_strategy_for(self.manager.settings, self.notification)

    def create_runner(self):
        return PackageTaskRunner(self.manager, self.notification)

    async def upgrade_packages(self):
        """
        Processes all packages that are not currently upgraded to the latest
        version, which is old enough.
        """

        policy = ReleaseAgePolicy.from_settings(self.manager.settings)
        with ActivityIndicator('Searching updates...') as progress, self.manager.restrict_releases(policy):
            completed = await self.strategy().run(self.create_runner(), progress)

        if completed:
            await sublime_aio.run_in_worker(self.save_last_run)


class AutomaticUpgradeScheduler:
    """
    Runs the automatic upgrade once after start and repeats it, while ST is
    running, each time ``auto_upgrade_frequency`` hours have elapsed.

    Both run in one task, hence upgrades never overlap.

    Time is polled instead of sleeping for the whole interval, as the latter
    doesn't advance, while the computer is suspended.

    :param create_upgrader:
        A callable returning a new ``AutomaticUpgrader``

    :param poll_seconds:
        How often to ask the upgrader to run
    """

    def __init__(
        self,
        create_upgrader=AutomaticUpgrader,
        poll_seconds=600,
    ):
        self.create_upgrader = create_upgrader
        self.poll_seconds = poll_seconds
        self.last_attempt = None
        self._future = None
        self._stopped = False
        self._wakeup = None

    def start(self):
        """
        Start upgrading in background, unless already started or stopped.

        :return:
            A ``concurrent.futures.Future`` or ``None``, if stopped
        """

        if self._stopped:
            return None

        if self._future is None:
            self._future = sublime_aio.run_coroutine(self._run())

        return self._future

    def stop(self):
        """
        Stop for good. A running upgrade is not interrupted, as upgrading
        Package Control itself unloads the plugin and thus stops it.
        """

        self._stopped = True
        sublime_aio.run_coroutine(self._wake())

    async def check(self, periodic=True):
        """
        Let a new upgrader run, if it is due
        """

        try:
            upgrader = self.create_upgrader()
            try:
                await upgrader.run(periodic, self.last_attempt)
            finally:
                if upgrader.attempted is not None:
                    self.last_attempt = upgrader.attempted
        except Exception:
            traceback.print_exc()

    async def _run(self):
        # created here to be bound to the right event loop on python 3.8
        self._wakeup = asyncio.Event()

        if not self._stopped:
            await self.check(periodic=False)

        while not self._stopped:
            try:
                await asyncio.wait_for(self._wakeup.wait(), self.poll_seconds)
            except asyncio.TimeoutError:
                await self.check()

    async def _wake(self):
        if self._wakeup:
            self._wakeup.set()


upgrade_scheduler = AutomaticUpgradeScheduler()
"""The scheduler of this plugin instance"""

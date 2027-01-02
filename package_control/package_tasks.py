import html
import re
import time
from concurrent import futures
from datetime import datetime

import sublime

from . import text
from .console_write import console_write
from .failures import Failures
from .operation_lock import exclusive, operation_lock
from .package_disabler import PackageDisabler
from .package_manager import PackageManager
from .package_version import PackageVersion, parse_version
from .release_age import ReleaseAgePolicy
from .show_error import report_result
from .update_notification import update_notification

USE_QUICK_PANEL_ITEM = hasattr(sublime, 'QuickPanelItem')


class BasePackageTask:
    __slots__ = ['action', 'package_name']

    def __init__(self, action, name):
        self.action = action
        self.package_name = name

    def __repr__(self):
        return '{}({}, {})'.format(self.__class__.__name__, self.action, self.package_name)


class PackageInstallTask(BasePackageTask):
    __slots__ = ['package_version', 'update_info', 'upgrader']

    def __init__(self, action, name, version=None, update_info=None, upgrader=None):
        super().__init__(action, name)
        self.package_version = version
        self.update_info = update_info
        self.upgrader = upgrader

    @property
    def package_description(self):
        description = None
        if self.update_info:
            description = self.update_info.get('description')
        if not isinstance(description, str) or not description:
            return 'No description provided'
        return description

    @property
    def package_homepage(self):
        if not self.update_info:
            return ""
        homepage = self.update_info.get('homepage')
        return homepage if isinstance(homepage, str) else ""

    @property
    def available_name(self):
        name = None
        if self.update_info:
            name = self.update_info['name']
        return name or self.package_name

    @property
    def available_release(self):
        if not self.update_info:
            return None
        return self.update_info['releases'][0]

    @property
    def available_version(self):
        if not self.available_release:
            return None
        return PackageVersion(self.available_release['version'])

    @property
    def last_modified(self):
        if not self.update_info:
            return None
        return self.update_info['last_modified']


class PackageTaskRunner(PackageDisabler):
    """
    Provides business logic related to installing/upgrading or removing packages

    Methods, which modify packages, wait for operations of other threads to finish.
    """

    NONE = 'none'
    """
    Do nothing.
    """

    DOWNGRADE = 'downgrade'
    """
    Downgrade an installed package if latest available one is of smaller version.
    """

    REINSTALL = 'reinstall'
    """
    Reinstall existing managed packages.
    """

    OVERWRITE = 'overwrite'
    """
    Overwrite existing unmanaged packages.
    """

    PULL = 'pull'
    """
    Upgrade unmanaged vcs packages.
    """

    operation_lock = operation_lock
    skip_min_age = False
    held_back = frozenset()
    """Names of packages, whose updates are all too recent to be offered"""

    def __init__(self, manager=None, notification=update_notification, skip_min_age=False):
        """
        Constructs a new instance.

        :param manager:
            An optional PackageManager object to re-use.
            If `None` or nothing is given, a new instance is created.

        :param notification:
            The ``UpdateNotification`` to inform about upgraded or removed packages.

        :param skip_min_age:
            Install the latest releases of packages, however recent they are. To be
            used only, if the user has seen the version or asked for it explicitly.
            Libraries are only affected, if required by a package, whose release is
            too recent.
        """

        self.manager = manager or PackageManager()
        self.notification = notification
        self.skip_min_age = skip_min_age
        # packages, whose upgrade is completed at next start
        self.deferred_packages = set()

    @exclusive
    def install_packages(self, packages, unattended=False, progress=None):
        """
        Install specified packages

        :param packages:
            A list or set of unicode strings with package names to install.

        :param unattended:
            If ``True`` suppress message dialogs and don't focus "Package Control Messages".

        :param progress:
            An ``ActivityIndicator`` object to use for status information.
        """

        if packages is not None:
            if isinstance(packages, str):
                packages = {packages}
            elif not isinstance(packages, set):
                if not isinstance(packages, (list, tuple)):
                    raise TypeError("Argument 'packages' must be a string, list or set!")
                packages = set(packages)

        tasks = self.create_package_tasks(
            actions=(self.INSTALL, self.OVERWRITE),
            include_packages=packages
        )
        if tasks is False:
            self.report_unavailable('installation', progress, unattended)
            return

        # missing ones may be provided by a source, which couldn't be fetched
        unavailable = set()
        if packages and self.manager.registry.failures:
            unavailable = packages - self.manager.list_packages() - {task.package_name for task in tasks}
            if unavailable:
                report_result(
                    'Unable to install: {}'.format(', '.join(sorted(unavailable, key=str.lower))),
                    self.manager.registry.failures,
                    None if tasks else progress,
                    dialog=not unattended
                )

        if not tasks:
            if not unavailable:
                report_result('All specified packages already installed!', progress=progress, dialog=not unattended)
            return

        return self.run_install_tasks(tasks, progress, unattended)

    @exclusive
    def upgrade_packages(self, packages=None, ignore_packages=None, unattended=False, progress=None):
        """
        Upgrade specified packages

        :param packages:
            A list or set of unicode strings with package names to upgrade.
            If ``None``, all outdated packages are updated.

        :param ignore_packages:
            A list or set of unicode strings with package names to exclude from updating.

        :param unattended:
            If ``True`` suppress message dialogs and don't focus "Package Control Messages".

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :return:
            ``True``, if upgrade was completed.
            ``False``, if Package Control has been updated.
        """

        if packages is not None:
            if isinstance(packages, str):
                packages = {packages}
            elif not isinstance(packages, set):
                if not isinstance(packages, (list, tuple)):
                    raise TypeError("Argument 'packages' must be a string, list or set!")
                packages = set(packages)

        if ignore_packages is None:
            ignore_packages = set()
        elif isinstance(ignore_packages, str):
            ignore_packages = {ignore_packages}
        elif not isinstance(ignore_packages, set):
            if not isinstance(ignore_packages, (list, tuple)):
                raise TypeError("Argument 'ignore_packages' must be a string, list or set!")
            ignore_packages = set(ignore_packages)

        tasks = self.find_updates(packages, ignore_packages)
        if tasks is False:
            self.report_unavailable('upgrade', progress, unattended)
            return True

        if not tasks:
            # libraries are to be updated, even if no package is
            library_message = self.upgrade_libraries(progress)
            self.report_up_to_date('All specified packages up-to-date!', library_message, progress, unattended)
            return True

        return self.run_upgrade_tasks(tasks, progress, unattended)

    @exclusive
    def upgrade_libraries(self, progress=None):
        """
        Upgrade all outdated libraries, which are required by installed packages

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :return:
            A message describing the result or ``None``, if there was nothing to upgrade.
        """

        self.manager.download_failures.clear()
        libraries = self.manager.find_library_updates()
        if libraries:
            if progress:
                progress.set_label('Upgrading libraries...')

            if not self.manager.install_libraries(libraries=libraries, fail_early=False):
                message = 'Failed to upgrade libraries. See console for details.'
            elif len(libraries) == 1:
                message = 'Library {} successfully upgraded.'.format(next(iter(libraries)).name)
            else:
                message = '{} libraries successfully upgraded.'.format(len(libraries))
            console_write(message)
        else:
            message = None

        self.notification.refresh_libraries(self.manager)
        return message

    def report_unavailable(self, purpose, progress=None, unattended=False):
        """
        Report, that no packages are available, and why

        :param purpose:
            What packages are needed for, e.g. "installation" or "upgrade"

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :param unattended:
            If ``True`` suppress message dialogs.
        """

        report_result(
            'There are no packages available for {}'.format(purpose),
            self.manager.registry.failures,
            progress,
            dialog=not unattended,
            troubleshooting=True
        )

    def report_up_to_date(self, message, library_message=None, progress=None, unattended=False):
        """
        Report, that no package needed to be upgraded

        :param message:
            The message to display, if all sources were searched

        :param library_message:
            The result of ``upgrade_libraries()``

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :param unattended:
            If ``True`` suppress message dialogs.
        """

        if self.manager.registry.failures:
            message = 'No package updates found, but not all sources could be searched.'
        if self.held_back:
            message += ' Held back as too recent: {}.'.format(', '.join(sorted(self.held_back, key=str.lower)))
        if library_message:
            message += ' ' + library_message

        report_result(message, self.manager.get_failures(), progress, dialog=not unattended)

    def _report_tasks_result(self, message, libraries_installed, progress, unattended):
        """
        Report the result of installing or upgrading packages
        """

        if libraries_installed:
            failures = self.manager.download_failures
        else:
            message = '{}. Some libraries could not be installed.'.format(message.rstrip('. !'))
            failures = self.manager.get_failures()

        # a successful operation is only displayed in the status bar
        report_result(message, failures, progress, dialog=bool(failures) and not unattended)

    @exclusive
    def remove_packages(self, packages, progress=None, package_kind=''):
        """
        Removes packages.

        :param packages:
            A list or set of unicode strings with package names to remove.

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :param package_kind:
            A unicode string with an additional package attribute.
            (e.g.: `orphaned`, `incompatible`, ...)
        """

        if package_kind:
            package_kind += ' '

        if isinstance(packages, str):
            packages = {packages}
        elif not isinstance(packages, set):
            if not isinstance(packages, (list, tuple)):
                raise TypeError("Argument 'packages' must be a string, list or set!")
            packages = set(packages)

        # prevent predefined packages from being removed
        packages -= self.manager.predefined_packages()
        if not packages:
            message = 'There are no packages to remove'
            console_write(message)
            if progress:
                progress.finish(message)
            return

        num_packages = len(packages)
        if num_packages == 1:
            message = 'Removing {}package {}'.format(package_kind, list(packages)[0])
        else:
            message = 'Removing {} {}packages...'.format(num_packages, package_kind)
            console_write(message)

        if progress:
            progress.set_label(message)

        self.disable_packages({self.REMOVE: packages})
        time.sleep(0.7)

        deferred = set()
        num_success = 0

        try:
            for package in sorted(packages, key=lambda s: s.lower()):
                if progress:
                    progress.set_label('Removing {}package {}'.format(package_kind, package))
                result = self.manager.remove_package(package)
                if result is True:
                    num_success += 1
                    self.notification.discard({package})
                # do not re-enable package if operation is deferred to next start
                elif result is None:
                    deferred.add(package)

            required_libraries = self.manager.find_required_libraries()
            self.manager.cleanup_libraries(required_libraries=required_libraries)
            self.notification.refresh_libraries(self.manager)

            if num_packages == num_success:
                if num_packages > 1:
                    message = 'All {}packages successfully removed'.format(package_kind)
                else:
                    message = 'Package {} successfully removed'.format(list(packages)[0])
                console_write(message)
            else:
                message = '{} of {} {}packages successfully removed. '.format(
                    num_success, num_packages, package_kind)
                if deferred:
                    message += 'Restart Sublime Text to remove the remaining ones.'
                else:
                    message += 'See console for details.'
                console_write(message)

            if progress:
                progress.finish(message)

        finally:
            time.sleep(0.7)
            self.reenable_packages({self.REMOVE: packages - deferred})

    @exclusive
    def satisfy_packages(self, progress=None, unattended=False):
        """
        Install missing and remove orphaned packages.

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :param unattended:
            If ``True`` suppress message dialogs and don't focus "Package Control Messages".
        """

        self.manager.download_failures.clear()
        installed_packages = self.manager.installed_packages()
        found_packages = self.manager.list_packages()

        # find missing packages
        tasks = self.create_package_tasks(
            actions=(self.INSTALL, self.OVERWRITE),
            include_packages=installed_packages,
            found_packages=found_packages
        )

        if tasks:
            self.run_install_tasks(tasks, progress, unattended, package_kind='missing')

        # find all managed orphaned packages
        orphaned_packages = set(filter(self.manager.is_managed, found_packages - installed_packages))
        if orphaned_packages:
            self.remove_packages(orphaned_packages, progress, package_kind='orphaned')

        message = 'All packages satisfied!'
        failures = self.manager.get_failures()
        missing_packages = installed_packages - self.manager.list_packages() if failures else None
        if missing_packages:
            message = 'Unable to install missing packages: {}'.format(
                ', '.join(sorted(missing_packages, key=str.lower)))
        else:
            failures = Failures()

        # failed downloads have already been displayed while installing
        dialog = not unattended and bool(failures) and bool(self.manager.registry.failures)
        report_result(message, failures, progress, dialog=dialog)

    @exclusive
    def run_install_tasks(self, tasks, progress=None, unattended=False, package_kind=''):
        """
        Execute specified package install tasks

        :param tasks:
            A list or set of ``PackageInstallTask`` objects.

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :param unattended:
            If ``True`` suppress message dialogs and don't focus "Package Control Messages".

        :param package_kind:
            A unicode string with an additional package attribute.
            (e.g.: `missing`, ...)
        """

        tasks = self.drop_obsolete_tasks(tasks)
        if not tasks:
            if progress:
                progress.finish('All specified packages already installed!')
            return

        if package_kind:
            package_kind += ' '

        num_packages = len(tasks)
        if num_packages == 1:
            message = 'Installing {}package {}'.format(package_kind, tasks[0].package_name)
        else:
            message = 'Installing {} {}packages...'.format(num_packages, package_kind)
            console_write(message)

        if progress:
            progress.set_label(message)

        package_names = set(task.package_name for task in tasks)

        self.disable_packages({self.INSTALL: package_names})
        time.sleep(0.7)

        self.manager.download_failures.clear()
        num_success = 0

        try:
            for task in tasks:
                if progress:
                    progress.set_label('Installing {}package {}'.format(package_kind, task.package_name))
                result = self.install_package(task.package_name, unattended)
                if result is True:
                    num_success += 1
                # do not re-enable package if operation is deferred to next start
                elif result is None:
                    package_names.remove(task.package_name)

            required_libraries = self.manager.find_required_libraries()
            libraries_installed = self._install_required_libraries(tasks, required_libraries)
            self.manager.cleanup_libraries(required_libraries=required_libraries)
            self.notification.refresh_libraries(self.manager)

            if num_packages == num_success:
                if package_kind or num_packages > 1:
                    message = 'All {}packages successfully installed'.format(package_kind)
                else:
                    message = 'Package {} successfully installed'.format(tasks[0].package_name)
            else:
                message = '{} of {} {}packages successfully installed.'.format(
                    num_success, num_packages, package_kind)
                # restarting doesn't help, while the connection is broken
                if not self.manager.download_failures.is_network_failure:
                    message += ' Restart Sublime Text to attempt to install the remaining ones.'

            self._report_tasks_result(message, libraries_installed, progress, unattended)

        finally:
            time.sleep(0.7)
            self.reenable_packages({self.INSTALL: package_names})

    @exclusive
    def run_upgrade_tasks(self, tasks, progress=None, unattended=False):
        """
        Execute specified package update tasks

        :param tasks:
            A list or set of ``PackageInstallTask`` objects.

        :param progress:
            An ``ActivityIndicator`` object to use for status information.

        :param unattended:
            If ``True`` suppress message dialogs and don't focus "Package Control Messages".

        :return:
            ``True``, if upgrade was completed.
            ``False``, if Package Control has been updated.
        """

        tasks = self.drop_obsolete_tasks(tasks)
        if not tasks:
            if progress:
                progress.finish('All specified packages already upgraded or removed!')
            return True

        update_completed = True

        disable_packages = {
            self.INSTALL: set(),
            self.REMOVE: set(),
            self.UPGRADE: set(),
        }

        for task in tasks:
            name = task.package_name

            # If Package Control is being upgraded, just do that
            if name == 'Package Control':
                tasks = [task]
                disable_packages = {self.UPGRADE: {name}}
                update_completed = False
                break

            if name != task.available_name:
                # upgrade and rename package
                disable_packages[self.INSTALL].add(task.available_name)
                disable_packages[self.REMOVE].add(name)
            else:
                disable_packages[self.UPGRADE].add(name)

        num_packages = len(tasks)
        if num_packages == 1:
            message = 'Upgrading package {}'.format(tasks[0].package_name)
        else:
            message = 'Upgrading {} packages...'.format(num_packages)
            console_write(message)

        if progress:
            progress.set_label(message)

        self.disable_packages(disable_packages)
        time.sleep(0.7)

        self.manager.download_failures.clear()
        num_success = 0
        num_deferred = 0

        try:
            for task in tasks:
                package = task.package_name
                if progress:
                    progress.set_label('Upgrading package {}'.format(task.package_name))
                result = self.install_package(package, unattended)
                if result is True:
                    num_success += 1
                # do not re-enable package if operation is deferred to next start
                elif result is None:
                    num_deferred += 1
                    self.deferred_packages.add(task.available_name)
                    if package != task.available_name:
                        disable_packages[self.REMOVE].discard(package)
                        disable_packages[self.INSTALL].discard(task.available_name)
                    else:
                        disable_packages[self.UPGRADE].discard(package)

            required_libraries = self.manager.find_required_libraries()
            libraries_installed = self._install_required_libraries(tasks, required_libraries)
            self.manager.cleanup_libraries(required_libraries=required_libraries)
            self.notification.refresh_libraries(self.manager)

            if num_packages == num_success:
                if num_packages > 1:
                    message = 'All packages successfully upgraded'
                else:
                    message = 'Package {} successfully upgraded'.format(tasks[0].package_name)
            else:
                message = '{} of {} packages successfully upgraded. '.format(num_success, num_packages)
                if num_deferred:
                    message += 'Restart Sublime Text to attempt to upgrade the remaining ones.'
                else:
                    message += 'See console for details.'

            self._report_tasks_result(message, libraries_installed, progress, unattended)

        finally:
            time.sleep(0.7)
            self.reenable_packages(disable_packages)

        return update_completed

    def _install_required_libraries(self, tasks, required_libraries):
        """
        Install or upgrade the libraries required after having installed or upgraded packages

        :return:
            A boolean indicating if the libraries are properly installed
        """

        # recent releases of packages may require recent releases of libraries
        recent = set()
        if self.skip_min_age:
            for task in filter(self.is_recent, tasks):
                recent |= self.manager.get_libraries(task.available_name)

        success = True
        if recent:
            recent &= required_libraries
            required_libraries = required_libraries - recent
            with self._package_release_policy():
                success = self.manager.install_libraries(libraries=recent, fail_early=False)

        return self.manager.install_libraries(libraries=required_libraries, fail_early=False) and success

    def is_recent(self, task):
        """
        :param task:
            A ``PackageInstallTask`` object.

        :return:
            ``True``, if the release of the task is younger than "min_release_age"
        """

        release = task.available_release
        return release is not None and not self.manager.release_policy.is_mature(release)

    def _package_release_policy(self):
        """
        A context, which applies ``skip_min_age``
        """

        policy = ReleaseAgePolicy() if self.skip_min_age else self.manager.release_policy
        return self.manager.restrict_releases(policy)

    def drop_obsolete_tasks(self, tasks):
        """
        Skip packages, which have been installed, upgraded or removed since tasks were
        created, e.g. by an automatic upgrade, while a quick panel was displaying them.

        :param tasks:
            A list or set of ``PackageInstallTask`` objects.

        :return:
            A list of ``PackageInstallTask`` objects, which still need to be executed.
        """

        found_packages = self.manager.list_packages()

        def is_obsolete(task):
            if task.action == self.INSTALL:
                return task.package_name in found_packages
            if task.package_name not in found_packages:
                return True
            # pulling twice does no harm
            if task.action == self.PULL:
                return False
            # Note: `PackageVersion` can't be compared with `None`
            return str(self.installed_version(task.package_name)) != str(task.package_version)

        obsolete = {task for task in tasks if is_obsolete(task)}
        if obsolete:
            console_write(
                'Skipping already installed, upgraded or removed packages: %s',
                ', '.join(sorted(task.package_name for task in obsolete))
            )
        return [task for task in tasks if task not in obsolete]

    def installed_version(self, package_name):
        """
        :return:
            The ``PackageVersion`` of an installed package or ``None``, if not available.
        """

        return parse_version(self.manager.get_metadata(package_name).get('version'))

    def install_package(self, package_name, unattended=False):
        """
        Install or upgrade a single package and remove it from pending updates

        :return:
            The result of ``PackageManager.install_package()``
        """

        with self._package_release_policy():
            result = self.manager.install_package(package_name, unattended)
        if result is True:
            self.notification.discard({package_name})
        return result

    def find_updates(self, packages=None, ignore_packages=None):
        """
        Search packages, which can be upgraded. Disabled ones are ignored.

        Pending updates, which are not found anymore, are removed from notification,
        as packages may have been upgraded by other means (e.g.: ``git pull``).

        :param packages:
            A set of package names to search updates for or ``None`` for all.

        :param ignore_packages:
            A set of package names to exclude from searching.

        :return:
            A list of ``PackageInstallTask`` objects on success.
            ``False``, if no packages are available upstream, most likely a connection error.
        """

        ignore_packages = (ignore_packages or set()) | self.ignored_packages()
        tasks = self.create_package_tasks(
            actions=(self.PULL, self.UPGRADE),
            include_packages=packages,
            ignore_packages=ignore_packages
        )
        if tasks is not False:
            if self.held_back:
                console_write(
                    'Holding back updates of packages, until they are old enough: %s',
                    ', '.join(sorted(self.held_back, key=str.lower))
                )
            up_to_date = self.notification.pending - ignore_packages
            if packages is not None:
                up_to_date.intersection_update(packages)
            self.notification.discard(up_to_date - {task.package_name for task in tasks})

        return tasks

    def create_package_tasks(self, actions, include_packages=None, ignore_packages=None, found_packages=None):
        """
        Makes tasks.

        :param actions:
            A list or tuple of actions to include packages by. Valid actions include:
            `install`, `upgrade`, `downgrade`, `reinstall`, `overwrite`,
            `pull` and `none`. `pull` and `none` are for Git and Hg repositories.
            `pull` is present when incoming changes are detected,
            where as `none` is selected if no commits are available. `overwrite`
            is for packages that do not include version information via the
            `package-metadata.json` file.

        :param include_packages:
            A list/set of package names to return tasks for or ``None`` for all.

        :param ignore_packages:
            A list/set of package names that should not be returned in the list

        :param found_packages:
            A list/set of package names found on filesystem to be used for task creation.
            It primarily exists to re-use existing data for optimization purposes.
            If ``None`` is provided, a list is created internally.

        :return:
            A list of ``PackageInstallTask`` objects on success.
            ``False``, if no packages are available upstream, most likely a connection error.
        """

        tasks = []
        self.held_back = set()

        available_packages = self.manager.registry.get_package_names()
        if not available_packages:
            return False

        if found_packages is None:
            found_packages = self.manager.list_packages()

        # VCS package updates
        ignore_vcs_packages = self.PULL not in actions
        if not ignore_vcs_packages:
            ignore_vcs_packages = self.manager.settings.get('ignore_vcs_packages', False)

        executor = futures.ThreadPoolExecutor(max_workers=10)
        vcs_futures = []

        def create_vcs_task(upgrader, package_name):
            if not upgrader.incoming():
                return None
            return PackageInstallTask(self.PULL, package_name, upgrader=upgrader)

        # packages to upgrade
        for package_name in found_packages:
            if include_packages is not None and package_name not in include_packages:
                continue
            if ignore_packages and package_name in ignore_packages:
                continue

            # VCS package updates
            upgrader = self.manager.instantiate_upgrader(package_name)
            if upgrader:
                if self.PULL not in actions:
                    continue
                if ignore_vcs_packages is True:
                    continue
                if isinstance(ignore_vcs_packages, list) and package_name in ignore_vcs_packages:
                    continue

                vcs_futures.append(executor.submit(create_vcs_task, upgrader, package_name))
                continue

            # if a package was renamed, new name is to be used to lookup update info
            with self._package_release_policy():
                update_info = self.manager.get_package_update(package_name)
            package_version = self.installed_version(package_name)
            if package_version and self.UPGRADE in actions:
                latest = self.manager.registry.get_package(package_name)
                if latest and PackageVersion(latest['releases'][0]['version']) > package_version and (
                    update_info is None
                    or PackageVersion(update_info['releases'][0]['version']) <= package_version
                ):
                    self.held_back.add(package_name)

            if update_info is None:
                continue

            if package_version:
                version = PackageVersion(update_info['releases'][0]['version'])
                if version > package_version:
                    action = self.UPGRADE
                elif version < package_version:
                    action = self.DOWNGRADE
                else:
                    action = self.REINSTALL
            else:
                action = self.OVERWRITE

            if action in actions:
                tasks.append(PackageInstallTask(action, package_name, package_version, update_info))

        # add results from vcs upgraders
        vcs_futures = futures.wait(vcs_futures)
        for future in vcs_futures.done:
            task = future.result()
            if task:
                tasks.append(task)

        # packages to install
        if self.INSTALL in actions:
            for update_info in self.manager.registry.get_packages():
                package_name = update_info["name"]
                if package_name in found_packages:
                    continue
                if include_packages is not None and package_name not in include_packages:
                    continue
                if ignore_packages and package_name in ignore_packages:
                    continue
                tasks.append(PackageInstallTask(self.INSTALL, package_name, update_info=update_info))

        tasks.sort(key=lambda task: task.package_name.lower())
        return tasks

    def render_quick_panel_items(self, tasks):
        """
        Create a list of quick panel items for specified tasks.

        :param tasks:
            A ``PackageInstallTask`` object.

        :returns:
            A list of ``QuickPanelItem`` objects if supported or a list of
            lists of three unicode strings (name, description, extra) otherwise.
        """

        items = []

        for task in tasks:
            action = task.action
            if action == self.INSTALL or action == self.REINSTALL:
                extra = ' v{}'.format(task.available_version)
            elif action == self.DOWNGRADE or action == self.UPGRADE:
                extra = ' to v{} from v{}'.format(task.available_version, task.package_version)
            elif action == self.OVERWRITE:
                extra = ' v{} with v{}'.format(task.package_version, task.available_version)
            elif action == self.PULL:
                extra = ' with {}'.format(task.upgrader.cli_name)
            else:
                action = ''
                extra = ''

            final_line = action + extra

            warning = ''
            if self.is_recent(task):
                warning = '\u26a0 less than {} hours old'.format(self.manager.release_policy.min_age_hours)

            if USE_QUICK_PANEL_ITEM:
                description = '<em>{}</em>'.format(html.escape(task.package_description))

                if final_line:
                    final_line = '<em>{}</em>'.format(html.escape(final_line))

                if warning:
                    final_line += ' <strong>{}</strong>'.format(warning)

                homepage_link = text.html_link(task.package_homepage)
                if homepage_link:
                    if final_line:
                        final_line += ' '
                    final_line += homepage_link

                annotation = ''
                if isinstance(task.last_modified, str):
                    try:
                        # strip time as it is not of interrest and to be permissive with repos,
                        # which don't provide full timestamp.
                        date, _ = task.last_modified.split(' ', 1)
                        annotation = datetime.strptime(date, '%Y-%m-%d').strftime('Updated on %a %b %d, %Y')
                    except ValueError:
                        pass

                items.append(sublime.QuickPanelItem(task.package_name, [description, final_line], annotation))

            else:
                homepage_display = re.sub(r'^https?://', '', task.package_homepage)
                if warning:
                    final_line += ' ' + warning
                if final_line and homepage_display:
                    final_line += ' '
                final_line += homepage_display

                items.append([task.package_name, task.package_description, final_line])

        return items

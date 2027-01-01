import time
from unittest import mock

from .. import automatic_upgrader, package_tasks
from ..library import Library, list_all
from ..operation_lock import OperationLock
from ..package_tasks import PackageTaskRunner
from ._fakes import OLD, PYTHON, SandboxTestCase, archive, fake_runner, package, release


class CreateTasksTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.add_packed('downgrade', {}, version='3.0.0')
        self.add_packed('overwrite', {})
        self.add_packed('reinstall', {}, version='2.0.0')
        self.add_packed('unavailable', {}, version='1.0.0')
        self.add_packed('Upgrade', {}, version='1.0.0')

    def runner(self, **settings):
        names = ('downgrade', 'install', 'overwrite', 'reinstall', 'Upgrade')
        manager = self.manager([package(name, release('2.0.0', OLD)) for name in names], **settings)
        return fake_runner(manager, mock.Mock())

    def tasks(self, runner, actions, **kwargs):
        return [(task.action, task.package_name) for task in runner.create_package_tasks(actions, **kwargs)]

    def test_installed_version_is_invalid(self):
        runner = self.runner()
        self.add_packed('overwrite', {}, version='not a version')
        self.assertEqual(
            [(runner.OVERWRITE, 'overwrite')],
            self.tasks(runner, [runner.OVERWRITE], include_packages=['overwrite'])
        )

    def test_actions(self):
        runner = self.runner()
        actions = [runner.DOWNGRADE, runner.INSTALL, runner.OVERWRITE, runner.REINSTALL, runner.UPGRADE]
        # tasks are sorted by package name
        self.assertEqual(
            [(action, 'Upgrade' if action == 'upgrade' else action) for action in actions],
            self.tasks(runner, actions)
        )
        for action in actions:
            self.assertEqual([action], [task.action for task in runner.create_package_tasks([action])])

    def test_filters(self):
        runner = self.runner()
        actions = (runner.INSTALL, runner.UPGRADE)
        self.assertEqual([('install', 'install')], self.tasks(runner, actions, include_packages={'install'}))
        self.assertEqual([('upgrade', 'Upgrade')], self.tasks(runner, actions, ignore_packages={'install'}))
        self.assertEqual([('install', 'install')], self.tasks(runner, actions, ignore_packages={'Upgrade'}))

    def test_empty_filter_matches_nothing(self):
        runner = self.runner()
        runner.notification.pending = set()
        actions = (runner.INSTALL, runner.OVERWRITE, runner.UPGRADE)
        for empty in (set(), []):
            self.assertEqual([], self.tasks(runner, actions, include_packages=empty))
            self.assertEqual([], runner.find_updates(empty))

    def test_task_information(self):
        runner = self.runner()
        task, = runner.create_package_tasks([runner.UPGRADE])
        self.assertEqual('1.0.0', str(task.package_version))
        self.assertEqual('2.0.0', str(task.available_version))
        self.assertEqual('Upgrade', task.available_name)

    def test_renamed_package(self):
        runner = self.runner()
        self.add_packed('old', {}, version='1.0.0')
        packages = runner.manager.registry.packages
        packages['old'] = packages['install']
        task, = runner.create_package_tasks([runner.UPGRADE], include_packages={'old'})
        self.assertEqual(('old', 'install'), (task.package_name, task.available_name))

    def test_no_packages_available(self):
        runner = fake_runner(self.manager(), mock.Mock())
        self.assertIs(False, runner.create_package_tasks([runner.UPGRADE]))

    def test_vcs_packages(self):
        self.add_unpacked('ahead', {'.git/config': ''})
        self.add_unpacked('up-to-date', {'.git/config': ''})

        def upgrader(name):
            if name not in ('ahead', 'up-to-date'):
                return None
            return mock.Mock(incoming=lambda: name == 'ahead')

        for expected, setting in (
            (['ahead'], False),
            (['ahead'], ['up-to-date']),
            ([], ['ahead']),
            ([], True),
        ):
            runner = self.runner(ignore_vcs_packages=setting)
            runner.manager.instantiate_upgrader = upgrader
            self.assertEqual([('pull', name) for name in expected], self.tasks(runner, [runner.PULL]))
            self.assertEqual([('upgrade', 'Upgrade')], self.tasks(runner, [runner.UPGRADE]))


class RunTasksTests(SandboxTestCase):

    """
    Install, upgrade and remove packages including all side effects

    :ivar disabled:
        A dict of processed packages and all packages being ignored in the meantime
    """

    def setUp(self):
        super().setUp()
        self.patch(time, 'sleep', lambda seconds: None)
        self.show_message = mock.Mock()
        self.patch(package_tasks, 'show_message', self.show_message)
        self.progress = mock.Mock()
        self.disabled = {}

    def runner(self, *packages, **settings):
        manager = self.manager(packages, **settings)

        def spy(function):
            def wrapper(name, *args):
                self.disabled[name] = list(self.preferences.get('ignored_packages', []))
                return function(name, *args)
            return wrapper

        manager.install_package = spy(manager.install_package)
        manager.remove_package = spy(manager.remove_package)
        runner = PackageTaskRunner(manager, mock.Mock(pending=set()))
        runner.operation_lock = OperationLock()
        runner.backup_and_reset_settings = mock.Mock()
        return runner

    def available(self, name, content=None, version='2.0.0'):
        """
        :param content:
            The files of the package or ``None`` to let downloads fail.
        """

        info = release(version, OLD)
        info['url'] = 'https://example.com/{}.zip'.format(name)
        if content is not None:
            self.downloads[info['url']] = archive(content)
        return package(name, info)

    def assert_enabled(self):
        self.assertEqual([], self.preferences.get('ignored_packages', []))
        self.assertEqual([], self.pc_settings.get('in_process_packages', []))

    def final_message(self):
        self.assertEqual(1, self.progress.finish.call_count)
        return self.progress.finish.call_args[0][0]

    def test_install(self):
        runner = self.runner(self.available('a', {'a.py': ''}), self.available('b', {'b.py': ''}))
        runner.install_packages(['a', 'b'], progress=self.progress)
        self.assertEqual({'a', 'b'}, runner.manager.list_packages())
        self.assertEqual(['a', 'b'], self.pc_settings['installed_packages'])
        self.assertEqual({'a': ['a', 'b'], 'b': ['a', 'b']}, self.disabled)
        self.assert_enabled()
        self.assertEqual('All packages successfully installed', self.final_message())

    def test_install_nothing(self):
        for packages, message in (
            ([], 'There are no packages available for installation'),
            ([self.available('a')], 'All specified packages already installed!'),
        ):
            self.progress.reset_mock()
            self.show_message.reset_mock()
            self.add_packed('a', {}, version='2.0.0')
            self.runner(*packages).install_packages('a', progress=self.progress)
            self.assertEqual(message, self.final_message())
            self.assertEqual(1, self.show_message.call_count)
            self.runner(*packages).install_packages('a', unattended=True)
            self.assertEqual(1, self.show_message.call_count)
        self.assertEqual({}, self.disabled)

    def test_failure_is_not_reported_as_success(self):
        self.add_packed('upgrade', {}, version='1.0.0')
        runner = self.runner(self.available('install'), self.available('upgrade'))
        for function in (runner.install_packages, runner.upgrade_packages):
            self.progress.reset_mock()
            function(progress=self.progress, packages=None)
            self.assertTrue(self.final_message().startswith('0 of 1 packages successfully'))

    def test_unexpected_error_does_not_abort_other_packages(self):
        self.add_packed('c', {}, version='1.0.0')
        self.add_packed('d', {}, version='1.0.0')
        runner = self.runner(*[self.available(name, {name + '.py': ''}) for name in 'abcd'])
        extract = runner.manager._common_folder

        def broken(name, *args):
            if name in ('a', 'c'):
                raise RuntimeError('broken')
            return extract(name, *args)

        with mock.patch.object(runner.manager, '_common_folder', broken):
            runner.install_packages(['a', 'b'], progress=self.progress)
            self.assertEqual({'b', 'c', 'd'}, runner.manager.list_packages())
            runner.upgrade_packages(['c', 'd'])
        self.assertEqual('2.0.0', str(runner.installed_version('d')))
        self.assertEqual('1.0.0', str(runner.installed_version('c')))
        self.assert_enabled()

    def test_failure_does_not_affect_other_packages(self):
        runner = self.runner(self.available('a'), self.available('b', {'b.py': ''}))
        runner.install_packages(['a', 'b'], progress=self.progress)
        self.assertEqual({'b'}, runner.manager.list_packages())
        self.assert_enabled()
        self.assertTrue(self.final_message().startswith('1 of 2 packages successfully installed.'))

    def test_exception_does_not_leave_packages_disabled(self):
        self.add_packed('a', {}, version='1.0.0')
        runner = self.runner(self.available('a', {}))
        runner.manager.install_package = runner.manager.remove_package = mock.Mock(side_effect=ZeroDivisionError)
        for function in (runner.upgrade_packages, runner.remove_packages):
            with self.assertRaises(ZeroDivisionError):
                function('a')
            self.assert_enabled()

    def test_upgrade(self):
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('b', {}, version='1.0.0')
        self.add_packed('c', {}, version='2.0.0')
        runner = self.runner(*[self.available(name, {'new.py': ''}) for name in 'abc'])
        self.assertTrue(runner.upgrade_packages(ignore_packages='b', progress=self.progress))
        self.assertEqual({'a': ['a']}, self.disabled)
        self.assertIn('new.py', self.read_packed('a'))
        self.assertNotIn('new.py', self.read_packed('b'))
        self.assert_enabled()
        self.assertEqual('Package a successfully upgraded', self.final_message())
        self.assertEqual([('pre_upgrade', 'a', '1.0.0'), ('post_upgrade', 'a', '2.0.0')], self.events)

    def test_disabled_packages_are_not_upgraded(self):
        self.preferences['ignored_packages'] = ['a']
        self.add_packed('a', {}, version='1.0.0')
        runner = self.runner(self.available('a', {}))
        self.assertTrue(runner.upgrade_packages(progress=self.progress))
        self.assertEqual({}, self.disabled)
        self.assertEqual('All specified packages up-to-date!', self.final_message())

    def test_deferred_packages_stay_disabled(self):
        for function in ('install_packages', 'upgrade_packages'):
            if function == 'upgrade_packages':
                self.add_packed('a', {}, version='1.0.0')
                self.add_packed('b', {}, version='1.0.0')
            runner = self.runner(self.available('a', {}), self.available('b', {}))
            install_package = runner.manager.install_package
            runner.manager.install_package = lambda name, *args: None if name == 'a' else install_package(name, *args)
            getattr(runner, function)(['a', 'b'])
            self.assertIn('b', runner.manager.list_packages())
            self.assertEqual(['a'], self.preferences['ignored_packages'], function)
            self.assertEqual(['a'], self.pc_settings['in_process_packages'], function)
            self.preferences.clear()
            self.pc_settings.clear()

    def test_deferred_automatic_upgrade_asks_for_restart(self):
        show_message = mock.Mock()
        patcher = mock.patch.object(automatic_upgrader, 'show_message', show_message, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ('a', 'B', 'c'):
            self.add_packed(name, {}, version='1.0.0')
        runner = self.runner(*[self.available(name, {}) for name in ('a', 'B', 'c')])
        install_package = runner.manager.install_package
        runner.manager.install_package = lambda name, *args: None if name != 'c' else install_package(name, *args)
        strategy = automatic_upgrader.InstallUpdates(mock.Mock())
        self.assertTrue(strategy.run(runner, self.progress))
        show_message.assert_called_once_with(
            'Sublime Text needs to be restarted to complete pending package operations on "%s".',
            'a", "B'
        )

        # nothing left to do
        show_message.reset_mock()
        runner = self.runner(self.available('c', {}))
        self.assertTrue(strategy.run(runner, self.progress))
        show_message.assert_not_called()

    def test_package_control_is_upgraded_on_its_own(self):
        # the plugin is unloaded and therefore can't continue with other packages
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('Package Control', {}, version='1.0.0')
        runner = self.runner(self.available('a', {}), self.available('Package Control', {}))
        self.assertFalse(runner.upgrade_packages())
        self.assertEqual({'Package Control': ['Package Control']}, self.disabled)
        self.assertTrue(runner.upgrade_packages())
        self.assertIn('a', self.disabled)

    def test_upgrade_renamed_package(self):
        self.add_packed('old', {}, version='1.0.0')
        runner = self.runner(self.available('new', {}))
        packages = runner.manager.registry.packages
        packages['old'] = packages['new']
        runner.upgrade_packages()
        self.assertEqual({'old': ['new', 'old']}, self.disabled)
        self.assertEqual({'new'}, runner.manager.list_packages())
        self.assert_enabled()
        self.assertEqual({('remove', 'old', '1.0.0'), ('install', 'new', '2.0.0')}, set(self.events))

    def test_libraries_are_installed_and_removed(self):
        runner = self.runner(self.available('a', {
            '.python-version': PYTHON, 'dependencies.json': '{"*": {"*": ["foo"]}}',
        }))
        runner.manager.registry.libraries['foo'] = {'name': 'foo', 'releases': [release('1.0.0', OLD)]}
        self.downloads['https://example.com/1.0.0.zip'] = archive({'all/foo.py': ''})
        runner.install_packages('a')
        self.assertEqual({Library('foo', PYTHON)}, list_all())
        runner.remove_packages('a')
        self.assertEqual(set(), list_all())

    def test_remove(self):
        self.pc_settings['installed_packages'] = ['a', 'b']
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('b', {}, version='1.0.0')
        runner = self.runner()
        runner.remove_packages(['a'], progress=self.progress)
        self.assertEqual({'b'}, runner.manager.list_packages())
        self.assertEqual(['b'], self.pc_settings['installed_packages'])
        self.assertEqual({'a': ['a']}, self.disabled)
        self.assert_enabled()
        self.assertEqual('Package a successfully removed', self.final_message())

    def test_predefined_packages_are_not_removed(self):
        self.resources['Packages/b/Package Control.sublime-settings'] = '{"installed_packages": ["b"]}'
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('b', {}, version='1.0.0')
        runner = self.runner()
        runner.remove_packages(['a', 'b'], progress=self.progress)
        self.assertEqual({'b'}, runner.manager.list_packages())
        self.assertEqual('Package a successfully removed', self.final_message())

        self.progress.reset_mock()
        self.disabled.clear()
        runner.remove_packages(['b'], progress=self.progress)
        self.assertEqual({'b'}, runner.manager.list_packages())
        self.assertEqual({}, self.disabled)
        self.assertEqual('There are no packages to remove', self.final_message())

    def test_failed_removal_is_not_reported_as_success(self):
        self.add_packed('a', {}, version='1.0.0')
        self.add_packed('b', {}, version='1.0.0')
        runner = self.runner()
        remove_package = runner.manager.remove_package
        for result, hint in ((False, 'See console for details.'),
                             (None, 'Restart Sublime Text to remove the remaining ones.')):
            runner.manager.remove_package = lambda name: result
            self.progress.reset_mock()
            runner.remove_packages('a', progress=self.progress)
            self.assertEqual('0 of 1 packages successfully removed. ' + hint, self.final_message())
            self.preferences.clear()
            self.pc_settings.clear()

        runner.manager.remove_package = lambda name: name != 'a' and remove_package(name)
        self.progress.reset_mock()
        runner.remove_packages(['a', 'b'], progress=self.progress)
        self.assertTrue(self.final_message().startswith('1 of 2 packages successfully removed.'))
        self.assertEqual({'a'}, runner.manager.list_packages())

    def test_satisfy_packages(self):
        self.pc_settings['installed_packages'] = ['installed', 'missing']
        self.add_packed('installed', {}, version='1.0.0')
        self.add_packed('orphaned', {}, version='1.0.0')
        self.add_packed('unmanaged', {})
        runner = self.runner(self.available('missing', {}), self.available('other', {}))
        runner.satisfy_packages()
        self.assertEqual({'installed', 'missing', 'unmanaged'}, runner.manager.list_packages())
        self.assertEqual(['installed', 'missing'], self.pc_settings['installed_packages'])
        self.assert_enabled()

    def test_nothing_to_install(self):
        runner = self.runner(self.available('other', {}))
        runner.install_packages([])
        runner.upgrade_packages([])
        self.assertEqual(set(), runner.manager.list_packages())

    def test_satisfy_without_installed_packages(self):
        self.pc_settings['installed_packages'] = []
        runner = self.runner(self.available('other', {}))
        runner.satisfy_packages()
        self.assertEqual(set(), runner.manager.list_packages())

    def test_invalid_arguments(self):
        runner = self.runner()
        for function in (runner.install_packages, runner.upgrade_packages, runner.remove_packages):
            with self.assertRaises(TypeError):
                function(1)

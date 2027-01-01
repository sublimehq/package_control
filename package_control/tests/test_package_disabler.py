import os
from unittest import mock

import sublime

from .. import package_disabler
from ..package_disabler import PackageDisabler
from ..settings import pc_settings_filename, preferences_filename
from ._fakes import FakeSettings, SandboxTestCase

PLAIN_TEXT = 'Packages/Text/Plain text.tmLanguage'


class DisablerTestCase(SandboxTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.multiple(
            PackageDisabler,
            default_color_schemes={'color_scheme': 'Default.sublime-color-scheme'},
            default_themes={'theme': 'Default.sublime-theme'},
            global_color_schemes={},
            global_themes={},
            color_scheme_packages={},
            theme_packages={},
            view_color_schemes={},
            view_syntaxes={},
            refcount=0
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # Note: Don't modify `sublime.View` itself, as it is used by other plugins.
        self.views = {}
        window = mock.Mock()
        window.views = lambda: list(self.views.values())
        window.panels = lambda: []
        api = mock.Mock(wraps=sublime)
        api.windows = lambda: [window]
        api.View = self.views.__getitem__
        patcher = mock.patch.object(package_disabler, 'sublime', api)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.show_error = mock.Mock()
        self.patch(package_disabler, 'show_error', self.show_error)

    def add_view(self, view_id, **settings):
        view = mock.Mock()
        view.id = lambda: view_id
        view.is_valid = lambda: view_id in self.views
        view.settings = lambda settings=FakeSettings(settings): settings
        self.views[view_id] = view
        return view.settings()

    @property
    def ignored(self):
        return self.preferences.get('ignored_packages', [])

    @property
    def in_process(self):
        return self.pc_settings.get('in_process_packages', [])


class IgnoredPackagesTests(DisablerTestCase):
    def setUp(self):
        super().setUp()
        self.preferences['ignored_packages'] = ['Vintage']

    def test_disable_and_enable_by_user(self):
        # names are accepted in various formats
        for names in ('a', ['a'], ('a',), {'a'}):
            self.assertEqual({'a'}, PackageDisabler.disable_packages({PackageDisabler.DISABLE: names}))
            self.assertEqual(['a', 'Vintage'], self.ignored)
            # must not be enabled when starting ST
            self.assertEqual([], self.in_process)
            PackageDisabler.reenable_packages({PackageDisabler.ENABLE: names})
            self.assertEqual(['Vintage'], self.ignored)
        self.assertEqual([], self.events)

    def test_nothing_to_disable(self):
        self.pc_settings['in_process_packages'] = ['b']
        for actions in ({}, {PackageDisabler.DISABLE: set()}, {PackageDisabler.REMOVE: set()}):
            self.assertEqual(set(), PackageDisabler.disable_packages(actions))
            self.assertEqual(['Vintage'], self.ignored)
            self.assertEqual(['b'], self.in_process)
        self.assertEqual([], self.saved_settings)

    def test_several_actions(self):
        self.preferences['ignored_packages'] = ['a', 'b', 'Vintage']
        self.pc_settings['in_process_packages'] = ['a', 'b']
        PackageDisabler.disable_packages({PackageDisabler.DISABLE: 'a', PackageDisabler.REMOVE: 'c'})
        self.assertEqual(['a', 'b', 'c', 'Vintage'], self.ignored)
        # packages disabled by user must not be enabled when starting ST
        self.assertEqual(['b', 'c'], self.in_process)

    def test_temporarily_disabled_packages(self):
        for action, events in (
            (PackageDisabler.INSTALL, ['install']),
            (PackageDisabler.UPGRADE, ['pre_upgrade', 'post_upgrade']),
            (PackageDisabler.REMOVE, ['remove']),
        ):
            self.add_packed('a', {}, version='1.0.0')
            self.events.clear()
            self.assertEqual({'a'}, PackageDisabler.disable_packages({action: 'a'}))
            self.assertEqual(['a', 'Vintage'], self.ignored)
            # enables package after restarting ST, if operation is interrupted
            self.assertEqual(['a'], self.in_process)
            PackageDisabler.reenable_packages({action: 'a'})
            self.assertEqual(['Vintage'], self.ignored)
            self.assertEqual([], self.in_process)
            self.assertEqual([(event, 'a', '1.0.0') for event in events], self.events)

    def test_packages_with_malformed_metadata(self):
        for content in (b'{', b'\xff', b'[]', b'null'):
            self.add_unpacked('a', {'package-metadata.json': content})
            self.events.clear()
            for function in (PackageDisabler.disable_packages, PackageDisabler.reenable_packages):
                function({PackageDisabler.UPGRADE: 'a'})
            self.assertEqual(['Vintage'], self.ignored)
            self.assertEqual(
                [('pre_upgrade', 'a', 'unknown version'), ('post_upgrade', 'a', 'unknown version')], self.events
            )

    def test_upgrade_keeps_package_disabled_by_user(self):
        actions = {PackageDisabler.UPGRADE: {'a', 'Vintage'}}
        self.assertEqual({'a'}, PackageDisabler.disable_packages(actions))
        self.assertEqual(['a'], self.in_process)
        PackageDisabler.reenable_packages(actions)
        self.assertEqual(['Vintage'], self.ignored)
        self.assertNotIn('Vintage', [package for _, package, _ in self.events])

    def test_installed_or_removed_package_does_not_stay_disabled(self):
        for action in (PackageDisabler.INSTALL, PackageDisabler.REMOVE):
            self.preferences['ignored_packages'] = ['Vintage']
            PackageDisabler.disable_packages({action: 'Vintage'})
            PackageDisabler.reenable_packages({action: 'Vintage'})
            self.assertEqual([], self.ignored, action)

    def test_deferred_package_stays_disabled(self):
        PackageDisabler.disable_packages({PackageDisabler.UPGRADE: {'a', 'b'}})
        PackageDisabler.reenable_packages({PackageDisabler.UPGRADE: {'a'}})
        self.assertEqual(['b', 'Vintage'], self.ignored)
        self.assertEqual(['b'], self.in_process)

    def test_disabling_deferred_package_prevents_it_from_being_enabled(self):
        PackageDisabler.disable_packages({PackageDisabler.UPGRADE: {'a'}})
        PackageDisabler.disable_packages({PackageDisabler.DISABLE: {'a'}})
        PackageDisabler.reenable_packages({PackageDisabler.UPGRADE: {'a'}})
        self.assertEqual(['a', 'Vintage'], self.ignored)
        self.assertEqual([], self.in_process)

    def test_combined_actions(self):
        actions = {
            PackageDisabler.INSTALL: {'new'},
            PackageDisabler.REMOVE: {'old'},
            PackageDisabler.UPGRADE: {'a', 'Vintage'},
        }
        self.assertEqual({'new', 'old', 'a'}, PackageDisabler.disable_packages(actions))
        self.assertEqual(['a', 'new', 'old', 'Vintage'], self.ignored)
        self.assertEqual(['a', 'new', 'old'], self.in_process)
        PackageDisabler.reenable_packages(actions)
        self.assertEqual(['Vintage'], self.ignored)
        self.assertEqual([], self.in_process)

    def test_settings_are_saved_only_if_changed(self):
        self.assertEqual(set(), PackageDisabler.disable_packages({PackageDisabler.DISABLE: 'Vintage'}))
        self.assertEqual([], self.saved_settings)
        PackageDisabler.disable_packages({PackageDisabler.DISABLE: 'a'})
        self.assertEqual([preferences_filename()], self.saved_settings)

    def test_settings_are_saved_before_package_is_reloaded(self):
        # otherwise reloading Package Control prevents them from being saved
        PackageDisabler.disable_packages({PackageDisabler.UPGRADE: 'a'})
        self.saved_settings.clear()
        PackageDisabler.reenable_packages({PackageDisabler.UPGRADE: 'a'})
        self.assertEqual([pc_settings_filename(), preferences_filename()], self.saved_settings)

    def test_enabling_always_saves_package_control_settings(self):
        # `installed_packages` was modified without being saved
        PackageDisabler.reenable_packages({PackageDisabler.INSTALL: 'a'})
        self.assertEqual([pc_settings_filename()], self.saved_settings)


class RestoreSettingsTests(DisablerTestCase):

    """
    Resources of disabled packages must not be used, but restored after upgrading them
    """

    ACTIONS = {PackageDisabler.UPGRADE: {'a'}}

    def setUp(self):
        super().setUp()
        self.resources.update({
            'Packages/a/A.sublime-color-scheme': '',
            'Packages/User/A.sublime-color-scheme': '',
            'Packages/a/A.sublime-theme': '',
            'Packages/b/B.sublime-color-scheme': '',
            'Packages/b/B.sublime-theme': '',
        })
        self.add_unpacked('a', {'A.sublime-syntax': ''})
        self.preferences['color_scheme'] = 'Packages/a/A.sublime-color-scheme'
        self.preferences['theme'] = 'A.sublime-theme'

    def upgrade(self):
        PackageDisabler.disable_packages(self.ACTIONS)
        PackageDisabler.reenable_packages(self.ACTIONS)

    def restore(self):
        """
        Call the function, which is delayed by ``PackageDisabler.reenable_packages()``
        """

        self.assertEqual([PackageDisabler.restore_settings], self.timeouts)
        self.timeouts.pop()()

    def test_color_scheme_and_theme(self):
        self.upgrade()
        self.assertEqual('Default.sublime-color-scheme', self.preferences['color_scheme'])
        self.assertEqual('Default.sublime-theme', self.preferences['theme'])
        self.saved_settings.clear()
        self.restore()
        self.assertEqual('Packages/a/A.sublime-color-scheme', self.preferences['color_scheme'])
        self.assertEqual('A.sublime-theme', self.preferences['theme'])
        self.assertEqual([preferences_filename()], self.saved_settings)
        self.assertEqual([], self.show_error.mock_calls)

    def test_resources_of_other_packages_are_kept(self):
        self.preferences['color_scheme'] = 'B.sublime-color-scheme'
        self.preferences['theme'] = 'B.sublime-theme'
        PackageDisabler.disable_packages(self.ACTIONS)
        self.assertEqual('B.sublime-color-scheme', self.preferences['color_scheme'])
        self.assertEqual('B.sublime-theme', self.preferences['theme'])

    def test_missing_resources_are_not_restored(self):
        self.upgrade()
        del self.resources['Packages/a/A.sublime-color-scheme']
        del self.resources['Packages/a/A.sublime-theme']
        self.restore()
        self.assertEqual('Default.sublime-color-scheme', self.preferences['color_scheme'])
        self.assertEqual('Default.sublime-theme', self.preferences['theme'])
        self.assertEqual(2, self.show_error.call_count)

    def test_removed_or_disabled_packages_are_not_restored(self):
        for action in (PackageDisabler.REMOVE, PackageDisabler.DISABLE):
            self.preferences['color_scheme'] = 'A.sublime-color-scheme'
            PackageDisabler.disable_packages({action: 'a'})
            PackageDisabler.reenable_packages({action: 'a'})
            self.assertEqual([], self.timeouts)
            self.assertEqual('Default.sublime-color-scheme', self.preferences['color_scheme'])

    def test_view_specific_settings(self):
        view = self.add_view(1, syntax='Packages/a/A.sublime-syntax', color_scheme='A.sublime-color-scheme')
        other = self.add_view(2, syntax='Packages/b/B.sublime-syntax', color_scheme='B.sublime-color-scheme')
        settings = other.copy()
        self.upgrade()
        self.assertEqual({'syntax': PLAIN_TEXT}, view)
        self.restore()
        self.assertEqual(
            {'syntax': 'Packages/a/A.sublime-syntax', 'color_scheme': 'A.sublime-color-scheme'}, view
        )
        self.assertEqual(settings, other)

    def test_missing_syntax_is_not_restored(self):
        view = self.add_view(1, syntax='Packages/a/A.sublime-syntax')
        self.upgrade()
        os.remove(os.path.join(self.package_path('a'), 'A.sublime-syntax'))
        self.restore()
        self.assertEqual(PLAIN_TEXT, view['syntax'])

    def test_overlapping_upgrades_are_restored_once_by_the_last_one(self):
        self.upgrade()
        self.upgrade()
        first, last = self.timeouts
        first()
        self.assertEqual('Default.sublime-theme', self.preferences['theme'])
        last()
        self.assertEqual('A.sublime-theme', self.preferences['theme'])


class IndexerTests(DisablerTestCase):
    ACTIONS = {PackageDisabler.UPGRADE: {'a'}}

    def test_indexer_is_paused_while_upgrading(self):
        for settings in ({}, {'index_files': True}):
            self.preferences.clear()
            self.preferences.update(settings)
            PackageDisabler.disable_packages(self.ACTIONS)
            self.assertIs(False, self.preferences['index_files'])
            PackageDisabler.reenable_packages(self.ACTIONS)
            self.assertIs(False, self.preferences['index_files'])
            self.timeouts.pop()()
            self.assertIs(True, self.preferences['index_files'])

    def test_indexer_disabled_by_user_is_not_enabled(self):
        self.preferences['index_files'] = False
        PackageDisabler.disable_packages(self.ACTIONS)
        PackageDisabler.reenable_packages(self.ACTIONS)
        self.timeouts.pop()()
        self.assertIs(False, self.preferences['index_files'])

    def test_resumes_after_restart(self):
        PackageDisabler.disable_packages(self.ACTIONS)
        # ST or Package Control was restarted before upgrade was completed
        self.assertTrue(PackageDisabler.resume_indexer())
        self.assertIs(True, self.preferences['index_files'])
        self.assertIn(preferences_filename(), self.saved_settings)
        self.assertFalse(PackageDisabler.resume_indexer())


class ResourceTests(SandboxTestCase):
    def test_find_color_scheme_packages(self):
        self.resources.update({
            'Packages/a/A.tmTheme': '',
            'Packages/User/Color Schemes/A.sublime-color-scheme': '',
            'Packages/b/B.tmTheme': '',
        })
        for name in ('A.tmTheme', 'A.sublime-color-scheme', 'Packages/a/A.tmTheme'):
            self.assertEqual(('A', {'a', 'User'}), package_disabler.find_color_scheme_packages(name))
        self.assertEqual(('C', set()), package_disabler.find_color_scheme_packages('C.tmTheme'))

    def test_resource_exists(self):
        self.add_packed('a', {'sub/A.sublime-syntax': ''})
        self.assertTrue(package_disabler.resource_exists('Packages/a/sub/A.sublime-syntax'))
        for path in ('Packages/a/A.sublime-syntax', 'Packages/b/A.sublime-syntax', 'Packages/a', 'a/A.sublime-syntax'):
            self.assertFalse(package_disabler.resource_exists(path))

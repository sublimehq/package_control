import unittest
from unittest import mock

from .. import settings
from ._fakes import FakeSettings


class ListSettingTests(unittest.TestCase):
    def test_load(self):
        for expected, value in (
            (set(), None),
            (set(), []),
            ({'a', 'b'}, ['a', 'b', 'a']),
            # wrong types accidentally assigned by users
            ({'abc'}, 'abc'),
            (set(), 1),
            (set(), {'a': 1}),
            ({'a'}, ['a', None, 1, ['b']]),
        ):
            self.assertEqual(expected, settings.load_list_setting({'name': value}, 'name'))
        self.assertEqual(set(), settings.load_list_setting({}, 'name'))

    def save(self, *args):
        values = FakeSettings()
        with mock.patch.object(settings, 'sublime') as api:
            result = settings.save_list_setting(values, 'file', 'name', *args)
        self.assertEqual([mock.call.save_settings('file')] if result else [], api.mock_calls)
        return values.get('name')

    def test_save(self):
        self.assertEqual(['a', 'B', 'c'], self.save({'c', 'a', 'B'}))
        self.assertEqual(['a'], self.save({'a'}, {'a', 'b'}))
        self.assertEqual([], self.save(set(), {'a'}))

    def test_unchanged_setting_is_not_saved(self):
        for new_value, old_value in (({'a', 'b'}, {'b', 'a'}), (['a', 'b'], ['b', 'a'])):
            self.assertIsNone(self.save(new_value, old_value))

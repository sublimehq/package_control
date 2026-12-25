import unittest
from unittest import mock

import sublime

from .. import events
from ._fakes import UnsharedLock, WorkerLock, patch_in_this_thread


class EventsTests(unittest.TestCase):
    QUERIES = {
        events.INSTALL: events.install,
        events.PRE_UPGRADE: events.pre_upgrade,
        events.POST_UPGRADE: events.post_upgrade,
        events.REMOVE: events.remove,
    }

    def setUp(self):
        # don't notify other plugins
        tracker = sublime.load_settings('Package Control Tests Events')
        for event_type in self.QUERIES:
            tracker.set(event_type, {})
        self.timeouts = []
        for patcher in (
            mock.patch.object(events, '__tracker', tracker),
            mock.patch.object(events, '__lock', UnsharedLock(getattr(events, '__lock'))),
            patch_in_this_thread(sublime, 'set_timeout_async', lambda *args: self.timeouts.append(args)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def active(self, package):
        return {event_type: query(package) for event_type, query in self.QUERIES.items() if query(package)}

    def test_event_is_active_until_cleared(self):
        for event_type in self.QUERIES:
            self.assertEqual({}, self.active('a'))
            events.add(event_type, 'a', '1.0.0')
            events.add(event_type, 'b', '2.0.0')
            self.assertEqual({event_type: '1.0.0'}, self.active('a'))
            self.assertEqual({event_type: '2.0.0'}, self.active('b'))
            events.clear(event_type, 'b')
            self.assertEqual({event_type: '1.0.0'}, self.active('a'))
            self.assertEqual({}, self.active('b'))
            events.clear(event_type, 'a')

    def test_main_thread_does_not_wait_for_workers(self):
        events.add(events.INSTALL, 'a', '1.0.0')
        with mock.patch.object(events, '__lock', WorkerLock(getattr(events, '__lock').lock)):
            self.assertEqual({events.INSTALL: '1.0.0'}, self.active('a'))
            events.clear(events.INSTALL, 'a', future=True)

    def test_clear_in_future(self):
        # gives plugins time to load after being installed
        events.add(events.INSTALL, 'a', '1.0.0')
        events.clear(events.INSTALL, 'a', future=True)
        self.assertEqual('1.0.0', events.install('a'))
        (clear, delay), = self.timeouts
        self.assertEqual(5000, delay)
        clear()
        self.assertFalse(events.install('a'))

    def test_unknown_event(self):
        for function in (lambda: events.add('unknown', 'a', '1.0.0'), lambda: events.clear('unknown', 'a')):
            with self.assertRaises(KeyError):
                function()

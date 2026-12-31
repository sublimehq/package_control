import json

from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class IncompatibleSourcePriorityTests(RegistryTestCase):

    def test_incompatible_source_does_not_hide_compatible_one(self):
        def record(name, version, **kwargs):
            return package(name, dict(release(version, OLD), **kwargs))

        def compatible(name):
            return record(name, '1.0.0')

        def incompatible(name):
            return record(name, '2.0.0', platforms=['amiga'])

        other = 'https://example.com/other.json'
        included = 'https://example.com/included.json'
        low = [compatible('repository'), compatible('both'), compatible('include'), compatible('channel')]
        high = [incompatible('repository'), record('both', '0.5.0'), incompatible('neither')]
        self.add_repository(REPOSITORY, *high, libraries=high, includes=[included])
        self.add_repository(included, incompatible('include'), libraries=[incompatible('include')])
        self.add_repository(other, *low[:2], libraries=low[:2], includes=['./other-included.json'])
        self.add_repository('https://example.com/other-included.json', low[2], libraries=low[2:3])
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org/high', 'https://example.org/low'],
            'packages_cache': {
                'https://example.org/high': [incompatible('channel')],
                'https://example.org/low': [compatible('channel'), incompatible('neither')],
            },
            'libraries_cache': {
                'https://example.org/high': [incompatible('channel')],
                'https://example.org/low': [compatible('channel'), incompatible('neither')],
            },
        }).encode('utf-8')

        registry = self.registry([CHANNEL], [REPOSITORY, other])
        names = {'repository', 'both', 'include', 'channel'}
        self.assertEqual(names, registry.get_package_names())
        self.assertEqual(names, registry.get_library_names())
        self.assertEqual({'neither'}, registry.unavailable_packages)
        self.assertEqual({'neither'}, registry.unavailable_libraries)
        # priority of compatible records is kept
        self.assertEqual('0.5.0', registry.get_package('both')['releases'][0]['version'])
        self.assertEqual('0.5.0', registry.get_library('both')['releases'][0]['version'])

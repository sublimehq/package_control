import json

from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class ChannelCachePrecedenceTests(RegistryTestCase):

    def test_cached_records_win_over_repositories_of_their_channel(self):
        def record(name, version):
            return package(name, release(version, OLD))

        def cache(channel, **content):
            self.downloads[channel] = json.dumps(dict({'schema_version': '4.0.0'}, **content)).encode('utf-8')

        uncached = 'https://example.com/uncached.json'
        other_channel = 'https://example.com/other-channel.json'
        names = ('listed', 'user', 'other')
        # listed by the channel before the cached one
        records = [record(name, '2.0.0') for name in names[:1]]
        self.add_repository(uncached, *records, libraries=records)
        records = [record('user', '3.0.0')]
        self.add_repository(REPOSITORY, *records, libraries=records)
        cached = [record(name, '1.0.0') for name in names[:2]]
        cache(
            CHANNEL,
            repositories=[uncached, 'https://example.org/cached'],
            packages_cache={'https://example.org/cached': cached},
            libraries_cache={'https://example.org/cached': cached},
        )
        # the order of channels is kept
        records = [record('other', '2.0.0')]
        cache(other_channel, repositories=[uncached + '.other'])
        self.add_repository(uncached + '.other', *records, libraries=records)
        low = 'https://example.com/low-channel.json'
        cache(
            low,
            repositories=['https://example.org/low'],
            packages_cache={'https://example.org/low': [record('other', '1.0.0')]},
            libraries_cache={'https://example.org/low': [record('other', '1.0.0')]},
        )

        registry = self.registry([CHANNEL, other_channel, low], [REPOSITORY])
        for name, version in (('listed', '1.0.0'), ('user', '3.0.0'), ('other', '2.0.0')):
            self.assertEqual(version, registry.get_package(name)['releases'][0]['version'])
            self.assertEqual(version, registry.get_library(name)['releases'][0]['version'])

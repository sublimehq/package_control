import json

from ..providers import channel_provider
from ._registry import CHANNEL, RegistryTestCase, package


class MissingPackageAuthorTests(RegistryTestCase):

    def test_channel_authors(self):
        records = [package('a', authors=['x', 'y']), package('b', author='z')]
        for schema_version, libraries_key in (('3.0.0', 'dependencies_cache'), ('4.0.0', 'libraries_cache')):
            self.downloads[CHANNEL] = json.dumps({
                'schema_version': schema_version,
                'repositories': ['https://example.org'],
                'packages_cache': {'https://example.org': records},
                libraries_key: {'https://example.org': records},
            }).encode('utf-8')
            provider = channel_provider.ChannelProvider(CHANNEL, {})
            for found in (provider.get_packages(), provider.get_libraries()):
                self.assertEqual([['x', 'y'], 'z'], [record['author'] for record in found])

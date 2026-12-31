import json

from ._registry import CHANNEL, RegistryTestCase, package


class RelativeChannelCacheKeysTests(RegistryTestCase):

    def test_channel_relative_cache_keys(self):
        repository = 'https://example.com/packages.json'
        for repo_url, cache_key in (
            ('./packages.json', repository),
            (repository, './packages.json'),
            ('./packages.json', './packages.json'),
            ('https://raw.github.com/user/repo', 'https://raw.githubusercontent.com/user/repo'),
        ):
            del self.requests[:]
            self.downloads[CHANNEL] = json.dumps({
                'schema_version': '4.0.0',
                'repositories': [repo_url],
                'packages_cache': {cache_key: [package('a')]},
                'libraries_cache': {cache_key: [package('b')]},
            }).encode('utf-8')
            registry = self.registry([CHANNEL])
            self.assertEqual({'a'}, registry.get_package_names(), repo_url)
            self.assertEqual({'b'}, registry.get_library_names(), repo_url)
            self.assertEqual([CHANNEL], self.requests)

import json

from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class SourceUrlWhitespaceTests(RegistryTestCase):

    def test_whitespace_around_source_urls(self):
        self.add_repository(REPOSITORY, package('a'))
        self.add_repository('https://example.com/listed.json', package('listed'))
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': [' https://example.com/listed.json\n', ' https://example.org '],
            'packages_cache': {' https://example.org ': [package('cached')]},
        }).encode('utf-8')
        registry = self.registry(['\t' + CHANNEL + ' '], [' ' + REPOSITORY + '\r\n'])
        self.assertEqual({'a', 'cached', 'listed'}, registry.get_package_names())
        self.assertEqual('https://example.org', registry.get_package('cached')['source'])

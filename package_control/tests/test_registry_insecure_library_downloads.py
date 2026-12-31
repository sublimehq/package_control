import json

from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class InsecureLibraryDownloadsTests(RegistryTestCase):

    def test_insecure_library_releases_require_hash(self):
        def library(name, url, **kwargs):
            return package(name, dict(release('1.0.0', OLD), url=url, **kwargs))

        libraries = [
            library('plain', 'http://example.com/a.whl'),
            library('upper', 'HTTP://example.com/a.whl', sha256=''),
            library('hashed', 'http://example.com/a.whl', sha256='0' * 64),
            library('secure', 'https://example.com/a.whl'),
            library('relative', './a.whl'),
            package(
                'mixed',
                dict(release('2.0.0', OLD), url='http://example.com/a.whl'),
                release('1.0.0', OLD)
            ),
        ]
        self.add_repository('http://example.org/repository.json', libraries=libraries[-2:-1])
        self.add_repository(REPOSITORY, libraries=libraries[:-2] + libraries[-1:])
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
            'libraries_cache': {'https://example.org': [library('cached', 'http://example.com/a.whl')]},
        }).encode('utf-8')
        registry = self.registry([CHANNEL], [REPOSITORY, 'http://example.org/repository.json'])
        self.assertEqual({'hashed', 'secure', 'mixed'}, registry.get_library_names())
        self.assertEqual(['1.0.0'], [r['version'] for r in registry.get_library('mixed')['releases']])
        self.assertEqual({'plain', 'upper', 'relative', 'cached'}, registry.unavailable_libraries)

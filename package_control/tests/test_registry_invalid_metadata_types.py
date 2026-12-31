import json

from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class InvalidMetadataTypesTests(RegistryTestCase):

    def test_badly_typed_values_do_not_affect_others(self):
        broken = [
            package(5),
            package(['b']),
            package('int-version', release('1.0.0', OLD), dict(release('1.0.0', OLD), version=5)),
            package('int-sublime-text', dict(release('1.0.0', OLD), sublime_text=3000)),
            package('int-date', dict(release('1.0.0', OLD), date=2000)),
        ]
        libraries = [
            package(5),
            package('int-version', dict(release('1.0.0', OLD), version=5)),
            package('int-python-versions', dict(release('1.0.0', OLD), python_versions=38)),
        ]
        others = [package('first'), package('last', previous_names=['old', 1, ['x']])]
        self.add_repository(REPOSITORY, *(broken + others), libraries=libraries + others)
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
            'packages_cache': {'https://example.org': broken + others},
            'libraries_cache': {'https://example.org': libraries + others},
        }).encode('utf-8')
        for registry in (self.registry([CHANNEL]), self.registry(repositories=[REPOSITORY])):
            # the well typed release of "int-version" is kept, a badly typed date is replaced
            self.assertEqual({'first', 'int-date', 'int-version', 'last'}, registry.get_package_names())
            self.assertEqual('1970-01-01 00:00:00', registry.get_package('int-date')['releases'][0]['date'])
            self.assertEqual({'first', 'last'}, registry.get_library_names())
            self.assertEqual('last', registry.get_package('old')['name'])

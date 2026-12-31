from ._fakes import OLD, release
from ._registry import REPOSITORY, RegistryTestCase, package


class LibraryVersionFilteringTests(RegistryTestCase):

    def test_library_prereleases_are_optional(self):
        versions = ('1.9.0', '1.11.0-foo', '2.0.0b1', '1.10.0')
        self.add_repository(REPOSITORY, libraries=[package('a', *[release(version, OLD) for version in versions])])
        for setting, expected in (
            (False, ['1.10.0', '1.9.0']),
            (['b'], ['1.10.0', '1.9.0']),
            (['a'], ['2.0.0b1', '1.11.0-foo', '1.10.0', '1.9.0']),
            (True, ['2.0.0b1', '1.11.0-foo', '1.10.0', '1.9.0']),
        ):
            registry = self.registry(repositories=[REPOSITORY], install_prereleases=setting)
            self.assertEqual({'a'}, registry.get_library_names(), setting)
            self.assertEqual(expected, [r['version'] for r in registry.get_library('a')['releases']])

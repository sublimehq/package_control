from ._fakes import OLD, release
from ._registry import REPOSITORY, RegistryTestCase, package


class PreviousNamesTakeoverTests(RegistryTestCase):

    def test_published_packages_are_not_renamed(self):
        other = 'https://example.com/other.json'
        previous_names = ['published', 'incompatible', 'broken', 'gone']
        self.add_repository(REPOSITORY, package('a', previous_names=previous_names), package('b', previous_names='a'))
        self.add_repository(
            other,
            package('published'),
            package('incompatible', dict(release('1.0.0', OLD), platforms=['amiga'])),
            {'name': 'broken', 'releases': []}
        )
        registry = self.registry(repositories=[REPOSITORY, other])
        for name in ('a', 'b', 'published'):
            self.assertEqual(name, registry.get_package(name)['name'])
        self.assertIsNone(registry.get_package('incompatible'))
        self.assertIsNone(registry.get_package('broken'))
        self.assertEqual({'gone': 'a'}, registry.renamed_packages)

from ._registry import REPOSITORY, RegistryTestCase, package


class RelativeReadmeUrlsTests(RegistryTestCase):

    def test_relative_readme_urls(self):
        self.add_repository(
            REPOSITORY,
            package('a', readme='./docs/a.md'),
            package('b', readme='https://raw.github.com/user/repo/main/readme.md')
        )
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual('https://example.com/docs/a.md', registry.get_package('a')['readme'])
        self.assertEqual(
            'https://raw.githubusercontent.com/user/repo/main/readme.md',
            registry.get_package('b')['readme']
        )

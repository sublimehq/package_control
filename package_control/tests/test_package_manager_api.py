import json

from ..package_registry import PackageRegistry, default_channel
from ..providers import channel_provider, repository_provider
from ._fakes import OLD, SandboxTestCase, release

CHANNEL = 'https://example.com/channel.json'
REPOSITORY = 'https://example.com/repository.json'


class LegacyApiTests(SandboxTestCase):

    """
    Methods of ``PackageManager``, which other packages may rely on
    """

    def setUp(self):
        super().setUp()
        for module in (channel_provider, repository_provider):
            self.patch(module, 'http_get', self.http_get)

    def manager(self, **settings):
        manager = super().manager()
        manager.settings = dict({'channels': [], 'repositories': []}, **settings)
        manager.registry = PackageRegistry(manager.settings)
        return manager

    def add(self, url, **content):
        self.downloads[url] = json.dumps(dict(content, schema_version='4.0.0')).encode('utf-8')

    def test_available_packages_and_libraries(self):
        self.add(
            REPOSITORY,
            packages=[{'name': 'b', 'releases': [release('1.0.0', OLD)]},
                      {'name': 'A', 'releases': [release('2.0.0', OLD)]}],
            libraries=[{'name': 'Lib_Name', 'releases': [release('1.0.0', OLD)]}],
        )
        manager = self.manager(repositories=[REPOSITORY])
        self.assertIsNone(manager.fetch_available())
        self.assertEqual([REPOSITORY], self.requests)

        packages = manager.list_available_packages()
        self.assertEqual({'A', 'b'}, set(packages))
        self.assertEqual('2.0.0', packages['A']['releases'][0]['version'])

        libraries = manager.list_available_libraries()
        self.assertEqual(['lib_name'], list(libraries))
        self.assertEqual('Lib_Name', libraries['lib_name']['name'])
        self.assertEqual([REPOSITORY], self.requests)

    def test_available_packages_are_fetched_on_demand(self):
        self.add(REPOSITORY, packages=[{'name': 'a', 'releases': [release('1.0.0', OLD)]}])
        self.assertEqual(['a'], list(self.manager(repositories=[REPOSITORY]).list_available_packages()))

    def test_list_repositories(self):
        self.add(CHANNEL, repositories=['./relative.json', 'https://example.org/packages.json'])
        self.add(default_channel(), repositories=['https://example.org/default.json'])
        manager = self.manager(
            channels=[
                ' ' + CHANNEL,
                'https://example.com/missing.json',
                'https://packagecontrol.io/channel.json',
                'https://sublime.wbond.net/channel.json',
            ],
            repositories=[' https://example.net/own.json '],
        )
        self.assertEqual(
            [
                'https://example.net/own.json',
                'https://example.com/relative.json',
                'https://example.org/packages.json',
                'https://example.org/default.json',
            ],
            manager.list_repositories()
        )
        # the sources are fetched once only
        requests = list(self.requests)
        self.assertEqual(len(set(requests)), len(requests))
        manager.list_available_packages()
        manager.list_repositories()
        self.assertEqual(requests, self.requests)
        self.assertEqual([' https://example.net/own.json '], manager.settings['repositories'])

    def test_mapped_name(self):
        manager = self.manager(package_name_map={'a': 'b'})
        self.assertEqual(('b', 'c'), (manager.get_mapped_name('a'), manager.get_mapped_name('c')))

    def test_select_releases(self):
        releases = [
            release('2.0.0-beta', OLD),
            release('1.0.0', OLD),
            dict(release('3.0.0', OLD), sublime_text='<3000'),
            dict(release('4.0.0', OLD), platforms=['amiga']),
        ]
        self.assertEqual(releases[1:2], self.manager().select_releases('a', releases))
        for setting in (True, ['a']):
            manager = self.manager(install_prereleases=setting)
            self.assertEqual(releases[:2], manager.select_releases('a', releases))

import json
import time
from unittest import mock

from ..downloaders.downloader_exception import DownloaderException
from ..package_registry import PackageRegistry
from ..providers import channel_provider, repository_provider
from ._fakes import OLD, SandboxTestCase, archive, fake_runner, release

CHANNEL = 'https://example.com/channel.json'
REPOSITORY = 'https://example.com/repository.json'


def package(name, *releases, **kwargs):
    return dict({'name': name, 'releases': list(releases or [release('1.0.0', OLD)])}, **kwargs)


class RegistrySourcesTests(SandboxTestCase):

    """
    Malformed or unavailable sources must not affect others
    """

    def setUp(self):
        super().setUp()
        for module in (channel_provider, repository_provider):
            self.patch(module, 'http_get', self.http_get)

    def registry(self, channels=(), repositories=(), **settings):
        return PackageRegistry(dict(settings, channels=list(channels), repositories=list(repositories)))

    def add_repository(self, url=REPOSITORY, *packages, **content):
        content = dict({'schema_version': '4.0.0', 'packages': packages}, **content)
        self.downloads[url] = json.dumps(content).encode('utf-8')

    def names(self, **kwargs):
        return self.registry(repositories=[REPOSITORY], **kwargs).get_package_names()

    def test_channel(self):
        self.add_repository('https://example.com/uncached.json', package('uncached'))
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['./uncached.json', 'https://example.org'],
            'packages_cache': {'https://example.org': [package('cached')]},
        }).encode('utf-8')
        self.assertEqual({'cached', 'uncached'}, self.registry([CHANNEL]).get_package_names())
        # packages of the cache are not requested separately
        self.assertEqual([CHANNEL, 'https://example.com/uncached.json'], self.requests)

    def test_sources_are_requested_once(self):
        self.add_repository(REPOSITORY, package('a'))
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual([], self.requests)
        for _ in range(2):
            self.assertEqual({'a'}, registry.get_package_names())
            self.assertEqual('a', registry.get_package('a')['name'])
            self.assertIsNone(registry.get_package('b'))
        self.assertEqual([REPOSITORY], self.requests)

    def test_failed_sources(self):
        self.add_repository(REPOSITORY, package('a'))
        for content in (None, b'{', b'\xff', b'[]', b'{}', b'{"schema_version": "4.0.0"}', b'{"schema_version": "x"}'):
            self.downloads.pop('https://example.com/failed.json', None)
            if content is not None:
                self.downloads['https://example.com/failed.json'] = content
            sources = ['https://example.com/failed.json', REPOSITORY]
            for channels in ([], ['https://example.com/failed.json']):
                registry = self.registry(channels=channels, repositories=sources)
                self.assertEqual({'a'}, registry.get_package_names(), content)

    def test_offline(self):
        def http_get(*args):
            raise DownloaderException('offline')

        for module in (channel_provider, repository_provider):
            self.patch(module, 'http_get', http_get)
        registry = self.registry([CHANNEL], [REPOSITORY])
        self.assertEqual(set(), registry.get_package_names())
        self.assertEqual([], registry.get_packages())

    def test_recursive_includes(self):
        self.add_repository(REPOSITORY, package('a'), includes=['./b.json'])
        self.add_repository('https://example.com/b.json', package('b'), includes=['./c.json'])
        # circular include
        self.add_repository('https://example.com/c.json', package('c'), includes=['./repository.json'])
        self.assertEqual({'a', 'b', 'c'}, self.names())
        self.assertEqual(3, len(self.requests))

    def test_broken_packages(self):
        self.add_repository(
            REPOSITORY,
            package('a'),
            {'releases': [release('1.0.0', OLD)]},
            {'name': 'no releases'},
            {'name': 'no url', 'releases': [{'version': '1.0.0'}]},
            package('b')
        )
        self.assertEqual({'a', 'b'}, self.names())

    def test_invalid_names_do_not_affect_others(self):
        for name in ('../a', 'a/b', 'a\\b', 'C:', 'a?', 'a*', '<a>', 'a|b', 'a"'):
            packages = [package('first'), package(name), package('last')]
            self.add_repository(REPOSITORY, *packages, libraries=packages)
            self.downloads[CHANNEL] = json.dumps({
                'schema_version': '4.0.0',
                'repositories': ['https://example.org'],
                'packages_cache': {'https://example.org': packages},
                'libraries_cache': {'https://example.org': packages},
            }).encode('utf-8')
            for registry in (self.registry([CHANNEL]), self.registry(repositories=[REPOSITORY])):
                self.assertEqual({'first', 'last'}, registry.get_package_names(), name)
                self.assertEqual({'first', 'last'}, registry.get_libray_names(), name)

            provider = repository_provider.RepositoryProvider(REPOSITORY, {})
            self.assertEqual([name], [name for name, _ in provider.get_broken_packages()])
            self.assertEqual([name], [name for name, _ in provider.get_broken_libraries()])
            self.assertEqual([], list(provider.get_failed_sources()))

    def test_renamed_packages(self):
        self.add_repository(
            REPOSITORY,
            package('a', previous_names=['b', 'c']),
            package('d', previous_names='e'),
            package('incompatible', dict(release('1.0.0', OLD), platforms=['amiga']), previous_names=['f'])
        )
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual({'a', 'd'}, registry.get_package_names())
        for name, previous_name in (('a', 'a'), ('a', 'b'), ('a', 'c'), ('d', 'e')):
            self.assertEqual(name, registry.get_package(previous_name)['name'])
        self.assertIsNone(registry.get_package('f'))

    def test_upgrade_renamed_package(self):
        self.patch(time, 'sleep', lambda seconds: None)
        self.pc_settings['installed_packages'] = ['old']
        self.add_packed('old', {'old.py': ''}, version='1.0.0')
        # left by a previous installation
        self.add_unpacked('new', {'a.txt': 'new'})
        self.add_unpacked('old', {'a.txt': 'old'})
        self.downloads['https://example.com/2.0.0.zip'] = archive({'new.py': ''})
        self.add_repository(REPOSITORY, package('new', release('2.0.0', OLD), previous_names=['old']))
        manager = self.manager()
        manager.registry = self.registry(repositories=[REPOSITORY])

        self.assertTrue(fake_runner(manager, mock.Mock(pending=set())).upgrade_packages())
        self.assertIn('new.py', self.read_packed('new'))
        self.assertEqual({'new'}, manager.list_packages())
        self.assertEqual({'a.txt': b'new'}, self.read_unpacked('new'))
        self.assertEqual(['new'], self.pc_settings['installed_packages'])

    def test_incompatible_releases(self):
        self.add_repository(
            REPOSITORY,
            package('platform', dict(release('1.0.0', OLD), platforms=['amiga'])),
            package('version', dict(release('1.0.0', OLD), sublime_text='<3000')),
            package('outdated', dict(release('2.0.0', OLD), sublime_text='<3000'), release('1.0.0', OLD))
        )
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual({'outdated'}, registry.get_package_names())
        self.assertEqual({'platform', 'version'}, registry.unavailable_packages)
        self.assertEqual(['1.0.0'], [r['version'] for r in registry.get_package('outdated')['releases']])

    def test_releases_are_sorted_and_prereleases_optional(self):
        versions = ('1.9.0', '2.0.0-beta1', '1.10.0')
        self.add_repository(REPOSITORY, package('a', *[release(version, OLD) for version in versions]))
        for setting, expected in (
            (False, ['1.10.0', '1.9.0']),
            (['b'], ['1.10.0', '1.9.0']),
            (['a'], ['2.0.0-beta1', '1.10.0', '1.9.0']),
            (True, ['2.0.0-beta1', '1.10.0', '1.9.0']),
        ):
            registry = self.registry(repositories=[REPOSITORY], install_prereleases=setting)
            self.assertEqual(expected, [r['version'] for r in registry.get_package('a')['releases']])

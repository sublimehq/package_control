import json
import time
from unittest import mock

import sublime

from .. import cache, package_registry
from ..clients import json_api_client
from ..downloaders.downloader_exception import DownloaderException
from ..downloaders.rate_limit_exception import RateLimitSkipException
from ..package_registry import DEFAULT_CHANNEL, PackageRegistry, default_channel
from ..providers import channel_provider, repository_provider
from ._fakes import OLD, PYTHON, SandboxTestCase, archive, fake_runner, release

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

    def test_failed_sources_are_reported(self):
        messages = []
        self.patch(package_registry, 'console_write', lambda message, *args: messages.append(str(message)))
        patcher = mock.patch.dict(cache._channel_repository_cache, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        def http_get(url, *args):
            if url.startswith('https://api.example.com/'):
                raise RateLimitSkipException('api.example.com')
            if url.endswith('/silent.json'):
                raise DownloaderException('connection refused')
            return self.http_get(url, *args)

        self.patch(repository_provider, 'http_get', http_get)
        self.add_repository(REPOSITORY, package('a'))
        sources = [
            'https://example.com/missing.json',
            'https://example.com/silent.json',
            'https://api.example.com/1.json',
            'https://api.example.com/2.json',
            REPOSITORY,
        ]
        # a new PackageManager fetches again, but must not flood the console
        for _ in range(2):
            registry = self.registry(repositories=sources, cache_length=300)
            self.assertEqual({'a'}, registry.get_package_names())
        self.assertEqual([
            'HTTP error 404 downloading https://example.com/missing.json',
            'Skipping api.example.com due to rate limit.',
            'https://example.com/silent.json: connection refused',
        ], sorted(messages))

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

    def test_remote_sources_must_not_refer_to_local_files(self):
        def local(name, url):
            return package(name, dict(release('1.0.0', OLD), url=url))

        self.add_repository('file:///secret/repository.json', package('secret'))
        records = [package('a'), local('b', 'file:///secret/b.zip'), local('c', ' FILE://localhost/secret/c.zip')]
        self.add_repository(
            REPOSITORY,
            *records,
            libraries=records,
            includes=['file:///secret/repository.json']
        )
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['file:///secret/repository.json', 'file:///cached', 'https://example.org'],
            'packages_cache': {'file:///cached': [package('cached')], 'https://example.org': records},
            'libraries_cache': {'file:///cached': [package('cached')], 'https://example.org': records},
        }).encode('utf-8')
        for registry in (self.registry([CHANNEL]), self.registry(repositories=[REPOSITORY])):
            self.assertEqual({'a'}, registry.get_package_names())
            self.assertEqual({'a'}, registry.get_library_names())
        self.assertEqual([CHANNEL, REPOSITORY], self.requests)

    def test_local_sources_may_refer_to_local_files(self):
        repository = 'file:///local/repository.json'
        channel = 'file:///local/channel.json'
        records = [
            package('relative', dict(release('1.0.0', OLD), url='./relative.zip')),
            package('absolute', dict(release('1.0.0', OLD), url='file:///other/absolute.zip')),
        ]
        self.add_repository(repository, *records, includes=['./included.json'])
        self.add_repository('file:///local/included.json', package('included'))
        self.downloads[channel] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['./repository.json', 'file:///cached'],
            'packages_cache': {'file:///cached': [package('cached')]},
        }).encode('utf-8')
        for registry, names in (
            (self.registry([channel]), {'relative', 'absolute', 'included', 'cached'}),
            (self.registry(repositories=[repository]), {'relative', 'absolute', 'included'}),
        ):
            self.assertEqual(names, registry.get_package_names())
            url = registry.get_package('relative')['releases'][0]['url']
            self.assertEqual('file:///local/relative.zip', url)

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

    def test_invalid_includes(self):
        self.add_repository(REPOSITORY, package('a'), includes=[None, [], {}, 5, './b.json'])
        self.add_repository('https://example.com/b.json', package('b'))
        for debug in (False, True):
            names = self.names(debug=debug, channels=['https://example.com/missing.json'])
            self.assertEqual({'a', 'b'}, names, debug)

    def test_library_homepage(self):
        def library(name):
            return dict(package(name, release('1.0.0', OLD)), homepage='https://example.org/' + name)

        self.add_repository(REPOSITORY, libraries=[library('listed')])
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
            'libraries_cache': {'https://example.org': [library('cached')]},
        }).encode('utf-8')
        registry = self.registry([CHANNEL], [REPOSITORY])
        for name in ('listed', 'cached'):
            self.assertEqual('https://example.org/' + name, registry.get_library(name)['homepage'])

    def test_invalid_details(self):
        self.add_repository(
            REPOSITORY,
            dict(package('number', release('1.0.0', OLD)), details=5),
            dict(package('list', release('1.0.0', OLD)), details=['https://github.com/user/repo']),
            {'details': {}, 'releases': [release('1.0.0', OLD)]},
            package('b')
        )
        self.assertEqual({'number', 'list', 'b'}, self.names())
        self.assertIsNone(self.registry(repositories=[REPOSITORY]).get_package('number')['details'])

    def test_insecure_library_releases_are_reported_once(self):
        messages = []
        self.patch(package_registry, 'console_write', lambda message, *args: messages.append(str(message)))
        patcher = mock.patch.dict(cache._channel_repository_cache, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        url = 'http://example.com/a.whl'
        self.add_repository(REPOSITORY, libraries=[package('a', dict(release('1.0.0', OLD), url=url))])
        for _ in range(2):
            self.assertEqual(set(), self.registry(repositories=[REPOSITORY]).get_library_names())
        self.assertEqual(1, len([message for message in messages if url in message]), messages)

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

    def test_malformed_records_do_not_affect_others(self):
        def bad(**kwargs):
            return package('bad', dict(release('1.0.0', OLD), **kwargs))

        for record in (
            bad(sublime_text=3000),
            bad(version=5),
            bad(platforms=5),
            bad(url=5),
            package(['bad'], release('1.0.0', OLD)),
            {'name': 'bad', 'releases': 5},
            {'name': 'bad', 'releases': [None]},
            {'details': 'https://[bad', 'releases': [release('1.0.0', OLD)]},
            'bad',
            None,
        ):
            packages = [package('a'), record, package('b')]
            self.add_repository(REPOSITORY, *packages, libraries=packages)
            self.downloads[CHANNEL] = json.dumps({
                'schema_version': '4.0.0',
                'repositories': ['https://example.org', None, 'https://[bad'],
                'packages_cache': {'https://example.org': packages},
                'libraries_cache': {'https://example.org': packages},
            }).encode('utf-8')
            for registry in (self.registry([CHANNEL]), self.registry(repositories=[REPOSITORY])):
                self.assertEqual({'a', 'b'}, registry.get_package_names(), record)
                self.assertEqual({'a', 'b'}, registry.get_library_names(), record)

    def test_malformed_keys_do_not_affect_others(self):
        self.add_repository(
            REPOSITORY,
            package('a', dict(release('1.0.0', OLD), date=None), previous_names=[['x'], 'y']),
            includes=[5, 'https://[bad']
        )
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual(['y'], registry.get_package('a')['previous_names'])
        self.assertEqual('1970-01-01 00:00:00', registry.get_package('a')['releases'][0]['date'])

    def test_library_without_releases(self):
        libraries = [{'name': 'bad'}, {'name': 'good', 'releases': [release('1.0.0', OLD)]}]
        self.add_repository(REPOSITORY, dependencies=libraries, schema_version='3.0.0')
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '3.0.0',
            'repositories': ['https://example.org'],
            'dependencies_cache': {'https://example.org': libraries},
        }).encode('utf-8')
        for provider in (
            channel_provider.ChannelProvider(CHANNEL, {}),
            repository_provider.RepositoryProvider(REPOSITORY, {}),
        ):
            self.assertEqual(['good'], [lib['name'] for lib in provider.get_libraries()])
            self.assertEqual(['bad'], [name for name, _ in provider.get_broken_libraries()])
            self.assertEqual([], list(provider.get_failed_sources()))

    def test_unexpected_errors_do_not_affect_other_sources(self):
        self.add_repository(REPOSITORY, package('a'))
        branch = 'https://api.github.com/repos/user/repo/branches/main'
        self.downloads['https://api.github.com/repos/user/repo'] = json.dumps({
            'name': 'repo', 'owner': {'login': 'user'}, 'default_branch': 'main',
            'description': '', 'homepage': '', 'html_url': '', 'has_issues': False,
        }).encode('utf-8')
        # no "commit"
        self.downloads[branch] = b'{}'
        self.patch(json_api_client, 'http_get', self.http_get)
        sources = [REPOSITORY, 'https://github.com/user/repo', 'https://[bad/repository.json']
        registry = self.registry(repositories=sources, min_api_calls=True)
        self.assertEqual({'a'}, registry.get_package_names())
        self.assertIn(branch, self.requests)

    def test_python_versions_string(self):
        record = package('a', dict(release('1.0.0', OLD), python_versions=PYTHON))
        self.add_repository(REPOSITORY, record, libraries=[record])
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
            'packages_cache': {'https://example.org': [record]},
            'libraries_cache': {'https://example.org': [record]},
        }).encode('utf-8')
        for registry in (self.registry([CHANNEL]), self.registry(repositories=[REPOSITORY])):
            for found in (registry.get_package('a'), registry.get_library('a')):
                self.assertEqual([PYTHON], found['releases'][0]['python_versions'])

    def test_invalid_names_do_not_affect_others(self):
        for name in ('../a', 'a/b', 'a\\b', 'C:', 'a?', 'a*', '<a>', 'a|b', 'a"', '.', '..', 'a.', 'a '):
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
                self.assertEqual({'first', 'last'}, registry.get_library_names(), name)

            provider = repository_provider.RepositoryProvider(REPOSITORY, {})
            self.assertEqual([name], [name for name, _ in provider.get_broken_packages()])
            self.assertEqual([name], [name for name, _ in provider.get_broken_libraries()])
            self.assertEqual([], list(provider.get_failed_sources()))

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

    def test_badly_typed_platforms_do_not_abort_sorting(self):
        # releases of the same version are sorted by their platforms
        releases = [
            dict(release('1.0.0', OLD), platforms=['*', 1]),
            dict(release('1.0.0', OLD), platforms=['*', 'x']),
        ]
        self.add_repository(REPOSITORY, package('a', *releases), libraries=[package('b', *releases)])
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual([['*', 'x']], [r['platforms'] for r in registry.get_package('a')['releases']])
        self.assertEqual({'b'}, registry.get_library_names())

    def test_public_packages(self):
        self.add_repository(REPOSITORY, package('private'))
        for url, name in ((default_channel(), 'public'), (CHANNEL, 'custom')):
            self.downloads[url] = json.dumps({
                'schema_version': '4.0.0',
                'repositories': ['https://example.org'],
                'packages_cache': {'https://example.org': [
                    package(name, previous_names=['old ' + name]),
                    # not available on this platform, but still publicly known
                    package('other ' + name, dict(release('1.0.0', OLD), platforms=['amiga'])),
                ]},
            }).encode('utf-8')

        for channel in (DEFAULT_CHANNEL, 'https://packagecontrol.io/channel.json'):
            registry = self.registry([channel, CHANNEL], [REPOSITORY])
            for name in ('public', 'old public', 'other public'):
                self.assertTrue(registry.is_public_package(name), name)
            for name in ('private', 'custom', 'old custom', 'other custom', 'unknown'):
                self.assertFalse(registry.is_public_package(name), name)

        self.assertFalse(self.registry([CHANNEL], [REPOSITORY]).is_public_package('public'))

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

    def test_package_control_is_never_renamed(self):
        self.add_repository(REPOSITORY, package('a', previous_names=['Package Control', 'package control', 'old']))
        registry = self.registry(repositories=[REPOSITORY])
        registry.ensure_fetched()
        self.assertEqual({'old': 'a'}, registry.renamed_packages)

    def test_nothing_is_renamed_while_sources_fail(self):
        # the failed source may be the one publishing the package of that name
        self.add_repository(REPOSITORY, package('a', previous_names=['old']))
        missing = 'https://example.com/missing.json'
        for settings in (
            {'repositories': [REPOSITORY, missing]},
            {'channels': [missing], 'repositories': [REPOSITORY]},
        ):
            registry = self.registry(**settings)
            self.assertEqual({'a'}, registry.get_package_names())
            self.assertEqual({}, registry.renamed_packages)

        self.add_repository(REPOSITORY, package('a', previous_names=['old']), includes=[missing])
        registry = self.registry(repositories=[REPOSITORY])
        registry.ensure_fetched()
        self.assertEqual({}, registry.renamed_packages)

    def test_source_with_highest_priority_renames_packages(self):
        other = 'https://example.com/other.json'
        self.add_repository(REPOSITORY, package('a', previous_names=['old']))
        self.add_repository(other, package('z', previous_names=['old']))
        for repositories, name in (([REPOSITORY, other], 'a'), ([other, REPOSITORY], 'z')):
            registry = self.registry(repositories=repositories)
            registry.ensure_fetched()
            self.assertEqual({'old': name}, registry.renamed_packages)

        # repositories take priority over channels
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
            'packages_cache': {'https://example.org': [package('z', previous_names=['old'])]},
        }).encode('utf-8')
        registry = self.registry([CHANNEL], [REPOSITORY])
        registry.ensure_fetched()
        self.assertEqual({'old': 'a'}, registry.renamed_packages)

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

    def test_incompatible_source_does_not_hide_compatible_one(self):
        def record(name, version, **kwargs):
            return package(name, dict(release(version, OLD), **kwargs))

        def compatible(name):
            return record(name, '1.0.0')

        def incompatible(name):
            return record(name, '2.0.0', platforms=['amiga'])

        other = 'https://example.com/other.json'
        included = 'https://example.com/included.json'
        low = [compatible('repository'), compatible('both'), compatible('include'), compatible('channel')]
        high = [incompatible('repository'), record('both', '0.5.0'), incompatible('neither')]
        self.add_repository(REPOSITORY, *high, libraries=high, includes=[included])
        self.add_repository(included, incompatible('include'), libraries=[incompatible('include')])
        self.add_repository(other, *low[:2], libraries=low[:2], includes=['./other-included.json'])
        self.add_repository('https://example.com/other-included.json', low[2], libraries=low[2:3])
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org/high', 'https://example.org/low'],
            'packages_cache': {
                'https://example.org/high': [incompatible('channel')],
                'https://example.org/low': [compatible('channel'), incompatible('neither')],
            },
            'libraries_cache': {
                'https://example.org/high': [incompatible('channel')],
                'https://example.org/low': [compatible('channel'), incompatible('neither')],
            },
        }).encode('utf-8')

        registry = self.registry([CHANNEL], [REPOSITORY, other])
        names = {'repository', 'both', 'include', 'channel'}
        self.assertEqual(names, registry.get_package_names())
        self.assertEqual(names, registry.get_library_names())
        self.assertEqual({'neither'}, registry.unavailable_packages)
        self.assertEqual({'neither'}, registry.unavailable_libraries)
        # priority of compatible records is kept
        self.assertEqual('0.5.0', registry.get_package('both')['releases'][0]['version'])
        self.assertEqual('0.5.0', registry.get_library('both')['releases'][0]['version'])

    def test_cached_records_win_over_repositories_of_their_channel(self):
        def record(name, version):
            return package(name, release(version, OLD))

        def cache(channel, **content):
            self.downloads[channel] = json.dumps(dict({'schema_version': '4.0.0'}, **content)).encode('utf-8')

        uncached = 'https://example.com/uncached.json'
        other_channel = 'https://example.com/other-channel.json'
        names = ('listed', 'user', 'other')
        # listed by the channel before the cached one
        records = [record(name, '2.0.0') for name in names[:1]]
        self.add_repository(uncached, *records, libraries=records)
        records = [record('user', '3.0.0')]
        self.add_repository(REPOSITORY, *records, libraries=records)
        cached = [record(name, '1.0.0') for name in names[:2]]
        cache(
            CHANNEL,
            repositories=[uncached, 'https://example.org/cached'],
            packages_cache={'https://example.org/cached': cached},
            libraries_cache={'https://example.org/cached': cached},
        )
        # the order of channels is kept
        records = [record('other', '2.0.0')]
        cache(other_channel, repositories=[uncached + '.other'])
        self.add_repository(uncached + '.other', *records, libraries=records)
        low = 'https://example.com/low-channel.json'
        cache(
            low,
            repositories=['https://example.org/low'],
            packages_cache={'https://example.org/low': [record('other', '1.0.0')]},
            libraries_cache={'https://example.org/low': [record('other', '1.0.0')]},
        )

        registry = self.registry([CHANNEL, other_channel, low], [REPOSITORY])
        for name, version in (('listed', '1.0.0'), ('user', '3.0.0'), ('other', '2.0.0')):
            self.assertEqual(version, registry.get_package(name)['releases'][0]['version'])
            self.assertEqual(version, registry.get_library(name)['releases'][0]['version'])

    def test_last_modified(self):
        dates = ('2020-01-01 00:00:00', '2022-01-01 00:00:00', None, '2021-01-01 00:00:00')
        releases = [release('1.0.{}'.format(i), date) for i, date in enumerate(dates)]
        self.add_repository(REPOSITORY, package('a', *releases))
        registry = self.registry(repositories=[REPOSITORY])
        self.assertEqual('2022-01-01 00:00:00', registry.get_package('a')['last_modified'])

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

    def test_trusted_insecure_library_releases_require_no_hash(self):
        def library(name, url):
            return package(name, dict(release('1.0.0', OLD), url=url))

        libraries = [
            library('localhost', 'http://localhost:8000/a.whl'),
            library('loopback', 'HTTP://127.0.0.1/a.whl'),
            library('ipv6', 'http://[::1]:8000/a.whl'),
            library('domain', 'http://Intranet:8000/a.whl'),
            library('netloc', 'http://packages.lan:8000/a.whl'),
            library('untrusted', 'http://example.com/a.whl'),
            library('other-port', 'http://packages.lan:8001/a.whl'),
        ]
        self.add_repository(REPOSITORY, libraries=libraries)
        registry = self.registry(
            repositories=[REPOSITORY], unverified_http_downloads=['intranet', 'packages.lan:8000'])
        self.assertEqual({'localhost', 'loopback', 'ipv6', 'domain', 'netloc'}, registry.get_library_names())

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

    def test_platform_specific_releases_are_preferred(self):
        def build(url, *platforms, version='1.0.0'):
            return dict(release(version, OLD), url=url, platforms=list(platforms))

        releases = [
            build('any', '*'),
            build('os', sublime.platform()),
            build('arch', '{}-{}'.format(sublime.platform(), sublime.arch())),
            build('newer', '*', version='1.0.1'),
        ]
        self.add_repository(REPOSITORY, package('a', *releases), libraries=[package('a', *releases)])
        registry = self.registry(repositories=[REPOSITORY])
        for record in (registry.get_package('a'), registry.get_library('a')):
            urls = [r['url'].rpartition('/')[-1] for r in record['releases']]
            self.assertEqual(['newer', 'arch', 'os', 'any'], urls)

    def test_package_name_map(self):
        details = {'details': 'https://github.com/user/from-details', 'releases': [release('1.0.0', OLD)]}
        self.add_repository(REPOSITORY, package('named'), details, package('other'), includes=['./b.json'])
        self.add_repository('https://example.com/b.json', package('included'))
        # records cached by channels are not mapped
        self.downloads[CHANNEL] = json.dumps({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
            'packages_cache': {'https://example.org': [package('cached')]},
        }).encode('utf-8')
        name_map = {name: name.upper() for name in ('named', 'from-details', 'included', 'cached')}
        registry = self.registry([CHANNEL], [REPOSITORY], package_name_map=name_map)
        self.assertEqual({'NAMED', 'FROM-DETAILS', 'INCLUDED', 'cached', 'other'}, registry.get_package_names())
        self.assertEqual('NAMED', registry.get_package('NAMED')['name'])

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

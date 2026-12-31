import json

from ..clients import json_api_client
from ..providers import channel_provider, repository_provider
from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class BrokenRecordIsolationTests(RegistryTestCase):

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
        self.assertEqual('a', registry.get_package('y')['name'])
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

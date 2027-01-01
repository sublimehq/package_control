import json
import threading
from unittest import mock

from .. import cache, package_registry
from ..clients import json_api_client
from ..package_registry import PackageRegistry
from ..providers import channel_provider, release_resolver, repository_provider
from ._fakes import OLD, PYTHON, SandboxTestCase, release

MAP_CONCURRENTLY = release_resolver.map_concurrently

CHANNEL = 'https://example.com/channel.json'
REPOSITORY = 'https://example.com/repository.json'

GITHUB = 'https://github.com/user/repo'
GITHUB_API = 'https://api.github.com/repos/user/repo'
GITHUB_TAGS = GITHUB_API + '/tags'
GITHUB_RELEASES = GITHUB_API + '/releases'
GITLAB_API = 'https://gitlab.com/api/v4/projects/user%2Frepo'
BITBUCKET_API = 'https://api.bitbucket.org/2.0/repositories/user/repo'
PYPI_API = 'https://pypi.org/pypi/lib/json'


def package(name, *releases, **kwargs):
    return dict({'name': name, 'author': 'me', 'description': 'd', 'releases': list(releases)}, **kwargs)


def template(**kwargs):
    return dict({'sublime_text': '*'}, **kwargs)


class ReleaseResolvingTests(SandboxTestCase):

    """
    Releases of repositories, which don't provide an "url", are looked up
    """

    def setUp(self):
        super().setUp()
        for module in (channel_provider, repository_provider, json_api_client):
            self.patch(module, 'http_get', self.http_get)

        self.add_json(GITHUB_API, {
            'name': 'repo',
            'owner': {'login': 'user'},
            'default_branch': 'main',
            'description': 'from github',
            'homepage': None,
            'html_url': GITHUB,
            'has_issues': True,
        })
        self.add_json(GITHUB_API + '/branches/main', {
            'commit': {'commit': {'committer': {'date': '2020-01-02T03:04:05Z'}}}
        })
        self.add_json(GITHUB_TAGS, [
            {'name': name, 'commit': {'url': GITHUB_API + '/commits/abc'}}
            for name in ('1.0.0', '2.0.0', 'st4-3.0.0')
        ])

    def http_get(self, url, settings, error_message=''):
        # ignore pagination; python 3.3 encodes query strings in random order
        return super().http_get(url.split('?')[0], settings, error_message)

    def add_json(self, url, content):
        self.downloads[url] = json.dumps(content).encode('utf-8')

    def add_repository(self, *packages, **content):
        self.add_json(REPOSITORY, dict({'schema_version': '4.0.0', 'packages': packages}, **content))

    def add_channel(self, **content):
        self.add_json(CHANNEL, dict({
            'schema_version': '4.0.0',
            'repositories': ['https://example.org'],
        }, **content))

    def registry(self, channels=(), repositories=(REPOSITORY,)):
        return PackageRegistry({
            'channels': list(channels),
            'repositories': list(repositories),
            'min_api_calls': True,
            'max_releases': 1,
        })

    def releases(self, record):
        return [(r['version'], r['url']) for r in record['releases']]

    def test_tags(self):
        self.add_repository(
            package('a', template(tags=True, base=GITHUB)),
            package('b', template(tags='st4-'), details=GITHUB),
        )
        registry = self.registry()
        self.assertEqual(
            [('2.0.0', 'https://codeload.github.com/user/repo/zip/2.0.0')],
            self.releases(registry.get_package('a'))
        )
        self.assertEqual(
            [('3.0.0', 'https://codeload.github.com/user/repo/zip/st4-3.0.0')],
            self.releases(registry.get_package('b'))
        )

    def test_tag_dates_are_looked_up_for_minimum_release_age(self):
        self.add_json(GITHUB_API + '/commits/abc', {'commit': {'committer': {'date': '2020-01-02T03:04:05Z'}}})
        self.add_repository(package('a', template(tags=True, base=GITHUB)))
        registry = PackageRegistry({
            'channels': [],
            'repositories': [REPOSITORY],
            'min_api_calls': True,
            'max_releases': 1,
            'auto_upgrade_min_age': 36,
        })
        self.assertEqual('2020-01-02 03:04:05', registry.get_package('a')['releases'][0]['date'])
        self.assertEqual([REPOSITORY, GITHUB_TAGS, GITHUB_API + '/commits/abc'], self.requests)

    def test_branch_and_details(self):
        self.add_repository({'details': GITHUB, 'releases': [template(branch='main')]})
        pkg = self.registry().get_package('repo')
        self.assertEqual(
            [('2020.01.02.03.04.05', 'https://codeload.github.com/user/repo/zip/main')],
            self.releases(pkg)
        )
        self.assertEqual('user', pkg['author'])
        self.assertEqual('from github', pkg['description'])
        self.assertEqual(GITHUB, pkg['homepage'])
        self.assertEqual('2020-01-02 03:04:05', pkg['last_modified'])
        # the readme isn't looked up with `min_api_calls`
        self.assertEqual(
            [REPOSITORY, GITHUB_API, GITHUB_API + '/branches/main'],
            self.requests
        )

    def test_names_are_taken_from_details_url(self):
        # releases with an "url" don't need to be resolved
        download = dict(release('1.0.0', OLD), sublime_text='*')
        self.add_repository(
            {'details': GITHUB + '.git', 'releases': [download]},
            {'details': 'https://github.com/user/My%20Package', 'releases': [download]},
        )
        self.assertEqual({'repo', 'My Package'}, self.registry().get_package_names())
        # querying each repository would exceed API limits
        self.assertEqual([REPOSITORY], self.requests)

    def test_asset(self):
        self.add_json(GITHUB_RELEASES, [{
            'draft': False,
            'tag_name': '1.2.0',
            'published_at': '2020-01-02T03:04:05Z',
            'assets': [{
                'state': 'uploaded',
                'label': '',
                'browser_download_url': GITHUB + '/releases/download/1.2.0/a-1.2.0.sublime-package',
            }],
        }])
        self.add_repository(package('a', template(asset='a-${version}.sublime-package', base=GITHUB)))
        self.assertEqual(
            [('1.2.0', GITHUB + '/releases/download/1.2.0/a-1.2.0.sublime-package')],
            self.releases(self.registry().get_package('a'))
        )

    def test_gitlab_and_bitbucket(self):
        self.add_json(GITLAB_API + '/repository/tags', [
            {'name': '1.0.0', 'commit': {'committed_date': '2020-01-02T03:04:05.000Z'}}
        ])
        self.add_json(BITBUCKET_API + '/refs/branches/main', {'target': {'date': '2020-01-02T03:04:05+00:00'}})
        self.add_repository(
            package('a', template(tags=True, base='https://gitlab.com/user/repo')),
            package('b', template(branch='main', base='https://bitbucket.org/user/repo')),
        )
        registry = self.registry()
        self.assertEqual(
            [('1.0.0', 'https://gitlab.com/user/repo/-/archive/1.0.0/repo-1.0.0.zip')],
            self.releases(registry.get_package('a'))
        )
        self.assertEqual(
            [('2020.01.02.03.04.05', 'https://bitbucket.org/user/repo/get/main.zip')],
            self.releases(registry.get_package('b'))
        )

    def test_libraries(self):
        self.add_json(PYPI_API, {'releases': {'1.5.0': [{
            'packagetype': 'bdist_wheel',
            'yanked': False,
            'filename': 'lib-1.5.0-py3-none-any.whl',
            'requires_python': None,
            'url': 'https://files.pythonhosted.org/lib-1.5.0-py3-none-any.whl',
            'upload_time': '2020-01-02T03:04:05',
            'digests': {'sha256': '0' * 64},
        }]}})
        self.add_repository(libraries=[
            {
                'name': 'lib',
                'author': 'me',
                'releases': [{
                    'base': 'https://pypi.org/project/lib',
                    'asset': 'lib-${version}-py3-none-any.whl',
                    'python_versions': [PYTHON],
                }],
            },
            {
                'name': 'tagged',
                'author': 'me',
                'releases': [{'base': GITHUB, 'tags': True, 'python_versions': [PYTHON]}],
            },
        ])
        registry = self.registry()
        self.assertEqual(
            [('1.5.0', 'https://files.pythonhosted.org/lib-1.5.0-py3-none-any.whl')],
            self.releases(registry.get_library('lib'))
        )
        self.assertEqual(
            [('2.0.0', 'https://codeload.github.com/user/repo/zip/2.0.0')],
            self.releases(registry.get_library('tagged'))
        )

    def test_schema_2(self):
        self.add_repository(
            {'details': GITHUB, 'releases': [{'sublime_text': '*', 'details': GITHUB + '/tags'}]},
            {'name': 'plain', 'releases': [{'sublime_text': '*', 'details': GITHUB}]},
            schema_version='2.0'
        )
        registry = self.registry()
        self.assertEqual(['2.0.0'], [r['version'] for r in registry.get_package('repo')['releases']])
        self.assertEqual(
            ['2020.01.02.03.04.05'],
            [r['version'] for r in registry.get_package('plain')['releases']]
        )

    def test_incompatible_releases_are_not_requested(self):
        self.add_repository(
            package('a', dict(template(tags=True, base=GITHUB), platforms='amiga')),
            package('b', template(tags=True, base=GITHUB, sublime_text='<3000'), release('1.0.0', OLD)),
        )
        registry = self.registry()
        self.assertEqual({'b'}, registry.get_package_names())
        self.assertEqual({'a'}, registry.unavailable_packages)
        self.assertEqual([REPOSITORY], self.requests)

    def test_channel_is_not_requested(self):
        self.add_channel(packages_cache={'https://example.org': [package('a', release('1.0.0', OLD))]})
        self.add_repository()
        self.assertEqual({'a'}, self.registry([CHANNEL]).get_package_names())
        self.assertEqual([CHANNEL, REPOSITORY], self.requests)

    def test_unresolvable_packages_do_not_hide_others(self):
        fallback = 'https://example.com/fallback.json'
        names = ('failed', 'empty', 'invalid', 'typo')
        self.add_repository(
            # 404
            package('failed', template(tags=True, base='https://github.com/user/missing')),
            # no tag with this prefix
            package('empty', template(tags='win-', base=GITHUB)),
            package('invalid', template(tags=True, base='https://example.com/user/repo')),
            package('typo', template(tag=True), details=GITHUB),
            package('other', template(tags=True, base=GITHUB)),
        )
        self.add_json(fallback, {'schema_version': '4.0.0', 'packages': [
            package(name, release('1.0.0', OLD)) for name in names
        ]})
        registry = self.registry(repositories=[REPOSITORY, fallback])
        self.assertEqual(set(names) | {'other'}, registry.get_package_names())
        for name in names:
            self.assertEqual(
                ['https://example.com/1.0.0.zip'],
                [r['url'] for r in registry.get_package(name)['releases']]
            )

    def test_unresolvable_packages_are_not_unavailable(self):
        self.add_repository(package('failed', template(tags=True, base='https://github.com/user/missing')))
        registry = self.registry()
        self.assertEqual(set(), registry.get_package_names())
        self.assertEqual(set(), registry.unavailable_packages)

    def test_unresolvable_packages_are_reported(self):
        messages = []
        self.patch(package_registry, 'console_write', lambda message, *args: messages.append(str(message)))
        patcher = mock.patch.dict(cache._channel_repository_cache, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        missing = template(tags=True, base='https://github.com/user/missing')
        self.add_repository(package('one', missing), package('two', missing), package('fallback', missing))
        fallback = 'https://example.com/fallback.json'
        self.add_json(fallback, {'schema_version': '4.0.0', 'packages': [package('fallback', release('1.0.0', OLD))]})
        for _ in range(2):
            registry = self.registry(repositories=[REPOSITORY, fallback])
            self.assertEqual({'fallback'}, registry.get_package_names())
        reported = [message for message in messages if message.startswith('Unable to get releases')]
        self.assertEqual(1, len(reported), messages)
        self.assertIn('packages one, two: ', reported[0])

    def test_replaced_packages_are_not_resolved(self):
        fork = template(tags=True, base='https://github.com/user/fork')
        uncached = 'https://example.com/uncached.json'
        self.add_json(uncached, {'schema_version': '4.0.0', 'packages': [package('cached', fork)]})
        self.add_channel(
            repositories=[uncached, 'https://example.org'],
            packages_cache={'https://example.org': [package('cached', release('1.0.0', OLD))]},
        )
        lower = 'https://example.com/lower.json'
        self.add_json(lower, {'schema_version': '4.0.0', 'packages': [package('listed', fork)]})
        self.add_repository(package('listed', release('1.0.0', OLD)))

        registry = self.registry([CHANNEL], [REPOSITORY, lower])
        self.assertEqual({'cached', 'listed'}, registry.get_package_names())
        self.assertEqual(['1.0.0'], [r['version'] for r in registry.get_package('cached')['releases']])
        self.assertEqual({CHANNEL, uncached, REPOSITORY, lower}, set(self.requests))

    def test_records_are_resolved_concurrently(self):
        barrier = threading.Barrier(3, timeout=5)

        def wait(item):
            barrier.wait()
            return item

        self.assertEqual([1, 2, 3], MAP_CONCURRENTLY(wait, [1, 2, 3]))

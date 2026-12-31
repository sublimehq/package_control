import json

from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class RemoteFileUrlsTests(RegistryTestCase):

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

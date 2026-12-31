import json

from ..package_registry import PackageRegistry
from ..providers import channel_provider, repository_provider
from ._fakes import OLD, SandboxTestCase, release

CHANNEL = 'https://example.com/channel.json'
REPOSITORY = 'https://example.com/repository.json'


def package(name, *releases, **kwargs):
    return dict({'name': name, 'releases': list(releases or [release('1.0.0', OLD)])}, **kwargs)


class RegistryTestCase(SandboxTestCase):

    """
    Provides a registry, whose sources are faked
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

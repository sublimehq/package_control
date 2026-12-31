import json

from ..package_registry import DEFAULT_CHANNEL
from ._fakes import OLD, release
from ._registry import CHANNEL, REPOSITORY, RegistryTestCase, package


class PrivateNamesInUsageTests(RegistryTestCase):

    def test_public_packages(self):
        self.add_repository(REPOSITORY, package('private'))
        for url, name in ((DEFAULT_CHANNEL, 'public'), (CHANNEL, 'custom')):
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

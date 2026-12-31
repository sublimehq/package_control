from unittest import mock

from .. import cache, package_registry
from ..downloaders.downloader_exception import DownloaderException
from ..downloaders.rate_limit_exception import RateLimitSkipException
from ..providers import repository_provider
from ._registry import REPOSITORY, RegistryTestCase, package


class SilentSourceFailuresTests(RegistryTestCase):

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

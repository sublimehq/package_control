import json
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlparse

from .. import cache, download_manager, package_registry
from ..downloaders.rate_limit_exception import RateLimitException
from ..providers import channel_provider, repository_provider
from ..providers.channel_provider import fetch_all
from ._fakes import OLD, SandboxTestCase, release

HOST = 'parallel.example.com'


def url(name):
    return 'https://{}/{}.json'.format(HOST, name)


def repository(version, *names):
    packages = [{'name': name, 'releases': [release(version, OLD)]} for name in names]
    return {'schema_version': '4.0.0', 'packages': packages}


class ParallelFetchingTests(SandboxTestCase):

    def setUp(self):
        super().setUp()
        for module in (package_registry, channel_provider):
            self.patch(module, 'fetch_all', fetch_all)

    def serve(self, documents, barriers):
        """
        Serve ``documents`` to all threads. Requests of urls sharing a barrier only
        succeed, if they are pending at the same time.
        """

        for module in (channel_provider, repository_provider):
            original = module.http_get

            def http_get(address, *args, original=original):
                if urlparse(address).hostname != HOST:
                    return original(address, *args)
                for names, barrier in barriers:
                    if address in map(url, names):
                        barrier.wait(2)
                # let sources of lower priority finish last
                if address in (url('low'), url('cached-low')):
                    time.sleep(0.2)
                return json.dumps(documents[address]).encode('utf-8')

            patcher = mock.patch.object(module, 'http_get', http_get)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_sources_are_fetched_concurrently_and_merged_in_order(self):
        self.serve(
            {
                url('channel'): {
                    'schema_version': '4.0.0',
                    'repositories': [url('cached-high'), url('cached-low')],
                },
                url('cached-high'): repository('2.0.0', 'listed'),
                url('cached-low'): repository('1.0.0', 'listed'),
                url('high'): repository('2.0.0', 'added'),
                url('low'): repository('1.0.0', 'added'),
            },
            [
                (('high', 'low'), threading.Barrier(2)),
                (('cached-high', 'cached-low'), threading.Barrier(2)),
            ]
        )
        registry = package_registry.PackageRegistry({
            'channels': [url('channel')],
            'repositories': [url('high'), url('low')],
        })
        for name in ('listed', 'added'):
            self.assertEqual('2.0.0', registry.get_package(name)['releases'][0]['version'], name)


class RateLimitTests(unittest.TestCase):

    def test_concurrent_requests_report_rate_limit_once(self):
        barrier = threading.Barrier(2)

        class Downloader:
            def supports_ssl(self):
                return True

            def download(self, address, *args):
                barrier.wait(2)
                raise RateLimitException(HOST, 60)

        messages = []
        errors = []

        def fetch():
            manager = download_manager.DownloadManager({})
            manager.downloader = Downloader()
            try:
                manager.fetch(url('limited'), '')
            except Exception as e:
                errors.append(type(e))

        with mock.patch.dict(cache._channel_repository_cache, clear=True), \
                mock.patch.object(download_manager, 'console_write', lambda *args: messages.append(args)):
            threads = [threading.Thread(target=fetch) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertEqual([HOST], cache.get_cache('rate_limited_domains'))

        self.assertEqual([RateLimitException] * 2, errors)
        self.assertEqual(1, len(messages))

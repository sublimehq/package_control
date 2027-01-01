"""
Failures to download information or files are to be stated in the final dialogs
"""

import json
import socket
import threading
import time
import unittest
from unittest import mock

from .. import downloaders, package_manager, show_error
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..downloaders.downloader_exception import DownloaderException, NetworkException
from ..downloaders.rate_limit_exception import RateLimitSkipException
from ..failures import MAX_LISTED_FAILURES, Failures
from ..operation_lock import OperationLock
from ..package_registry import PackageRegistry
from ..package_tasks import PackageTaskRunner
from ..providers import repository_provider
from ._fakes import OLD, SandboxTestCase, package, release
from ._servers import LoopbackServer
from ._wininet import fake_wininet_downloader

REPOSITORY = 'https://example.com/repository.json'
NETWORK_FAILED = 'Network connection failed. Please check your internet connection and proxy settings.'


def unreachable(url):
    return NetworkException('URL error Name or service not known downloading {}'.format(url))


class FailuresTests(unittest.TestCase):

    def test_network_failure(self):
        failures = Failures({
            'https://a.example.com': DownloaderException('HTTP error 404'),
            'https://b.example.com': NetworkException(' timed out'),
        })
        self.assertTrue(failures.is_network_failure)
        self.assertEqual('network connection failed', failures.summary())
        self.assertEqual(
            NETWORK_FAILED + '\n\n'
            '- https://b.example.com: timed out\n'
            '- https://a.example.com: HTTP error 404',
            failures.describe()
        )

    def test_other_failure(self):
        failures = Failures({'https://a.example.com': DownloaderException('HTTP error 404')})
        self.assertFalse(failures.is_network_failure)
        self.assertNotIn('Network connection failed', failures.describe())
        self.assertIn('HTTP error 404', failures.describe())

    def test_list_is_limited(self):
        failures = Failures({
            'https://example.com/{}'.format(i): NetworkException('timed out') for i in range(20)
        })
        failures['a'] = failures['b'] = RateLimitSkipException('api.example.com')
        lines = failures.describe().splitlines()[2:]
        self.assertEqual(MAX_LISTED_FAILURES + 1, len(lines))
        self.assertEqual('- 16 more, see console', lines[-1])


class DownloaderFailureTestsMixin:

    """
    Downloaders tell unreachable servers apart from errors reported by them
    """

    def downloader(self):
        try:
            downloader = self.downloader_class({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        self.addCleanup(downloader.close)
        return downloader

    def server(self, respond):
        server = LoopbackServer(respond)
        self.addCleanup(server.close)
        return server

    def failure(self, url, timeout=3):
        with self.assertRaises(DownloaderException) as context:
            self.downloader().download(url, 'Error.', timeout, 1)
        return context.exception

    def test_connection_refused(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        url = 'http://127.0.0.1:{}/a'.format(port)
        exception = self.failure(url)
        self.assertIsInstance(exception, NetworkException)
        self.assertIn(url, str(exception))

    def test_host_not_found(self):
        self.assertIsInstance(self.failure('http://host.invalid/a'), NetworkException)

    def test_no_response(self):
        release = threading.Event()

        def respond(path, headers):
            # stay silent, until the downloader has given up; curl takes at least 2s
            release.wait(10)
            return 200, {}, b''

        server = self.server(respond)
        self.addCleanup(release.set)
        self.assertIsInstance(self.failure(server.url + '/a', 1), NetworkException)

    def test_error_status(self):
        for status in (404, 500):
            server = self.server(lambda path, headers: (status, {}, b''))
            exception = self.failure(server.url + '/a')
            self.assertNotIsInstance(exception, NetworkException, status)
            self.assertIn(str(status), str(exception))


class UrlLibDownloaderFailureTests(DownloaderFailureTestsMixin, unittest.TestCase):
    downloader_class = downloaders.UrlLibDownloader


class CurlDownloaderFailureTests(DownloaderFailureTestsMixin, unittest.TestCase):
    downloader_class = downloaders.CurlDownloader


class WgetDownloaderFailureTests(DownloaderFailureTestsMixin, unittest.TestCase):
    downloader_class = downloaders.WgetDownloader


class WinINetDownloaderFailureTests(SandboxTestCase):

    def failure(self, respond):
        downloader, wininet = fake_wininet_downloader(self, respond, {})
        if respond is None:
            wininet.HttpSendRequestW = lambda *args: 0
            downloader.extract_error = lambda: 'Host not found'
        with self.assertRaises(DownloaderException) as context:
            downloader.download('https://example.com/a', 'Error.', 5, 2)
        return context.exception

    def test_request_not_sent(self):
        exception = self.failure(None)
        self.assertIsInstance(exception, NetworkException)
        self.assertIn('Host not found', str(exception))

    def test_incomplete_response(self):
        exception = self.failure(lambda url, headers: ('HTTP/1.1 200 OK', {'Content-Length': '7'}, b'cont'))
        self.assertIsInstance(exception, NetworkException)
        self.assertIn('https://example.com/a', str(exception))

    def test_error_status(self):
        exception = self.failure(lambda url, headers: ('HTTP/1.1 404 Not Found', {}, b''))
        self.assertNotIsInstance(exception, NetworkException)

    def test_rate_limit(self):
        headers = {'X-RateLimit-Remaining': '0'}
        exception = self.failure(lambda url, _: ('HTTP/1.1 403 Forbidden', headers, b''))
        self.assertIn('rate limit', str(exception))
        self.assertEqual('RateLimitException', type(exception).__name__)


class DialogTests(SandboxTestCase):

    def setUp(self):
        super().setUp()
        self.patch(time, 'sleep', lambda seconds: None)
        self.show_error = mock.Mock()
        self.patch(show_error, 'show_error', self.show_error)
        self.show_message = mock.Mock()
        self.patch(show_error, 'show_message', self.show_message)
        self.patch(repository_provider, 'http_get', self.http_get_repository)
        self.progress = mock.Mock()
        self.repositories = {}

    def http_get_repository(self, url, *args):
        if url in self.repositories:
            return self.repositories[url]
        raise unreachable(url)

    def add_repository(self, url, *packages):
        self.repositories[url] = json.dumps({'schema_version': '4.0.0', 'packages': list(packages)}).encode('utf-8')

    def runner(self, *repositories):
        manager = self.manager()
        manager.registry = PackageRegistry({'channels': [], 'repositories': list(repositories)})
        runner = PackageTaskRunner(manager, mock.Mock(pending=set()))
        runner.operation_lock = OperationLock()
        runner.backup_and_reset_settings = mock.Mock()
        return runner

    def dialog(self):
        self.assertEqual(1, self.show_error.call_count)
        self.assertEqual([], self.show_message.mock_calls)
        return self.show_error.call_args[0][1]

    def final_status(self):
        return self.progress.finish.call_args[0][0]

    def test_offline(self):
        for function, purpose in (('install_packages', 'installation'), ('upgrade_packages', 'upgrade')):
            self.show_error.reset_mock()
            getattr(self.runner(REPOSITORY), function)(['a'], progress=self.progress)
            message = 'There are no packages available for ' + purpose
            self.assertTrue(self.dialog().startswith(message + '\n\n' + NETWORK_FAILED), self.dialog())
            self.assertIn(REPOSITORY, self.dialog())
            self.assertEqual(message + ' (network connection failed)', self.final_status())

    def test_offline_unattended(self):
        self.runner(REPOSITORY).upgrade_packages(unattended=True, progress=self.progress)
        self.assertEqual([], self.show_error.mock_calls + self.show_message.mock_calls)
        self.assertIn('network connection failed', self.final_status())

    def test_nothing_available_without_failure(self):
        self.add_repository(REPOSITORY)
        self.runner(REPOSITORY).install_packages(['a'], progress=self.progress)
        self.assertEqual([], self.show_error.mock_calls)
        self.assertNotIn('Network', self.show_message.call_args[0][1])

    def test_incomplete_search_is_not_reported_as_up_to_date(self):
        other = 'https://example.com/other.json'
        self.add_repository(other, package('b', release('1.0.0', OLD)))
        self.add_packed('a', {}, version='1.0.0')
        self.runner(other, REPOSITORY).upgrade_packages(progress=self.progress)
        self.assertTrue(self.dialog().startswith('No package updates found, but not all sources'))
        self.assertIn(NETWORK_FAILED, self.dialog())

    def test_unavailable_package_is_not_reported_as_installed(self):
        other = 'https://example.com/other.json'
        self.add_repository(other, package('b', release('1.0.0', OLD)))
        self.runner(other, REPOSITORY).install_packages(['a'], progress=self.progress)
        self.assertTrue(self.dialog().startswith('Unable to install: a\n\n' + NETWORK_FAILED))

    def test_installed_packages_are_reported_despite_failures(self):
        other = 'https://example.com/other.json'
        self.add_repository(other, package('b', release('1.0.0', OLD)))
        self.add_packed('a', {}, version='1.0.0')
        self.runner(other, REPOSITORY).install_packages(['a'], progress=self.progress)
        self.assertEqual([], self.show_error.mock_calls)
        self.assertEqual('All specified packages already installed!', self.final_status())

    def test_missing_packages_are_not_reported_as_satisfied(self):
        self.pc_settings['installed_packages'] = ['a']
        self.runner(REPOSITORY).satisfy_packages(progress=self.progress)
        self.assertTrue(self.dialog().startswith('Unable to install missing packages: a\n\n' + NETWORK_FAILED))

    def test_connection_lost_while_downloading(self):
        info = release('2.0.0', OLD)
        self.add_repository(REPOSITORY, package('a', info))
        download = self.http_get

        def http_get(url, *args):
            if url == info['url']:
                raise unreachable(url)
            return download(url, *args)

        self.patch(package_manager, 'http_get', http_get)
        self.runner(REPOSITORY).install_packages(['a'], progress=self.progress)
        message = '0 of 1 packages successfully installed.'
        self.assertTrue(self.dialog().startswith(message + '\n\n' + NETWORK_FAILED), self.dialog())
        self.assertIn(info['url'], self.dialog())
        self.assertEqual(message + ' (network connection failed)', self.final_status())

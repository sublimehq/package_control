from unittest import mock

from .. import download_manager, downloaders
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..downloaders.downloader_exception import DownloaderException
from ._fakes import SandboxTestCase
from ._servers import LoopbackServer
from ._tls import server_context, trust_test_ca


class HttpsDowngradeTestsMixin:

    """
    Redirects from https to http must not be followed

    :cvar requests_target:
        If the downloader can't be told not to request the redirect target
    """

    requests_target = False

    def setUp(self):
        super().setUp()
        trust_test_ca(self)
        self.plain = LoopbackServer(self.respond)
        self.addCleanup(self.plain.close)
        self.secure = LoopbackServer(self.respond, server_context())
        self.addCleanup(self.secure.close)
        try:
            self.downloader = self.downloader_class({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        self.addCleanup(self.downloader.close)

    def respond(self, path, headers):
        locations = {
            '/downgrade': self.plain.url + '/content',
            '/redirect': '/content',
        }
        if path in locations:
            return 302, {'Location': locations[path]}, b''
        return 200, {}, b'content'

    def download(self, url):
        return self.downloader.download(url, '', 5, 1)

    def test_downgrade(self):
        with self.assertRaises(DownloaderException):
            self.download(self.secure.url + '/downgrade')
        # fails, if the download didn't get as far as the redirect
        self.assertEqual(['/downgrade'], [path for path, _ in self.secure.requests])
        if not self.requests_target:
            self.assertEqual([], self.plain.requests)

    def test_downgrade_of_upper_case_url(self):
        with self.assertRaises(DownloaderException):
            self.download('HTTPS' + self.secure.url[5:] + '/downgrade')
        # fails, if the download didn't get as far as the redirect
        self.assertEqual(['/downgrade'], [path for path, _ in self.secure.requests])
        if not self.requests_target:
            self.assertEqual([], self.plain.requests)

    def test_other_redirects(self):
        for url in (self.secure.url + '/redirect', self.plain.url + '/redirect'):
            self.assertEqual(b'content', self.download(url), url)


class UrlLibHttpsDowngradeTests(HttpsDowngradeTestsMixin, SandboxTestCase):
    downloader_class = downloaders.UrlLibDownloader


class CurlHttpsDowngradeTests(HttpsDowngradeTestsMixin, SandboxTestCase):
    downloader_class = downloaders.CurlDownloader

    def setUp(self):
        super().setUp()
        # Windows' TLS library rejects certificates, whose revocation status is
        # unknown, and the test CA doesn't publish revocation lists.
        execute = self.downloader.execute
        self.downloader.execute = lambda args, **kwargs: execute(args[:1] + ['--ssl-no-revoke'] + args[1:], **kwargs)


class WgetHttpsDowngradeTests(HttpsDowngradeTestsMixin, SandboxTestCase):
    downloader_class = downloaders.WgetDownloader
    requests_target = True


class DownloadManagerHttpsTests(SandboxTestCase):

    def test_upper_case_url_requires_ssl_support(self):
        class PlaintextDownloader:
            def __init__(self, settings):
                pass

            def supports_ssl(self):
                return False

            def supports_plaintext(self):
                return True

            def download(self, url, error_message, timeout, tries):
                return b''

        self.patch(download_manager, 'show_error', lambda message: None)
        manager = download_manager.DownloadManager({'downloader_precedence': {
            platform: ['urllib'] for platform in ('windows', 'osx', 'linux')
        }})
        with mock.patch.dict(download_manager.DOWNLOADERS, {'urllib': PlaintextDownloader}):
            with self.assertRaises(DownloaderException):
                manager.fetch('HTTPS://example.com/', '')

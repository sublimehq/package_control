import unittest

from .. import downloaders
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..downloaders.downloader_exception import DownloaderException
from ._servers import LoopbackServer
from ._wininet import fake_wininet_downloader


def challenge(path, headers):
    """
    Ask for credentials, unless the path is public
    """

    if path == '/public' or headers.get('Authorization'):
        return 200, {}, b'content'
    return 401, {'WWW-Authenticate': 'Basic realm="test"'}, b''


class CredentialRedirectTestsMixin:

    """
    Credentials must only be sent to the host they are configured for
    """

    def setUp(self):
        self.other = LoopbackServer(challenge)
        self.addCleanup(self.other.close)
        self.server = LoopbackServer(self.respond)
        self.addCleanup(self.server.close)
        credentials = ['user', 'password']
        settings = {'http_basic_auth': {'http://' + self.server.netloc: credentials}}
        try:
            self.downloader = self.downloader_class(settings)
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        self.addCleanup(self.downloader.close)

    def respond(self, path, headers):
        locations = {
            '/same-host': '/private',
            '/other-host': self.other.url + '/private',
            '/other-host-public': self.other.url + '/public',
            '/loop': '/loop',
        }
        if path in locations:
            return 302, {'Location': locations[path]}, b''
        return challenge(path, headers)

    def download(self, path):
        return self.downloader.download(self.server.url + path, '', 5, 1)

    def credentials_received(self, server):
        return [headers.get('Authorization') for _, headers in server.requests if headers.get('Authorization')]

    def test_credentials_are_sent(self):
        for path in ('/private', '/same-host'):
            self.assertEqual(b'content', self.download(path), path)
        self.assertTrue(self.credentials_received(self.server))

    def test_redirect_to_other_host(self):
        self.assertEqual(b'content', self.download('/other-host-public'))
        with self.assertRaises(DownloaderException):
            self.download('/other-host')
        self.assertEqual([], self.credentials_received(self.other))

    def test_endless_redirect(self):
        with self.assertRaises(DownloaderException):
            self.download('/loop')


class FakeWinINetCredentialRedirectTests(unittest.TestCase):

    """
    WinINet would forward the ``Authorization`` header, hence redirects are followed manually
    """

    def respond(self, url, headers):
        locations = {
            'https://example.com/same-host': '/private',
            'https://example.com/other-host': 'https://example.org/private',
            'https://example.com/downgrade': 'http://example.com/private',
        }
        if url in locations:
            return 'HTTP/1.1 302 Found', {'Location': locations[url], 'Content-Length': '0'}, b''
        return 'HTTP/1.1 200 OK', {}, b'content'

    def setUp(self):
        self.downloader, self.wininet = fake_wininet_downloader(
            self, self.respond, {'http_basic_auth': {'example.com': ['user', 'password']}}
        )

    def download(self, path):
        del self.wininet.requests[:]
        return self.downloader.download('https://example.com' + path, '', 5, 1)

    def sent(self):
        # INTERNET_FLAG_NO_AUTO_REDIRECT
        return [
            (url, 'Authorization' in headers, bool(flags & 0x00200000))
            for url, headers, flags in self.wininet.requests
        ]

    def test_redirects(self):
        self.assertEqual(b'content', self.download('/same-host'))
        self.assertEqual(
            [('https://example.com/same-host', True, True), ('https://example.com/private', True, True)],
            self.sent()
        )
        self.assertEqual(b'content', self.download('/other-host'))
        self.assertEqual(
            [('https://example.com/other-host', True, True), ('https://example.org/private', False, False)],
            self.sent()
        )
        with self.assertRaises(DownloaderException):
            self.download('/downgrade')
        self.assertEqual(1, len(self.sent()))


class UrlLibCredentialRedirectTests(CredentialRedirectTestsMixin, unittest.TestCase):
    downloader_class = downloaders.UrlLibDownloader


class CurlCredentialRedirectTests(CredentialRedirectTestsMixin, unittest.TestCase):
    downloader_class = downloaders.CurlDownloader


class WgetCredentialRedirectTests(CredentialRedirectTestsMixin, unittest.TestCase):
    downloader_class = downloaders.WgetDownloader


if hasattr(downloaders, 'WinINetDownloader'):
    class WinINetCredentialRedirectTests(CredentialRedirectTestsMixin, unittest.TestCase):
        downloader_class = downloaders.WinINetDownloader

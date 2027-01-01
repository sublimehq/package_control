import bz2
import gzip
import unittest
import zlib
from unittest import mock

from .. import download_manager, downloaders
from ..downloaders import download_size_limit
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..downloaders.decoding_downloader import DecodingDownloader
from ..downloaders.downloader_exception import DownloaderException
from ._servers import LoopbackServer
from ._wininet import fake_wininet_downloader

LIMIT = 1000


def limit_size(test_case):
    patcher = mock.patch.object(download_size_limit, 'MAX_DOWNLOAD_SIZE', LIMIT)
    patcher.start()
    test_case.addCleanup(patcher.stop)


class DecodedSizeLimitTests(unittest.TestCase):
    def test_decompressed_content(self):
        limit_size(self)
        for encoding, compress in (('gzip', gzip.compress), ('bzip2', bz2.compress), ('deflate', zlib.compress)):
            content = b'x' * LIMIT
            self.assertEqual(content, DecodingDownloader().decode_response(encoding, compress(content)), encoding)
            with self.assertRaisesRegex(DownloaderException, 'size limit', msg=encoding):
                DecodingDownloader().decode_response(encoding, compress(b'x' * (LIMIT * 100)))


class WinINetSizeLimitTests(unittest.TestCase):
    def test_size_limit(self):
        limit_size(self)
        downloader, _ = fake_wininet_downloader(
            self, lambda url, headers: ('HTTP/1.1 200 OK', {}, b'x' * (LIMIT + 1)), {}
        )
        with self.assertRaisesRegex(DownloaderException, 'size limit'):
            downloader.download('https://example.com/a', '', 5, 1)


class SizeLimitTestsMixin:
    def setUp(self):
        self.server = LoopbackServer(self.respond)
        self.addCleanup(self.server.close)
        try:
            downloaders.DOWNLOADERS[self.downloader_name]({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        limit_size(self)
        self.manager = download_manager.DownloadManager({'downloader_precedence': {
            platform: [self.downloader_name] for platform in ('windows', 'osx', 'linux')
        }})
        self.addCleanup(self.manager.close)

    def respond(self, path, headers):
        if path == '/small':
            return 200, {}, b'x' * LIMIT
        if path == '/compressed':
            return 200, {'Content-Encoding': 'gzip'}, gzip.compress(b'x' * (LIMIT * 100))
        if path == '/error':
            return 404, {}, b'x' * (LIMIT + 1)
        if path == '/truncated':
            return 200, {'Content-Length': '100'}, b'x' * 10
        return 200, {}, b'x' * (LIMIT + 1)

    def fetch(self, path):
        return self.manager.fetch(self.server.url + path, '')

    def test_size_limit(self):
        for path in ('/large', '/compressed'):
            with self.assertRaisesRegex(DownloaderException, 'size limit', msg=path):
                self.fetch(path)
            self.assertEqual(b'x' * LIMIT, self.fetch('/small'))


class UrlLibSizeLimitTests(SizeLimitTestsMixin, unittest.TestCase):
    downloader_name = 'urllib'

    def test_size_limit_of_error_responses(self):
        with self.assertRaisesRegex(DownloaderException, 'size limit'):
            self.fetch('/error')

    def test_truncated_response(self):
        with self.assertRaises(DownloaderException):
            self.fetch('/truncated')


class CurlSizeLimitTests(SizeLimitTestsMixin, unittest.TestCase):
    downloader_name = 'curl'


class WgetSizeLimitTests(SizeLimitTestsMixin, unittest.TestCase):
    downloader_name = 'wget'

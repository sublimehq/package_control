from ..downloaders.downloader_exception import DownloaderException
from ..http_cache import HttpCache
from ._fakes import SandboxTestCase
from ._wininet import fake_wininet_downloader

URL = 'https://example.com/channel.json'


class WinINetDownloaderTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.responses = []
        self.downloader, self.wininet = fake_wininet_downloader(
            self, lambda url, headers: self.responses.pop(0),
            {'cache': HttpCache(100), 'max_age': -1}
        )

    def download(self):
        return self.downloader.download(URL, '', 5, 1)

    def test_not_modified_with_content_length(self):
        headers = {'etag': '"abc"', 'Content-Length': '7'}
        # servers may send the length of the content, which is not transferred
        self.responses = [('HTTP/1.1 200 OK', headers, b'content'), ('HTTP/1.1 304 Not Modified', headers, b'')]
        self.assertEqual(b'content', self.download())
        self.assertEqual(b'content', self.download())
        self.assertEqual('"abc"', self.wininet.requests[-1][1]['If-None-Match'])

    def test_truncated_response(self):
        self.responses = [('HTTP/1.1 200 OK', {'Content-Length': '7'}, b'cont')]
        with self.assertRaises(DownloaderException):
            self.download()

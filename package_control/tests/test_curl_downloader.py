import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..downloaders.curl_downloader import CurlDownloader
from ..downloaders.downloader_exception import DownloaderException


class CurlTimeoutTests(unittest.TestCase):

    """
    The timeout applies to stalled transfers only, not to their whole duration
    """

    def setUp(self):
        try:
            self.downloader = CurlDownloader({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        self.done = threading.Event()
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/stalled':
                    test.done.wait(8)
                    return
                self.send_response(200)
                self.send_header('Content-Length', '25')
                self.end_headers()
                for _ in range(25):
                    self.wfile.write(b'x')
                    time.sleep(0.1)

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        server.handle_error = lambda *args: None
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.url = 'http://127.0.0.1:{}'.format(server.server_port)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # runs first, so a stalled request doesn't block the shutdown
        self.addCleanup(self.done.set)

    def test_slow_download(self):
        self.assertEqual(b'x' * 25, self.downloader.download(self.url + '/slow', '', 1, 1))

    def test_stalled_download(self):
        start = time.time()
        with self.assertRaises(DownloaderException):
            self.downloader.download(self.url + '/stalled', '', 1, 1)
        self.assertLess(time.time() - start, 6)

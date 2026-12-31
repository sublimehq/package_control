from .. import downloaders
from ..downloaders.downloader_exception import DownloaderException
from ._fakes import SandboxTestCase
from ._servers import LoopbackServer
from ._tls import server_context, trust_test_ca


class UrlLibHttpsAfterHttpTests(SandboxTestCase):

    """
    Certificates are verified, no matter which protocol was used first
    """

    def setUp(self):
        super().setUp()
        self.plain = LoopbackServer(self.respond)
        self.addCleanup(self.plain.close)
        self.secure = LoopbackServer(self.respond, server_context())
        self.addCleanup(self.secure.close)
        self.downloader = downloaders.UrlLibDownloader({})
        self.addCleanup(self.downloader.close)

    def respond(self, path, headers):
        if path == '/redirect':
            return 302, {'Location': self.secure.url + '/content'}, b''
        return 200, {}, b'content'

    def download(self, url):
        return self.downloader.download(url, '', 5, 1)

    def test_user_ca_bundle_is_used(self):
        trust_test_ca(self)
        for url in (self.plain.url + '/content', self.secure.url + '/content', self.plain.url + '/redirect'):
            self.assertEqual(b'content', self.download(url), url)

    def test_untrusted_certificates_are_rejected(self):
        self.assertEqual(b'content', self.download(self.plain.url + '/content'))
        for url in (self.secure.url + '/content', self.plain.url + '/redirect'):
            with self.assertRaises(DownloaderException, msg=url):
                self.download(url)
        self.assertEqual([], self.secure.requests)

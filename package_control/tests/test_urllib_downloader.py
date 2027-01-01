import unittest
from unittest import mock
from urllib.request import Request

from .. import downloaders
from ..downloaders.downloader_exception import DownloaderException
from ..http.debuggable_http_connection import DebuggableHTTPConnection
from ..http.debuggable_http_handler import DebuggableHTTPHandler
from ..http.validating_https_connection import ValidatingHTTPSConnection
from ._fakes import SandboxTestCase
from ._servers import ConnectProxy, LoopbackServer, PROXY_PASSWORD, PROXY_USERNAME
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

    def test_certificate_of_ip_address(self):
        trust_test_ca(self)
        url = 'https://127.0.0.1:{}/content'.format(self.secure.server_port)
        self.assertEqual(b'content', self.download(url))

    def test_ip_addresses_are_compared_as_such(self):
        cert = {'subjectAltName': (('DNS', 'example.com'), ('IP Address', '0:0:0:0:0:0:0:1\n'))}
        self.assertTrue(ValidatingHTTPSConnection.matches_ip_address(cert, '::1'))
        for host in ('::2', '127.0.0.1', 'example.com'):
            self.assertFalse(ValidatingHTTPSConnection.matches_ip_address(cert, host), host)

    def test_untrusted_certificates_are_rejected(self):
        self.assertEqual(b'content', self.download(self.plain.url + '/content'))
        for url in (self.secure.url + '/content', self.plain.url + '/redirect'):
            with self.assertRaises(DownloaderException, msg=url):
                self.download(url)
        self.assertEqual([], self.secure.requests)


class UrlLibProxyCredentialsTests(SandboxTestCase):

    """
    Credentials of a proxy must not be sent to anybody else
    """

    def test_redirect_to_host_reached_without_proxy(self):
        trust_test_ca(self)
        secure = LoopbackServer(lambda path, headers: (200, {}, b'content'), server_context())
        self.addCleanup(secure.close)
        proxy = LoopbackServer(lambda path, headers: (302, {'Location': secure.url + '/content'}, b''))
        self.addCleanup(proxy.close)
        downloader = downloaders.UrlLibDownloader({'http_proxy': 'http://user:secret@' + proxy.netloc})
        self.addCleanup(downloader.close)

        self.assertEqual(b'content', downloader.download('http://example.com/a', '', 5, 1))
        self.assertIsNotNone(proxy.requests[0][1].get('Proxy-Authorization'))
        self.assertIsNone(secure.requests[0][1].get('Proxy-Authorization'))


class UrlLibTunnelTests(SandboxTestCase):

    """
    https URLs are downloaded through a tunnel, which a proxy sets up
    """

    def setUp(self):
        super().setUp()
        trust_test_ca(self)
        self.server = LoopbackServer(lambda path, headers: (200, {}, b'content'), server_context())
        self.addCleanup(self.server.close)

    def download(self, **kwargs):
        proxy = ConnectProxy(**kwargs)
        self.addCleanup(proxy.close)
        downloader = downloaders.UrlLibDownloader({
            'https_proxy': 'http://' + proxy.netloc,
            'proxy_username': PROXY_USERNAME,
            'proxy_password': PROXY_PASSWORD,
        })
        self.addCleanup(downloader.close)
        self.assertEqual(b'content', downloader.download(self.server.url + '/a', '', 3, 1))
        return proxy

    def test_basic_authentication(self):
        proxy = self.download(challenges=ConnectProxy.BASIC)
        self.assertTrue(proxy.authorizations[-1].startswith('Basic '))

    def test_digest_authentication_is_preferred(self):
        proxy = self.download(challenges=ConnectProxy.BASIC + ConnectProxy.DIGEST)
        self.assertTrue(proxy.authorizations[-1].startswith('Digest '))

    def test_header_without_space(self):
        self.download(reply=b'HTTP/1.1 200 OK\r\nConnection:keep-alive\r\nX-Broken\r\n\r\n')


class PersistentConnectionTests(unittest.TestCase):

    """
    Connections are only re-used for the server they were opened for
    """

    def open_connections(self, *requests):
        opened = []

        class Connection(DebuggableHTTPConnection):
            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return mock.Mock(**{'is_keep_alive.return_value': True})

        def connect(host, **kwargs):
            opened.append(Connection(host, **kwargs))
            return opened[-1]

        handler = DebuggableHTTPHandler()
        for request in requests:
            request.timeout = 5
            handler.do_open(connect, request)
        return [(connection.host, connection.port) for connection in opened]

    def test_connection_is_reused(self):
        self.assertEqual(
            [('example.com', 80)],
            self.open_connections(Request('http://example.com/a'), Request('http://example.com/b'))
        )

    def test_connection_to_other_port_is_not_reused(self):
        self.assertEqual(
            [('example.com', 8443), ('example.com', 80)],
            self.open_connections(Request('http://example.com:8443/a'), Request('http://example.com/b'))
        )

import os
import socket
import ssl
import sys
import threading
import time
import unittest
from unittest import mock

from ..downloaders import DOWNLOADERS, download_size_limit
from ..downloaders.downloader_exception import DownloaderException
from ._fakes import SandboxTestCase
from ._servers import LoopbackServer
from ._tls import FIXTURE, server_context, trust_test_ca


class ConnectProxy:

    """
    A proxy, which tunnels CONNECT requests

    :param ssl_context:
        An ``ssl.SSLContext`` to act as https proxy

    :param inject:
        Bytes to answer with, instead of tunneling to the server
    """

    def __init__(self, ssl_context=None, inject=None):
        self.ssl_context = ssl_context
        self.inject = inject
        self.requests = []
        self.tunneled = []
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(5)
        self.netloc = 'localhost:{}'.format(self.listener.getsockname()[1])
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self):
        self.listener.close()

    def serve(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()

    def handle(self, client):
        try:
            client.settimeout(3)
            if self.ssl_context:
                client = self.ssl_context.wrap_socket(client, server_side=True)
            head = b''
            while not head.endswith(b'\r\n\r\n'):
                head += client.recv(1) or b'\r\n\r\n'
            request = head.decode('ascii').split('\r\n')[0]
            self.requests.append(request)
            client.sendall(b'HTTP/1.1 200 Connection established\r\n\r\n')
            data = client.recv(65536)
            self.tunneled.append(data)
            if self.inject:
                client.sendall(self.inject)
                return
            port = int(request.split()[1].split(':')[1])
            server = socket.create_connection(('127.0.0.1', port), 3)
            server.sendall(data)
            thread = threading.Thread(target=self.pipe, args=(server, client), daemon=True)
            thread.start()
            self.pipe(client, server)
        except OSError:
            pass
        finally:
            client.close()

    @staticmethod
    def pipe(source, target):
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class OscryptoTestsMixin:
    def setUp(self):
        super().setUp()
        # Only test, where oscrypto is used, or known to work, as it crashes some platforms
        if not DOWNLOADERS['oscrypto'] and not (sys.platform == 'linux' and sys.version_info >= (3, 8)):
            self.skipTest('oscrypto is not supported')
        try:
            from ..downloaders.oscrypto_downloader import OscryptoDownloader
        except Exception as e:
            self.skipTest(str(e))
        self.downloader_class = OscryptoDownloader
        trust_test_ca(self)
        self.server = LoopbackServer(lambda path, headers: (200, {}, b'content'), server_context())
        self.addCleanup(self.server.close)


class OscryptoClosedConnectionTests(OscryptoTestsMixin, SandboxTestCase):
    def test_response_of_closed_connection(self):
        """
        Responses are received, even if the server closed the connection already
        """

        downloader = self.downloader_class({})
        self.addCleanup(downloader.close)
        write_request = downloader.write_request

        def write_and_wait(*args):
            write_request(*args)
            # let the response and the end of the connection arrive before reading
            time.sleep(0.5)

        downloader.write_request = write_and_wait
        self.assertEqual(b'content', downloader.download(self.server.url + '/a', '', 3, 1))


@unittest.skipUnless(sys.platform == 'linux', 'requires the OpenSSL backend')
class OscryptoOpenSslTests(OscryptoTestsMixin, SandboxTestCase):

    """
    The OpenSSL backend supports OpenSSL 3 and TLS 1.3
    """

    def setUp(self):
        super().setUp()
        from ..deps.asn1crypto import pem, x509
        from ..deps.oscrypto import errors, tls

        self.errors = errors
        self.tls = tls
        with open(os.path.join(FIXTURE, 'ca.crt'), 'rb') as f:
            self.ca = x509.Certificate.load(pem.unarmor(f.read())[2])

    def serve(self, context=None, delay=0):
        def respond(path, headers):
            time.sleep(delay)
            return 200, {}, b'content'

        server = LoopbackServer(respond, context or server_context())
        self.addCleanup(server.close)
        return server

    def connect(self, server, **kwargs):
        kwargs.setdefault('extra_trust_roots', [self.ca])
        connection = self.tls.TLSSocket(
            'localhost', server.server_port, timeout=3, session=self.tls.TLSSession(**kwargs))
        self.addCleanup(connection.close)
        return connection

    def request(self, connection):
        connection.write(b'GET /a HTTP/1.1\r\nHost: localhost\r\n\r\n')
        return connection.read_until(b'content')

    @unittest.skipUnless(getattr(ssl, 'HAS_TLSv1_3', False), 'requires TLS 1.3')
    def test_tls_1_3_session_info(self):
        connection = self.connect(self.serve())
        self.assertEqual('TLSv1.3', connection.protocol)
        self.assertIsNone(connection.session_id)
        self.assertIsNone(connection.session_ticket)

    def test_reason_of_failed_verification(self):
        from ..deps.oscrypto._openssl._libcrypto import libcrypto_version_info

        if libcrypto_version_info < (3, ):
            self.skipTest('OpenSSL 1.1.1 does not provide rejected TLS 1.3 certificates')
        # the test CA isn't trusted
        with self.assertRaises(self.errors.TLSVerificationError) as context:
            self.connect(self.serve(), extra_trust_roots=None)
        self.assertIn('issuer not found', str(context.exception))
        self.assertIn('localhost', context.exception.certificate.valid_domains)

    def test_failed_verification_does_not_break_other_connections(self):
        # the response must not be available immediately
        connection = self.connect(self.serve(delay=0.3))
        with self.assertRaises(self.errors.TLSVerificationError):
            self.connect(self.serve(), extra_trust_roots=None)
        self.assertTrue(self.request(connection).endswith(b'content'))

    def test_required_client_certificate(self):
        context = server_context()
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(os.path.join(FIXTURE, 'ca.crt'))
        server = self.serve(context)
        connection = None
        with self.assertRaisesRegex(self.errors.TLSError, 'client authentication required'):
            connection = self.connect(server)
            # TLS 1.3 reports the error after the handshake. Nothing is sent before
            # reading it, as the server would reset the connection.
            connection.read(1)
        # closing a failed connection doesn't raise
        if connection:
            connection.close()

    @unittest.skipUnless(hasattr(ssl.SSLContext, 'maximum_version'), 'requires python 3.7')
    def test_disabled_protocols(self):
        context = server_context()
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
        with self.assertRaises(self.errors.TLSError):
            self.connect(self.serve(context), protocol={'TLSv1.1'})


@unittest.skipUnless(sys.platform == 'darwin', 'tests the macOS backend')
class OscryptoMacVerificationTests(OscryptoTestsMixin, SandboxTestCase):

    """
    The reason of rejected certificates is reported
    """

    def assert_rejected(self, reason, hostname, trust_test_ca_root):
        from ..deps.asn1crypto import pem, x509
        from ..deps.oscrypto import errors, tls

        extra_trust_roots = None
        if trust_test_ca_root:
            with open(os.path.join(FIXTURE, 'ca.crt'), 'rb') as f:
                extra_trust_roots = [x509.Certificate.load(pem.unarmor(f.read())[2])]
        session = tls.TLSSession(extra_trust_roots=extra_trust_roots)
        connection = socket.create_connection(('127.0.0.1', self.server.server_port), 3)
        self.addCleanup(connection.close)
        with self.assertRaisesRegex(errors.TLSVerificationError, reason):
            tls.TLSSocket.wrap(connection, hostname, session=session)

    def test_untrusted_issuer(self):
        # validated by SecureTransport
        self.assert_rejected('issuer not found', 'localhost', False)

    def test_wrong_hostname(self):
        # validated by oscrypto, as there are additional trust roots
        self.assert_rejected('does not match', 'other.invalid', True)


class OscryptoProxyTests(OscryptoTestsMixin, SandboxTestCase):

    """
    Connections to the server are encrypted, no matter whether a proxy is used
    """

    INJECTED = b'HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\nINJECTED'

    def download(self, scheme, proxy):
        self.addCleanup(proxy.close)
        downloader = self.downloader_class({'https_proxy': '{}://{}'.format(scheme, proxy.netloc)})
        self.addCleanup(downloader.close)
        return downloader.download(self.server.url + '/a', '', 3, 2)

    def test_tls_through_proxy(self):
        proxy = ConnectProxy()
        self.assertEqual(b'content', self.download('http', proxy))
        # there may be more than one tunnel, as dropped connections are retried
        self.assertEqual({'CONNECT localhost:{} HTTP/1.1'.format(self.server.server_port)}, set(proxy.requests))
        # all of them start with a TLS handshake record
        self.assertEqual({b'\x16'}, {data[:1] for data in proxy.tunneled if data})
        self.assertEqual('/a', self.server.requests[0][0])

    def test_unencrypted_responses_are_rejected(self):
        for scheme, context in (('http', None), ('https', server_context())):
            proxy = ConnectProxy(context, self.INJECTED)
            with self.assertRaises(DownloaderException, msg=scheme):
                self.download(scheme, proxy)
            self.assertNotIn(b'GET', b''.join(proxy.tunneled))


class OscryptoSizeLimitTests(OscryptoTestsMixin, SandboxTestCase):
    def test_size_limit(self):
        patcher = mock.patch.object(download_size_limit, 'MAX_DOWNLOAD_SIZE', 1000)
        patcher.start()
        self.addCleanup(patcher.stop)
        content = b'x' * 1001
        chunked = '{:x}\r\n'.format(len(content)).encode('ascii') + content + b'\r\n0\r\n\r\n'
        for headers, body in (({}, content), ({'Transfer-Encoding': 'chunked'}, chunked)):
            self.server.respond = lambda path, _: (200, headers, body)
            downloader = self.downloader_class({})
            self.addCleanup(downloader.close)
            with self.assertRaises(download_size_limit.DownloadTooLargeError, msg=headers):
                downloader.download(self.server.url + '/a', '', 3, 1)

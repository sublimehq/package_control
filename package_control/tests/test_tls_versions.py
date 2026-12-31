import os
import socket
import ssl

from .. import downloaders
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..downloaders.downloader_exception import DownloaderException
from ..downloaders.non_clean_exit_error import NonCleanExitError
from ..http.validating_https_connection import ValidatingHTTPSConnection
from ._fakes import SandboxTestCase
from ._servers import LoopbackServer
from ._tls import FIXTURE, server_context, trust_test_ca


class TlsVersionTestsMixin:

    """
    TLS 1.0 and 1.1 are not secure anymore
    """

    def setUp(self):
        super().setUp()
        trust_test_ca(self)
        try:
            self.downloader = self.downloader_class({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        self.addCleanup(self.downloader.close)

    def serve(self, context):
        server = LoopbackServer(lambda path, headers: (200, {}, b'content'), context)
        self.addCleanup(server.close)
        return server

    def download(self, server):
        return self.downloader.download(server.url + '/a', '', 5, 1)

    def test_current_tls(self):
        self.assertEqual(b'content', self.download(self.serve(server_context())))

    def test_tls_1_0(self):
        context = server_context()
        self.limit_to_tls_1_0(context)
        server = self.serve(context)
        self.require_tls_1_0(server)
        with self.assertRaises(DownloaderException):
            self.download(server)
        self.assertEqual([], server.requests)

    @staticmethod
    def limit_to_tls_1_0(context):
        try:
            context.set_ciphers('DEFAULT:@SECLEVEL=0')
        except ssl.SSLError:
            pass  # OpenSSL 1.0
        if hasattr(context, 'maximum_version'):
            context.minimum_version = ssl.TLSVersion.TLSv1
            context.maximum_version = ssl.TLSVersion.TLSv1
        else:
            # OP_NO_TLSv1_1 and OP_NO_TLSv1_2
            context.options |= 0x10000000 | 0x08000000

    def require_tls_1_0(self, server):
        """
        Make sure the downloader isn't the only reason for the connection to fail
        """

        client = ssl.SSLContext(ssl.PROTOCOL_SSLv23)
        self.limit_to_tls_1_0(client)
        try:
            client.wrap_socket(socket.create_connection(('127.0.0.1', server.server_port), 5)).close()
        except ssl.SSLError as e:
            self.skipTest('TLS 1.0 is not available: {}'.format(e))


class UrlLibTlsVersionTests(TlsVersionTestsMixin, SandboxTestCase):
    downloader_class = downloaders.UrlLibDownloader

    def test_context(self):
        # OpenSSL 3 rejects TLS 1.0 by default, but that depends on its configuration
        context = ValidatingHTTPSConnection('localhost', ca_certs=os.path.join(FIXTURE, 'ca.crt'))._context
        if hasattr(context, 'minimum_version'):
            self.assertEqual(ssl.TLSVersion.TLSv1_2, context.minimum_version)
        else:
            self.assertTrue(context.options & ssl.OP_NO_TLSv1)


class CliTlsVersionTestsMixin(TlsVersionTestsMixin):
    def test_option(self):
        # recent binaries may reject TLS 1.0 by default, which depends on the system
        execute = self.downloader.execute
        commands = []

        def record(args, *extra, **kwargs):
            commands.append(list(args))
            return execute(args, *extra, **kwargs)

        self.downloader.execute = record
        self.download(self.serve(server_context()))
        self.assertIn(self.option, commands[0])

    def test_outdated_binary(self):
        """
        Binaries, which don't know how to require TLS 1.2, are still usable
        """

        execute = self.downloader.execute

        def old_execute(args, *extra, **kwargs):
            if self.option in args:
                error = NonCleanExitError(2)
                error.stderr = b'unknown option'
                raise error
            return execute(args, *extra, **kwargs)

        self.downloader.execute = old_execute
        self.assertEqual(b'content', self.download(self.serve(server_context())))


class CurlTlsVersionTests(CliTlsVersionTestsMixin, SandboxTestCase):
    downloader_class = downloaders.CurlDownloader
    option = '--tlsv1.2'

    def setUp(self):
        super().setUp()
        # Windows' TLS library rejects certificates, whose revocation status is
        # unknown, and the test CA doesn't publish revocation lists.
        execute = self.downloader.execute
        self.downloader.execute = lambda args, **kwargs: execute(args[:1] + ['--ssl-no-revoke'] + args[1:], **kwargs)


class WgetTlsVersionTests(CliTlsVersionTestsMixin, SandboxTestCase):
    downloader_class = downloaders.WgetDownloader
    option = '--secure-protocol=TLSv1_2'

import base64
import datetime
import hashlib
import os
import socket
import sys
import threading
import time
import unittest

from unittest import mock

from ..deps.asn1crypto import keys, pem, x509
from ._tls import FIXTURE, server_context

ED25519_PUBLIC_KEY = b'MCowBQYDK2VwAyEA4bfhO8WMCqEy8aTplvQYCfkrl9n/mOUf5Tfav7Jv1lU='

# A P-256 signature, whose integers are both shorter than 32 bytes
EC_PUBLIC_KEY = (
    b'MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAERxw+dYxJBChbun5TEY7Q9SSt6wdX0lvS+Oew1236cUzdUg96yoqL'
    b'kXrMN/Ud6PDJu+OthYOC5wLcJaEtCfeoWA=='
)
EC_MESSAGE = b'short signature 431'
EC_SIGNATURE = b'MEMCH1VDiUrz0A7X10Cr29dclrBod7eH219w7qeLkKjXwAoCIACvYVm46xDOWk5voDt2if5Fa88lydeIKZcSmLYkbE+m'


def _read_certificate(name):
    with open(os.path.join(FIXTURE, name), 'rb') as f:
        return x509.Certificate.load(pem.unarmor(f.read())[2])


class Server:

    """
    A server on the loopback interface, handling a single connection

    :param handler:
        A callable, which gets the connected socket

    :param context:
        An ``ssl.SSLContext`` to use TLS
    """

    def __init__(self, handler, context=None):
        self.handler = handler
        self.context = context
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self):
        self.listener.close()

    def serve(self):
        try:
            connection = self.listener.accept()[0]
            connection.settimeout(5)
            if self.context:
                connection = self.context.wrap_socket(connection, server_side=True)
            try:
                self.handler(connection)
                # Wait for the client to close the connection. Closing it with
                # unread data resets it, which makes Windows discard data the
                # client has not read yet.
                while connection.recv(65536):
                    pass
            finally:
                connection.close()
        except OSError:
            pass


@unittest.skipUnless(sys.platform == 'win32', 'requires the Windows backend')
class OscryptoWindowsTlsTests(unittest.TestCase):
    def setUp(self):
        from ..deps.oscrypto import errors, tls
        from ..deps.oscrypto._win._secur32 import secur32, Secur32Const, handle_error

        self.errors = errors
        self.tls = tls
        self.secur32 = secur32
        self.const = Secur32Const
        self.handle_error = handle_error

    def serve(self, handler, context=None):
        server = Server(handler, context)
        self.addCleanup(server.close)
        return server

    def connect(self, server):
        session = self.tls.TLSSession(extra_trust_roots=[_read_certificate('ca.crt')])
        connection = self.tls.TLSSocket('localhost', server.port, timeout=5, session=session)
        self.addCleanup(connection.close)
        return connection

    def check_writes(self, chunks, ciphers=None):
        data = b''.join(chunks)

        def handler(connection):
            received = b''
            while len(received) < len(data):
                chunk = connection.recv(65536)
                if not chunk:
                    break
                received += chunk
            connection.sendall(hashlib.sha256(received).hexdigest().encode('ascii') + b'\n')

        context = server_context()
        if ciphers:
            context.set_ciphers(ciphers)
        connection = self.connect(self.serve(handler, context))
        if ciphers:
            self.assertIn('_CBC_', connection.cipher_suite)
        for chunk in chunks:
            connection.write(chunk)
        self.assertEqual(hashlib.sha256(data).hexdigest().encode('ascii') + b'\n', connection.read_line())

    def test_write_exceeding_a_record(self):
        self.check_writes([bytes(bytearray(range(256))) * 400])

    def test_writes_of_changing_size_with_cbc_cipher(self):
        # offer several suites, as not every Windows supports all of them
        ciphers = 'ECDHE-RSA-AES128-SHA256:ECDHE-RSA-AES256-SHA384:ECDHE-RSA-AES128-SHA:ECDHE-RSA-AES256-SHA'
        self.check_writes([b'a' * 15, b'b' * 16, b'c', b'd' * 31], ciphers)

    def test_certificate(self):
        server = self.serve(lambda connection: None, server_context())
        connection = self.connect(server)
        self.assertEqual('localhost', connection.certificate.subject.native['common_name'])
        self.assertEqual([], connection.intermediates)

    def test_renegotiation_keeps_decrypted_data(self):
        def handler(connection):
            connection.sendall(b'first\n')
            connection.sendall(b'second\n')

        connection = self.connect(self.serve(handler, server_context()))
        # let both records arrive, before reading
        time.sleep(0.5)

        decrypt_message = self.secur32.DecryptMessage
        calls = []

        def fake_decrypt_message(*args):
            calls.append(None)
            # the second record is treated as request to renegotiate
            return self.const.SEC_I_RENEGOTIATE if len(calls) == 2 else decrypt_message(*args)

        with mock.patch.object(self.secur32, 'DecryptMessage', fake_decrypt_message):
            with mock.patch.object(connection, '_handshake'):
                self.assertEqual(b'first\n', connection.read(100))

    def handshake_result(self, server_bytes, result):
        """
        Connect to a server sending ``server_bytes``, which SChannel rejects with ``result``
        """

        initialize = self.secur32.InitializeSecurityContextW
        calls = []

        def fake_initialize(*args):
            calls.append(None)
            return initialize(*args) if len(calls) == 1 else result

        server = self.serve(lambda connection: connection.sendall(server_bytes))
        with mock.patch.object(self.secur32, 'InitializeSecurityContextW', fake_initialize):
            self.tls.TLSSocket('localhost', server.port, timeout=5)

    def test_internal_error_without_dh_params(self):
        with self.assertRaises(self.errors.TLSError):
            self.handshake_result(b'\x15\x03\x03\x00\x02\x02\x50', self.const.SEC_E_INTERNAL_ERROR)

    def test_invalid_certificate_signature(self):
        def sized(data):
            return len(data).to_bytes(3, 'big') + data

        message = b'\x0b' + sized(sized(sized(_read_certificate('ca.crt').dump())))
        record = b'\x16\x03\x03' + len(message).to_bytes(2, 'big') + message
        with self.assertRaises(self.errors.TLSVerificationError):
            # TRUST_E_CERT_SIGNATURE
            self.handshake_result(record, 0x80096004)

    def test_error_messages(self):
        import ctypes

        with self.assertRaisesRegex(self.errors.TLSError, 'out of order'):
            self.handle_error(0x80090310)

        with self.assertRaises(OSError) as context:
            self.handle_error(0x80090331)
        self.assertIn(ctypes.FormatError(0x80090331 - 0x100000000), str(context.exception))


@unittest.skipUnless(sys.platform == 'win32', 'requires the Windows backend')
class OscryptoWindowsTrustListTests(unittest.TestCase):
    def certificate(self, name, serial_number, not_after=None):
        certificate = _read_certificate(name)
        certificate['tbs_certificate']['serial_number'] = serial_number
        if not_after is not None:
            certificate['tbs_certificate']['validity']['not_after'] = x509.Time({'utc_time': not_after})
        return certificate.dump(force=True)

    def extract(self, **stores):
        """
        Extract the trust list from in memory stores, instead of the system stores
        """

        from ..deps.oscrypto._win import trust_list
        crypt32 = trust_list.crypt32

        def open_store(provider, name):
            handle = crypt32.CertOpenStore(b'Memory', 1, None, 0, None)
            for data in stores.get(name, []):
                self.assertTrue(crypt32.CertAddEncodedCertificateToStore(handle, 1, data, len(data), 4, None))
            return handle

        with mock.patch.object(crypt32, 'CertOpenSystemStoreW', open_store):
            return sorted(data for data, _, _ in trust_list.extract_from_system())

    def test_disallowed_certificates(self):
        trusted = self.certificate('ca.crt', 1)
        disallowed = self.certificate('ca.crt', 2)
        self.assertEqual([trusted], self.extract(ROOT=[trusted, disallowed], Disallowed=[disallowed]))

    def test_intermediate_certificate_store(self):
        intermediate = self.certificate('server.crt', 1)
        # self-issued certificates are only trusted, if they are in the root store
        untrusted = self.certificate('ca.crt', 2)
        self.assertEqual([intermediate], self.extract(CA=[intermediate, untrusted]))

    def test_expiry_is_independent_of_the_timezone(self):
        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        hour = datetime.timedelta(hours=1)
        expired = self.certificate('ca.crt', 1, now - hour)
        valid = self.certificate('ca.crt', 2, now + hour)
        self.assertEqual([valid], self.extract(ROOT=[expired, valid]))


@unittest.skipUnless(sys.platform == 'win32', 'requires the Windows backend')
class OscryptoWindowsAsymmetricTests(unittest.TestCase):
    def setUp(self):
        from ..deps.oscrypto import asymmetric, errors
        from ..deps.oscrypto._win import asymmetric as win_asymmetric

        self.asymmetric = asymmetric
        self.errors = errors
        self.win_asymmetric = win_asymmetric

    def test_load_pkcs12(self):
        _, certificate, extra_certificates = self.asymmetric.load_pkcs12(os.path.join(FIXTURE, 'server.p12'), b'pw')
        self.assertEqual(_read_certificate('server.crt').dump(), certificate.asn1.dump())
        self.assertEqual('rsa', certificate.public_key.algorithm)
        self.assertEqual(
            [_read_certificate('ca.crt').dump()],
            [extra.asn1.dump() for extra in extra_certificates]
        )

    def test_load_public_key_of_invalid_type(self):
        with self.assertRaises(TypeError):
            self.asymmetric.load_public_key(5)

    def test_unsupported_algorithm(self):
        key = keys.PublicKeyInfo.load(base64.b64decode(ED25519_PUBLIC_KEY))
        with self.assertRaises(self.errors.AsymmetricKeyError):
            self.asymmetric.load_public_key(key)

    def test_public_key_of_pss_private_key(self):
        with open(os.path.join(FIXTURE, 'server.key'), 'rb') as f:
            key = keys.PrivateKeyInfo.load(pem.unarmor(f.read())[2])
        key['private_key_algorithm'] = keys.PrivateKeyAlgorithm({'algorithm': 'rsassa_pss'})
        private_key = self.asymmetric.load_private_key(keys.PrivateKeyInfo.load(key.dump(force=True)))
        self.assertEqual('rsassa_pss', private_key.public_key.algorithm)

    def test_ecdsa_signature_with_short_integers(self):
        public_key = self.asymmetric.load_public_key(base64.b64decode(EC_PUBLIC_KEY))
        signature = base64.b64decode(EC_SIGNATURE)

        bcrypt = self.win_asymmetric.bcrypt
        with mock.patch.object(bcrypt, 'BCryptVerifySignature', side_effect=bcrypt.BCryptVerifySignature) as verify:
            self.asymmetric.ecdsa_verify(public_key, signature, EC_MESSAGE, 'sha256')
        # Windows expects both integers to have the size of the curve
        self.assertEqual(64, verify.call_args[0][5])

        with self.assertRaises(self.errors.SignatureError):
            self.asymmetric.ecdsa_verify(public_key, signature, EC_MESSAGE + b'.', 'sha256')

    def test_dh_parameters_have_the_requested_size(self):
        bytes_from_buffer = self.win_asymmetric.bytes_from_buffer

        def leading_zero(*args):
            return b'\x00' + bytes_from_buffer(*args)[1:]

        with mock.patch.object(self.win_asymmetric, 'bytes_from_buffer', leading_zero):
            with mock.patch.object(self.win_asymmetric, '_is_prime', return_value=True):
                parameters = self.asymmetric.generate_dh_parameters(512)
        self.assertEqual(512, parameters['p'].native.bit_length())

    def test_generate_pair_closes_algorithm_handles(self):
        open_handle = self.win_asymmetric.open_alg_handle
        close_handle = self.win_asymmetric.close_alg_handle
        with mock.patch.object(self.win_asymmetric, 'open_alg_handle', side_effect=open_handle) as opened:
            with mock.patch.object(self.win_asymmetric, 'close_alg_handle', side_effect=close_handle) as closed:
                self.asymmetric.generate_pair('rsa', 1024)
        self.assertEqual(opened.call_count, closed.call_count)

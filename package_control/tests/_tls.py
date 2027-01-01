"""
TLS for test servers on the loopback interface

The certificates of ``fixture-tls`` are only meant for testing. They must never
be trusted outside of the tests, as the private key of the CA is public.

macOS rejects server certificates, which are valid for more than 825 days. To not
let the tests expire, a short living one is signed for each server.
"""

import datetime
import hashlib
import os
import ssl
import tempfile

from .. import sys_path
from ..deps.asn1crypto import keys, pem, x509

FIXTURE = os.path.join(os.path.dirname(__file__), 'fixture-tls')


def _read_pem(name):
    with open(os.path.join(FIXTURE, name), 'rb') as f:
        return pem.unarmor(f.read())[2]


def _sign(data):
    """
    Sign with the CA's private key, using RSASSA-PKCS1-v1_5 and SHA-256

    It is done in pure Python, as no library to do so is available on all platforms.
    """

    key = keys.PrivateKeyInfo.load(_read_pem('ca.key'))['private_key'].parsed
    modulus = key['modulus'].native
    length = (modulus.bit_length() + 7) // 8
    # DER encoded DigestInfo of a SHA-256 hash
    digest_info = b'\x30\x31\x30\x0d\x06\x09\x60\x86\x48\x01\x65\x03\x04\x02\x01\x05\x00\x04\x20'
    digest_info += hashlib.sha256(data).digest()
    message = b'\x00\x01' + b'\xff' * (length - len(digest_info) - 3) + b'\x00' + digest_info
    signature = pow(int.from_bytes(message, 'big'), key['private_exponent'].native, modulus)
    return signature.to_bytes(length, 'big')


def _server_certificate():
    """
    :return:
        The PEM encoded certificate of ``localhost``, which is valid for some days
    """

    certificate = x509.Certificate.load(_read_pem('server.crt'))
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    certificate['tbs_certificate']['validity'] = {
        'not_before': x509.Time({'utc_time': now - datetime.timedelta(days=1)}),
        'not_after': x509.Time({'utc_time': now + datetime.timedelta(days=30)})
    }
    certificate['signature_value'] = _sign(certificate['tbs_certificate'].dump(force=True))
    return pem.armor('CERTIFICATE', certificate.dump(force=True))


def server_context():
    """
    :return:
        An ``ssl.SSLContext`` to run a server on ``localhost``
    """

    context = ssl.SSLContext(getattr(ssl, 'PROTOCOL_TLS_SERVER', ssl.PROTOCOL_SSLv23))
    handle, certificate_path = tempfile.mkstemp(suffix='.crt')
    try:
        with os.fdopen(handle, 'wb') as f:
            f.write(_server_certificate())
        context.load_cert_chain(certificate_path, os.path.join(FIXTURE, 'server.key'))
    finally:
        os.remove(certificate_path)
    # OpenSSL 1.0.2, as used by ST3, only offers ECDHE cipher suites, if a curve is
    # set. Windows' curl may fail to connect without them.
    context.set_ecdh_curve('prime256v1')
    return context


def trust_test_ca(test_case):
    """
    Add the test CA to a temporary user CA bundle

    :param test_case:
        A ``SandboxTestCase``
    """

    config_dir = test_case.make_dir('Config')
    test_case.patch(sys_path, 'user_config_dir', lambda: config_dir)
    with open(os.path.join(FIXTURE, 'ca.crt'), 'rb') as source:
        with open(os.path.join(config_dir, 'Package Control.user-ca-bundle'), 'wb') as target:
            target.write(source.read())

"""
TLS for test servers on the loopback interface

The certificates of ``fixture-tls`` are only meant for testing. The CA's private
key has been discarded after signing the certificate of ``localhost``.
"""

import os
import ssl

from .. import sys_path

FIXTURE = os.path.join(os.path.dirname(__file__), 'fixture-tls')


def server_context():
    """
    :return:
        An ``ssl.SSLContext`` to run a server on ``localhost``
    """

    context = ssl.SSLContext(getattr(ssl, 'PROTOCOL_TLS_SERVER', ssl.PROTOCOL_SSLv23))
    context.load_cert_chain(os.path.join(FIXTURE, 'server.crt'), os.path.join(FIXTURE, 'server.key'))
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

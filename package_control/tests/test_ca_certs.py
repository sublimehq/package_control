import os

from .. import ca_certs, sys_path
from ._fakes import SandboxTestCase


def certificate(name):
    return '-----BEGIN CERTIFICATE-----\n{}\n-----END CERTIFICATE-----\n'.format(name * 100)


class MergedCaBundleTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        config_dir = self.make_dir('Config')
        self.system_bundle = os.path.join(config_dir, 'system.crt')
        self.user_bundle = os.path.join(config_dir, 'Package Control.user-ca-bundle')
        self.patch(sys_path, 'user_config_dir', lambda: config_dir)
        self.patch(ca_certs, 'get_system_ca_bundle_path', lambda settings, ca_bundle_dir: self.system_bundle)
        self.write(self.system_bundle, certificate('s'), 200)
        self.write(self.user_bundle, certificate('u'), 200)

    def write(self, path, content, age):
        with open(path, 'w') as fobj:
            fobj.write(content)
        timestamp = os.path.getmtime(path) - age
        os.utime(path, (timestamp, timestamp))

    def merged(self):
        with open(ca_certs.get_ca_bundle_path({})) as fobj:
            content = fobj.read()
        # age the bundle, as changes may happen within the resolution of timestamps
        path = ca_certs.get_ca_bundle_path({})
        timestamp = os.path.getmtime(path) - 100
        os.utime(path, (timestamp, timestamp))
        return content

    def test_user_certificates(self):
        self.assertEqual(certificate('s') + certificate('u'), self.merged())
        self.write(self.user_bundle, certificate('v'), 0)
        self.assertEqual(certificate('s') + certificate('v'), self.merged())

    def test_removed_user_certificates_are_no_longer_trusted(self):
        self.assertIn(certificate('u'), self.merged())
        for content in ('', '\n'):
            self.write(self.user_bundle, content, 0)
            self.assertEqual(certificate('s'), self.merged())

    def test_deleted_user_bundle(self):
        self.assertIn(certificate('u'), self.merged())
        os.remove(self.user_bundle)
        self.assertEqual(certificate('s'), self.merged())

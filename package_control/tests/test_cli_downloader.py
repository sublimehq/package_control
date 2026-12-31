import base64
import os
import stat
import subprocess
import tempfile
import unittest

from .. import downloaders
from ..downloaders import cli_downloader
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ._fakes import patch_in_this_thread
from ._servers import LoopbackServer

PASSWORD = 'SECRET p\u00e4ss "w\\o#rd'
PROXY_PASSWORD = 'PROXY-SECRET'


def basic(username, password):
    # curl and wget send credentials in the encoding of the operating system
    encoding = 'mbcs' if os.name == 'nt' else 'utf-8'
    return 'Basic ' + base64.b64encode('{}:{}'.format(username, password).encode(encoding)).decode('ascii')


class CliCredentialTestsMixin:

    """
    Command lines and temporary files of other users' processes can be read
    """

    def setUp(self):
        self.server = LoopbackServer(self.respond)
        self.addCleanup(self.server.close)

        self.commands = []
        self.directories = set()
        self.environment = {}
        popen = subprocess.Popen

        def spy(args, **kwargs):
            self.commands.append(args)
            for flag in ('-o', '--dump-header'):
                if flag in args:
                    directory = os.path.dirname(args[args.index(flag) + 1])
                    self.directories.add((directory, stat.S_IMODE(os.stat(directory).st_mode)))
            if self.environment:
                kwargs['env'] = dict(kwargs.get('env') or os.environ, **self.environment)
            return popen(args, **kwargs)

        for target, name, replacement in (
            (cli_downloader.subprocess, 'Popen', spy),
            # don't modify the environment of other processes
            (os, 'putenv', lambda name, value: None),
        ):
            patcher = patch_in_this_thread(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def respond(self, path, headers):
        if path.startswith('http://'):
            if headers.get('Proxy-Authorization') != basic('proxy-user', PROXY_PASSWORD):
                return 407, {'Proxy-Authenticate': 'Basic realm="proxy"'}, b''
        if headers.get('Authorization') != basic('user', PASSWORD):
            return 401, {'WWW-Authenticate': 'Basic realm="test"'}, b''
        return 200, {}, b'content'

    def download(self, **settings):
        credentials = ['user', PASSWORD]
        settings['http_basic_auth'] = {
            self.server.netloc: credentials,
            'http://' + self.server.netloc: credentials,
        }
        try:
            downloader = self.downloader_class(settings)
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        return downloader.download(self.server.url + '/a', '', 5, 1)

    def assert_secrets_are_hidden(self):
        self.assertTrue(self.commands)
        for args in self.commands:
            self.assertNotIn('SECRET', ' '.join(args))
        self.assertTrue(self.directories)
        for directory, mode in self.directories:
            if os.name != 'nt':
                self.assertEqual(0, mode & 0o077, directory)
            self.assertFalse(os.path.exists(directory))
        self.assertNotEqual(tempfile.gettempdir(), directory)

    def test_basic_auth(self):
        self.assertEqual(b'content', self.download())
        self.assert_secrets_are_hidden()

    def test_proxy_auth(self):
        self.environment = {'http_proxy': self.server.url}
        self.assertEqual(b'content', self.download(
            http_proxy=self.server.url, proxy_username='proxy-user', proxy_password=PROXY_PASSWORD
        ))
        self.assertTrue(self.server.requests[-1][0].startswith('http://'))
        self.assert_secrets_are_hidden()


class CurlCredentialTests(CliCredentialTestsMixin, unittest.TestCase):
    downloader_class = downloaders.CurlDownloader


class WgetCredentialTests(CliCredentialTestsMixin, unittest.TestCase):
    downloader_class = downloaders.WgetDownloader

    def test_user_wgetrc_is_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'wgetrc')
            with open(path, 'w') as fobj:
                fobj.write('header = X-Test: kept')
            # `mock.patch.dict()` would re-set all variables, which breaks ST's ssl module
            original = os.environ.get('WGETRC')
            os.environ['WGETRC'] = path
            try:
                self.assertEqual(b'content', self.download())
            finally:
                if original is None:
                    del os.environ['WGETRC']
                else:
                    os.environ['WGETRC'] = original
        self.assertEqual('kept', self.server.requests[-1][1].get('X-Test'))

import base64
import os
import socket
import stat
import subprocess
import tempfile
import threading
import unittest

from .. import downloaders
from ..downloaders import cli_downloader
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..downloaders.downloader_exception import DownloaderException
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
        self.password = PASSWORD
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
        if headers.get('Authorization') != basic('user', self.password):
            return 401, {'WWW-Authenticate': 'Basic realm="test"'}, b''
        return 200, {}, b'content'

    def download(self, **settings):
        credentials = ['user', self.password]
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

    def test_password_with_surrounding_spaces(self):
        self.password = ' SECRET spaced '
        self.assertEqual(b'content', self.download())
        self.assert_secrets_are_hidden()
        for args in self.commands:
            self.assertNotIn('Basic ', ' '.join(args))

    def test_proxy_auth(self):
        self.environment = {'http_proxy': self.server.url}
        self.assertEqual(b'content', self.download(
            http_proxy=self.server.url, proxy_username='proxy-user', proxy_password=PROXY_PASSWORD
        ))
        self.assertTrue(self.server.requests[-1][0].startswith('http://'))
        self.assert_secrets_are_hidden()


class CliTimeoutTestsMixin:
    def test_repeated_timeouts(self):
        release = threading.Event()

        def respond(path, headers):
            release.wait(10)
            return 200, {}, b''

        server = LoopbackServer(respond)
        self.addCleanup(server.close)
        self.addCleanup(release.set)
        try:
            downloader = self.downloader_class({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))

        with self.assertRaisesRegex(DownloaderException, 'Error. Timed out downloading .* after 2 attempts'):
            downloader.download(server.url + '/a', 'Error.', 1, 2)
        # the program must not keep retrying on its own
        self.assertEqual(self.requests_per_attempt * 2, len(server.requests))

    def test_connection_closed_by_server(self):
        """
        A re-used connection, which the server has closed, is replaced
        """

        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(2)
        self.addCleanup(listener.close)
        responses = (
            b'HTTP/1.1 302 Found\r\nLocation: /b\r\nContent-Length: 0\r\n\r\n',
            b'HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\ncontent',
        )

        def serve():
            try:
                for response in responses:
                    connection = listener.accept()[0]
                    connection.settimeout(3)
                    with connection:
                        connection.recv(65536)
                        connection.sendall(response)
                        # close without answering the next request
                        connection.recv(65536)
            except OSError:
                pass

        threading.Thread(target=serve, daemon=True).start()
        try:
            downloader = self.downloader_class({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))

        url = 'http://127.0.0.1:{}/a'.format(listener.getsockname()[1])
        self.assertEqual(b'content', downloader.download(url, '', 3, 1))


class CurlTimeoutTests(CliTimeoutTestsMixin, unittest.TestCase):
    downloader_class = downloaders.CurlDownloader
    requests_per_attempt = 1


class WgetTimeoutTests(CliTimeoutTestsMixin, unittest.TestCase):
    downloader_class = downloaders.WgetDownloader
    requests_per_attempt = 2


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

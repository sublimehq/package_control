import base64
import io
import os
import sys
import unittest
from unittest import mock

from .. import downloaders
from ..downloaders.binary_not_found_error import BinaryNotFoundError
from ..text import redact
from ._servers import LoopbackServer


class RedactTests(unittest.TestCase):
    def test_headers(self):
        self.assertEqual(
            'GET / HTTP/1.1\r\nAuthorization: Basic [redacted]\r\nproxy-authorization: Digest [redacted]\r\nA: b',
            redact(
                'GET / HTTP/1.1\r\nAuthorization: Basic abc=\r\nproxy-authorization: Digest a="b", c="d"\r\nA: b'
            )
        )
        self.assertEqual('Authorization: [redacted]', redact('Authorization: secret'))
        self.assertEqual('Proxy-Authenticate: Basic realm="x"', redact('Proxy-Authenticate: Basic realm="x"'))

    def test_urls(self):
        self.assertEqual('http://[redacted]@proxy:80/a', redact('http://user:p@ss@proxy:80/a'))
        for url in ('https://example.com/a@b', 'https://example.com?mail=a@b'):
            self.assertEqual(url, redact(url))

    def test_configured_passwords(self):
        settings = {'proxy_password': 'one', 'http_basic_auth': {'a': ['user', 'two'], 'b': 'invalid'}}
        self.assertEqual('[redacted] user [redacted]', redact('one user two', settings))
        self.assertIsNone(redact(None, settings))


class DebugOutputTestsMixin:

    """
    Debug output is often shared to get help, so it must not contain credentials
    """

    def respond(self, path, headers):
        if headers.get('Authorization'):
            return 200, {}, b'content'
        return 401, {'WWW-Authenticate': 'Basic realm="test"'}, b''

    def debug_output(self, **settings):
        server = LoopbackServer(self.respond)
        self.addCleanup(server.close)
        credentials = ['user', 'AUTH-SECRET']
        settings.update(
            debug=True,
            http_basic_auth={server.netloc: credentials, 'http://' + server.netloc: credentials},
            proxy_username='proxy-user',
            proxy_password='PROXY-SECRET',
        )
        if settings.get('http_proxy'):
            # the server acts as proxy
            settings['http_proxy'] = 'http://url-user:URL-SECRET@' + server.netloc
        try:
            downloader = self.downloader_class(settings)
        except BinaryNotFoundError as e:
            self.skipTest(str(e))
        self.addCleanup(downloader.close)

        output = io.StringIO()
        # don't modify the environment of subprocesses
        with mock.patch.object(os, 'putenv'), mock.patch.object(sys, 'stdout', output):
            self.assertEqual(b'content', downloader.download(server.url + '/a', '', 5, 1))
        return output.getvalue()

    def assert_redacted(self, output):
        encoded = base64.b64encode(b'user:AUTH-SECRET').decode('ascii')
        for secret in ('AUTH-SECRET', 'PROXY-SECRET', 'URL-SECRET', encoded):
            self.assertNotIn(secret, output)
        if self.logs_requests(output):
            self.assertIn('Authorization: Basic [redacted]', output)

    def logs_requests(self, output):
        return True

    def test_credentials_are_redacted(self):
        self.assert_redacted(self.debug_output())


class UrlLibDebugOutputTests(DebugOutputTestsMixin, unittest.TestCase):
    downloader_class = downloaders.UrlLibDownloader

    def test_proxy_credentials_are_redacted(self):
        output = self.debug_output(http_proxy=True)
        self.assert_redacted(output)
        self.assertIn('Proxy-Authorization: Basic [redacted]', output)


class CurlDebugOutputTests(DebugOutputTestsMixin, unittest.TestCase):
    downloader_class = downloaders.CurlDownloader


class WgetDebugOutputTests(DebugOutputTestsMixin, unittest.TestCase):
    downloader_class = downloaders.WgetDownloader

    def logs_requests(self, output):
        # wget needs debug support to log requests, which e.g. Homebrew disables
        return 'Wget HTTP Debug Write' in output

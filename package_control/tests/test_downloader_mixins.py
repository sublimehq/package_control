import builtins
import bz2
import errno
import gzip
import os
import time
import unittest
import zlib

from .. import cache
from ..downloaders.basic_auth_downloader import BasicAuthDownloader
from ..downloaders.caching_downloader import CachingDownloader
from ..downloaders.decoding_downloader import DecodingDownloader
from ..downloaders.downloader_exception import DownloaderException
from ..downloaders.limiting_downloader import LimitingDownloader
from ..downloaders.rate_limit_exception import RateLimitException
from ..http_cache import HttpCache
from ._fakes import SandboxTestCase

URL = 'https://example.com/channel.json'


class MemoryCacheTests(unittest.TestCase):
    KEY = 'package_control.tests.test_downloader_mixins'

    def tearDown(self):
        cache.set_cache(self.KEY, None, ttl=-1)

    def test_value(self):
        self.assertEqual('default', cache.get_cache(self.KEY, 'default'))
        cache.set_cache(self.KEY, 'value')
        self.assertEqual('value', cache.get_cache(self.KEY, 'default'))

    def test_expired_value(self):
        cache.set_cache(self.KEY, 'value', ttl=-1)
        self.assertEqual('default', cache.get_cache(self.KEY, 'default'))


class HttpCacheTests(SandboxTestCase):
    def setUp(self):
        super().setUp()
        self.cache = HttpCache(100)

    def make_older(self, key, seconds):
        timestamp = time.time() - seconds
        os.utime(self.cache.path(key), (timestamp, timestamp))

    def test_content(self):
        self.assertIs(False, self.cache.get('key'))
        self.assertFalse(self.cache.has('key'))
        self.cache.set('key', b'content')
        self.assertEqual(b'content', self.cache.get('key'))
        self.assertTrue(self.cache.has('key'))

    def test_failed_write_keeps_entry(self):
        self.cache.set('key', b'old content')
        real_open = open

        def full_disk(path, mode='r', *args, **kwargs):
            fobj = real_open(path, mode, *args, **kwargs)
            if 'w' in mode:
                with fobj:
                    fobj.write(b'new')
                raise OSError(errno.ENOSPC, 'No space left on device')
            return fobj

        self.patch(builtins, 'open', full_disk)
        with self.assertRaises(OSError):
            self.cache.set('key', b'new content')
        self.assertEqual(b'old content', self.cache.get('key'))
        self.assertEqual(['key'], os.listdir(self.cache.base_path))

    def test_unusable_entries_do_not_raise(self):
        self.cache.set('key', b'content')

        def denied(*args, **kwargs):
            raise PermissionError(errno.EACCES, 'Permission denied')

        self.patch(builtins, 'open', denied)
        self.patch(os, 'stat', denied)
        self.patch(os, 'utime', denied)
        self.assertIs(False, self.cache.get('key'))
        self.assertGreater(self.cache.age('key'), 10 * 365 * 24 * 3600)
        self.cache.touch('key')

    def test_age(self):
        self.cache.set('key', b'')
        self.make_older('key', 50)
        self.assertAlmostEqual(50, self.cache.age('key'), delta=5)
        self.cache.touch('key')
        self.assertAlmostEqual(0, self.cache.age('key'), delta=5)
        # must not fail, but be older than any limit
        self.cache.touch('missing')
        self.assertGreater(self.cache.age('missing'), 10 * 365 * 24 * 3600)

    def test_prune(self):
        self.cache.set('old', b'')
        self.cache.set('new', b'')
        self.make_older('old', 200)
        self.make_older('new', 50)
        self.cache.prune()
        self.assertFalse(self.cache.has('old'))
        self.assertTrue(self.cache.has('new'))

    def test_prune_deleted_cache(self):
        os.rmdir(self.cache.base_path)
        self.cache.prune()


class CachingDownloaderTests(SandboxTestCase):
    HEADERS = {'etag': '"abc"', 'last-modified': 'Fri, 25 Dec 2026 00:00:00 GMT'}

    def setUp(self):
        super().setUp()
        self.downloader = CachingDownloader()
        self.downloader.settings = {'cache': HttpCache(100)}

    def request(self, status, headers, content, method='GET'):
        return self.downloader.cache_result(method, URL, status, headers, content)

    def test_conditional_request(self):
        self.assertEqual({}, self.downloader.add_conditional_headers(URL, {}))
        self.assertEqual(b'content', self.request(200, self.HEADERS, b'content'))
        self.assertEqual(
            {'If-None-Match': self.HEADERS['etag'], 'If-Modified-Since': self.HEADERS['last-modified']},
            self.downloader.add_conditional_headers(URL, {})
        )
        self.assertEqual(b'content', self.request(304, {}, b''))
        self.assertEqual(b'content', self.downloader.retrieve_cached(URL))
        self.assertFalse(self.downloader.retrieve_cached(URL + '?other'))

    def test_no_conditional_request_without_content(self):
        # otherwise an empty response would be received
        self.request(200, self.HEADERS, b'content')
        cache = self.downloader.settings['cache']
        os.remove(cache.path(self.downloader.generate_key(URL)))
        self.assertEqual({}, self.downloader.add_conditional_headers(URL, {}))

    def test_new_etag_is_not_stored_for_old_content(self):
        self.request(200, self.HEADERS, b'old')
        cache = self.downloader.settings['cache']
        content_key = self.downloader.generate_key(URL)
        set_entry = cache.set

        def fail_content(key, content):
            if key == content_key:
                raise OSError(errno.ENOSPC, 'No space left on device')
            set_entry(key, content)

        self.patch(cache, 'set', fail_content)
        self.assertEqual(b'new', self.request(200, dict(self.HEADERS, etag='"def"'), b'new'))
        headers = self.downloader.add_conditional_headers(URL, {})
        self.assertEqual(self.HEADERS['etag'], headers['If-None-Match'])

    def test_unwritable_cache(self):
        def full_disk(key, content):
            raise OSError(errno.ENOSPC, 'No space left on device')

        self.patch(self.downloader.settings['cache'], 'set', full_disk)
        self.assertEqual(b'content', self.request(200, self.HEADERS, b'content'))
        self.assertEqual({}, self.downloader.add_conditional_headers(URL, {}))

    def test_cached_content_which_cannot_be_touched(self):
        # e.g. files owned by another user
        self.request(200, self.HEADERS, b'content')

        def denied(*args, **kwargs):
            raise PermissionError(errno.EPERM, 'Operation not permitted')

        self.patch(os, 'utime', denied)
        self.assertEqual(b'content', self.request(304, {}, b''))

    def test_responses_not_to_be_cached(self):
        for args in (
            (404, self.HEADERS, b'content'),
            (200, {}, b'content'),
            (200, dict(self.HEADERS, **{'cache-control': 'max-age=0, no-store'}), b'content'),
            (200, dict(self.HEADERS, **{'content-type': 'application/zip'}), b'content'),
            (200, dict(self.HEADERS, **{'content-type': 'application/octet-stream'}), b'content'),
            (200, self.HEADERS, b'content', 'HEAD'),
        ):
            self.assertEqual(b'content', self.request(*args))
            self.assertFalse(self.downloader.retrieve_cached(URL), args)

    def test_is_cache_fresh(self):
        self.assertFalse(self.downloader.is_cache_fresh(URL))
        self.request(200, self.HEADERS, b'content')
        self.assertTrue(self.downloader.is_cache_fresh(URL))
        self.downloader.settings['max_age'] = -1
        self.assertFalse(self.downloader.is_cache_fresh(URL))

    def test_validated_cache_becomes_fresh(self):
        self.request(200, self.HEADERS, b'content')
        path = self.downloader.settings['cache'].path(self.downloader.generate_key(URL))
        os.utime(path, (0, 0))
        self.assertFalse(self.downloader.is_cache_fresh(URL))
        self.request(304, {}, b'')
        self.assertTrue(self.downloader.is_cache_fresh(URL))

    def test_disabled_cache(self):
        self.downloader.settings = {}
        self.assertEqual(b'content', self.request(200, self.HEADERS, b'content'))
        self.assertFalse(self.downloader.is_cache_fresh(URL))
        self.assertFalse(self.downloader.retrieve_cached(URL))
        self.assertEqual({}, self.downloader.add_conditional_headers(URL, {}))


class DecodingDownloaderTests(unittest.TestCase):
    CONTENT = b'content' * 100

    def responses(self):
        raw_deflate = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
        return (
            ('gzip', gzip.compress(self.CONTENT)),
            ('bzip2', bz2.compress(self.CONTENT)),
            ('deflate', zlib.compress(self.CONTENT)),
            # sent by some servers in violation of the standard
            ('deflate', raw_deflate.compress(self.CONTENT) + raw_deflate.flush()),
        )

    def test_decode(self):
        downloader = DecodingDownloader()
        for encoding, response in self.responses():
            self.assertIn(encoding, downloader.supported_encodings())
            self.assertEqual(self.CONTENT, downloader.decode_response(encoding, response))
        for encoding in (None, '', 'identity'):
            self.assertEqual(self.CONTENT, downloader.decode_response(encoding, self.CONTENT))

    def test_truncated_response(self):
        for encoding, response in self.responses():
            for length in (len(response) // 2, len(response) - 1):
                with self.assertRaises(DownloaderException):
                    DecodingDownloader().decode_response(encoding, response[:length])

    def test_empty_response(self):
        for encoding in ('gzip', 'deflate', None):
            self.assertEqual(b'', DecodingDownloader().decode_response(encoding, b''))

    def test_corrupt_response(self):
        for encoding in ('gzip', 'bzip2', 'deflate', 'zstd'):
            with self.assertRaises(DownloaderException):
                DecodingDownloader().decode_response(encoding, b'\xff' * 10)


class LimitingDownloaderTests(unittest.TestCase):
    def test_rate_limit(self):
        downloader = LimitingDownloader()
        downloader.handle_rate_limit({}, URL)
        downloader.handle_rate_limit({'x-ratelimit-remaining': '1', 'x-ratelimit-limit': '60'}, URL)
        for remaining in ('0', 0):
            with self.assertRaises(RateLimitException) as context:
                downloader.handle_rate_limit({'x-ratelimit-remaining': remaining, 'x-ratelimit-limit': '60'}, URL)
            self.assertEqual(('example.com', '60'), (context.exception.domain, context.exception.limit))


class BasicAuthDownloaderTests(unittest.TestCase):
    def header(self, url, credentials):
        downloader = BasicAuthDownloader()
        downloader.settings = {'http_basic_auth': credentials}
        return downloader.build_auth_header(url)

    def test_credentials_are_sent_to_configured_domain_only(self):
        credentials = {'example.com': ['user', 'password']}
        self.assertEqual({'Authorization': 'Basic dXNlcjpwYXNzd29yZA=='}, self.header(URL, credentials))
        for url in ('https://example.org', 'https://sub.example.com', 'https://example.com.evil.org'):
            self.assertEqual({}, self.header(url, credentials))

    def test_credentials_are_not_sent_unencrypted(self):
        url = 'http://example.com/channel.json'
        self.assertEqual({}, self.header(url, {'example.com': ['user', 'password']}))
        self.assertEqual(
            {'Authorization': 'Basic dXNlcjpwYXNzd29yZA=='},
            self.header(url, {'http://example.com': ['user', 'password']})
        )
        self.assertEqual({}, self.header(URL, {'http://example.com': ['user', 'password']}))

    def test_resolve_redirect(self):
        downloader = BasicAuthDownloader()
        self.assertEqual('https://example.com/b', downloader.resolve_redirect(URL, '/b', 1))
        for url, location, redirects in (
            (URL, 'http://example.com/channel.json', 1),
            (URL, 'file:///etc/passwd', 1),
            (URL, '/b', 0),
        ):
            with self.assertRaises(DownloaderException):
                downloader.resolve_redirect(url, location, redirects)

    def test_malformed_settings(self):
        for credentials in (None, 'user:password', {'example.com': 'user'}, {'example.com': ['user', '']}):
            self.assertEqual({}, self.header(URL, credentials))

import unittest

from .. import downloaders
from ..downloaders.binary_not_found_error import BinaryNotFoundError


class Executed(Exception):
    pass


class UrlArgumentTestsMixin:
    def test_url_is_not_treated_as_option(self):
        try:
            downloader = self.downloader_class({})
        except BinaryNotFoundError as e:
            self.skipTest(str(e))

        def execute(args, *extra, **kwargs):
            raise Executed(args)

        downloader.execute = execute
        with self.assertRaises(Executed) as context:
            downloader.download('--version', '', 5, 1)
        self.assertEqual(['--', '--version'], context.exception.args[0][-2:])


class CurlUrlArgumentTests(UrlArgumentTestsMixin, unittest.TestCase):
    downloader_class = downloaders.CurlDownloader


class WgetUrlArgumentTests(UrlArgumentTestsMixin, unittest.TestCase):
    downloader_class = downloaders.WgetDownloader

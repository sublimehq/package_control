import json
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

from ..clients import json_api_client
from ..clients.github_client import GitHubClient
from ..clients.gitlab_client import GitLabClient

DATE = '2020-01-01T00:00:00Z'


class PaginationTests(unittest.TestCase):

    """
    All pages of tags and releases are read
    """

    def setUp(self):
        self.items = []
        self.pages = []
        patcher = mock.patch.object(json_api_client, 'http_get', self.http_get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def http_get(self, url, settings, error_message=''):
        query = parse_qs(urlparse(url).query)
        if 'page' not in query:
            return json.dumps({'commit': {'committer': {'date': DATE}}}).encode('utf-8')

        page = int(query['page'][0])
        size = int(query['per_page'][0])
        self.pages.append(page)
        # both APIs count pages starting from 1
        start = (max(page, 1) - 1) * size
        return json.dumps(self.items[start:start + size]).encode('utf-8')

    def assert_versions(self, downloads):
        self.assertEqual(250, len(downloads))
        self.assertEqual({'1.0.{}'.format(i) for i in range(250)}, {d['version'] for d in downloads})
        self.assertEqual([1, 2, 3], self.pages)

    def test_github_tags(self):
        self.items = [
            {'name': '1.0.{}'.format(i), 'commit': {'url': 'https://api.github.com/commit'}}
            for i in range(250)
        ]
        self.assert_versions(
            GitHubClient({'min_api_calls': True}).download_info_from_tags('https://github.com/user/repo')
        )

    def test_gitlab_tags(self):
        self.items = [
            {'name': '1.0.{}'.format(i), 'commit': {'committed_date': DATE}}
            for i in range(250)
        ]
        self.assert_versions(GitLabClient({}).download_info_from_tags('https://gitlab.com/user/repo'))

    def test_github_releases(self):
        self.items = [
            {
                'draft': False,
                'tag_name': '1.0.{}'.format(i),
                'published_at': DATE,
                'assets': [{'state': 'uploaded', 'label': 'a.zip', 'browser_download_url': 'https://a.zip'}],
            }
            for i in range(250)
        ]
        self.assert_versions(
            GitHubClient({}).download_info_from_releases('https://github.com/user/repo', [('a.zip', {})])
        )

    def test_gitlab_releases(self):
        self.items = [
            {
                'tag_name': '1.0.{}'.format(i),
                'released_at': DATE,
                'assets': {'links': [{'name': 'a.zip', 'direct_asset_url': 'https://a.zip'}]},
            }
            for i in range(250)
        ]
        self.assert_versions(
            GitLabClient({}).download_info_from_releases('https://gitlab.com/user/repo', [('a.zip', {})])
        )

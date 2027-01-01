import os
import tempfile
import unittest
from unittest import mock

from ..cmd import Cli
from ..upgraders.git_upgrader import GitUpgrader


class FindBinaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.git = self.executable(tmp.name, 'settings', 'git-wrapper')
        self.plink = self.executable(tmp.name, 'path', 'TortoisePlink.exe')

        # `mock.patch.dict()` would re-set all variables, which breaks ST's ssl module
        original = os.environ['PATH']
        self.addCleanup(os.environ.__setitem__, 'PATH', original)
        os.environ['PATH'] = os.path.dirname(self.plink) + os.pathsep + original

        patcher = mock.patch.dict(Cli.binary_paths, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def executable(self, *parts):
        path = os.path.join(*parts)
        os.makedirs(os.path.dirname(path))
        with open(path, 'w'):
            pass
        os.chmod(path, 0o755)
        return path

    def test_helpers_are_not_confused_with_the_vcs_binary(self):
        upgrader = GitUpgrader(self.git, [], os.path.dirname(self.git), 0, False)
        for _ in range(2):
            self.assertEqual(self.git, upgrader.find_binary('git'))
            self.assertEqual(self.plink, upgrader.find_binary('TortoisePlink.exe'))

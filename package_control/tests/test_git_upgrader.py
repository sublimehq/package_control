import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from .. import cmd
from ..clear_directory import delete_directory
from ..upgraders import git_upgrader
from ..upgraders.git_upgrader import GitUpgrader


@unittest.skipUnless(shutil.which("git"), "Requires git")
class GitUpgraderIncomingTests(unittest.TestCase):
    """
    Uses real repositories to verify arguments are interpreted by git as expected
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(delete_directory, self.dir)
        self.upstream = os.path.join(self.dir, "upstream")
        self.clone = os.path.join(self.dir, "clone")

        self.git(self.dir, "init", self.upstream)
        self.commit(self.upstream)
        self.git(self.upstream, "checkout", "-b", "feature")
        self.git(self.dir, "clone", self.upstream, self.clone)
        self.upgrader = GitUpgrader(None, ["pull", "--ff-only", "--quiet"], self.clone, 0, False)

    def git(self, cwd, *args):
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        subprocess.check_output(["git"] + list(args), cwd=cwd, stderr=subprocess.STDOUT, startupinfo=startupinfo)

    def commit(self, cwd):
        self.git(
            cwd, "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
            # Commits of same content, parent and time are identical, unless their message differs.
            "commit", "--allow-empty", "-m", "commit to " + cwd
        )

    def test_up_to_date(self):
        self.assertIs(False, self.upgrader.incoming())

    def test_new_upstream_commits(self):
        self.commit(self.upstream)
        self.assertIs(True, self.upgrader.incoming())
        self.upgrader.run()
        self.assertIs(False, self.upgrader.incoming())

    def test_local_commits_are_not_incoming(self):
        self.commit(self.clone)
        self.assertIs(False, self.upgrader.incoming())

    def test_diverged_branches(self):
        self.commit(self.clone)
        self.commit(self.upstream)
        self.assertIs(True, self.upgrader.incoming())

    def test_remote_is_not_treated_as_option(self):
        self.commit(self.upstream)
        marker = os.path.join(self.dir, "executed")
        option = "--upload-pack=touch '{}';".format(marker.replace(os.sep, "/"))
        for key, value in (("remote", option), ("merge", "refs/heads/" + option)):
            self.git(self.clone, "config", "branch.feature." + key, value)
            # the remaining argument is taken as the name of the remote
            for function in (self.upgrader.incoming, self.upgrader.run):
                with mock.patch.object(git_upgrader, "console_write", create=True):
                    self.assertIs(False, function())
                self.assertFalse(os.path.exists(marker), key)
            self.git(self.clone, "config", "branch.feature.remote", "origin")

    def test_deleted_upstream_branch_is_no_error(self):
        self.git(self.upstream, "checkout", "--detach")
        self.git(self.upstream, "branch", "-D", "feature")
        self.git(self.clone, "remote", "prune", "origin")
        with mock.patch.object(cmd, "console_write") as console_write:
            self.assertIs(False, self.upgrader.incoming())
        self.assertEqual([], console_write.call_args_list)

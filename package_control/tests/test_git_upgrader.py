import asyncio
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import unittesting

from .. import cmd
from ..clear_directory import delete_directory
from ..upgraders.git_upgrader import GitUpgrader


@unittest.skipUnless(shutil.which("git"), "Requires git")
class GitUpgraderIncomingTests(unittesting.AsyncTestCase):
    """
    Uses real repositories to verify arguments are interpreted by git as expected
    """

    # Starting many git processes may exceed the default of 4s on slow machines.
    timeout_ms = 30000

    async def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(delete_directory, self.dir)
        self.upstream = os.path.join(self.dir, "upstream")
        self.clone = os.path.join(self.dir, "clone")

        await self.git(self.dir, "init", self.upstream)
        await self.commit(self.upstream)
        await self.git(self.upstream, "checkout", "-b", "feature")
        await self.git(self.dir, "clone", self.upstream, self.clone)
        self.upgrader = GitUpgrader(None, ["pull", "--ff-only", "--quiet"], self.clone, 0, False)

    async def git(self, cwd, *args):
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            startupinfo=startupinfo,
            cwd=cwd
        )
        output, _ = await proc.communicate()
        self.assertEqual(0, proc.returncode, output.decode(errors="replace"))

    async def commit(self, cwd):
        await self.git(
            cwd, "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
            # Commits of same content, parent and time are identical, unless their message differs.
            "commit", "--allow-empty", "-m", "commit to " + cwd
        )

    async def test_up_to_date(self):
        self.assertIs(False, await self.upgrader.incoming())

    async def test_new_upstream_commits(self):
        await self.commit(self.upstream)
        self.assertIs(True, await self.upgrader.incoming())
        await self.upgrader.run()
        self.assertIs(False, await self.upgrader.incoming())

    async def test_local_commits_are_not_incoming(self):
        await self.commit(self.clone)
        self.assertIs(False, await self.upgrader.incoming())

    async def test_diverged_branches(self):
        await self.commit(self.clone)
        await self.commit(self.upstream)
        self.assertIs(True, await self.upgrader.incoming())

    async def test_deleted_upstream_branch_is_no_error(self):
        await self.git(self.upstream, "checkout", "--detach")
        await self.git(self.upstream, "branch", "-D", "feature")
        await self.git(self.clone, "remote", "prune", "origin")
        with mock.patch.object(cmd, "console_write") as console_write:
            self.assertIs(False, await self.upgrader.incoming())
        self.assertEqual([], console_write.call_args_list)

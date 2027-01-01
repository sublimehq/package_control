import os

from ..cache import get_cache, set_cache
from ..console_write import console_write
from ..processes import list_process_names
from ..show_error import show_error
from .vcs_upgrader import VcsUpgrader


class GitUpgrader(VcsUpgrader):

    """
    Allows upgrading a local git-repository-based package
    """

    cli_name = 'git'

    def retrieve_binary(self):
        """
        Returns the path to the git executable

        :return: The string path to the executable or False on error
        """

        name = 'git'
        if os.name == 'nt':
            name += '.exe'
        binary = self.find_binary(name)

        if not binary:
            show_error(
                '''
                Unable to find %s.

                Please set the "git_binary" setting by accessing the
                Preferences > Package Settings > Package Control > Settings
                \u2013 User menu entry.

                The Settings \u2013 Default entry can be used for reference,
                but changes to that will be overwritten upon next upgrade.
                ''',
                name
            )
            return False

        if os.name == 'nt' and 'GIT_SSH' not in os.environ:
            tortoise_plink = self.find_binary('TortoisePlink.exe')
            if tortoise_plink and 'pageant.exe' in list_process_names():
                os.environ.setdefault('GIT_SSH', tortoise_plink)

        return binary

    def get_working_copy_info(self):
        binary = self.retrieve_binary()
        if not binary:
            return False

        # Get the current branch name
        # In detached head state `symbolic-ref -q` exits with 1 without any output.
        res = self.execute([binary, 'symbolic-ref', '-q', 'HEAD'], self.working_copy, ignore_errors='^$')
        # Handle the detached head state
        if not res:
            return False
        branch = res.replace('refs/heads/', '')

        # Figure out the remote and the branch name on the remote
        remote = self.execute(
            [binary, 'config', '--get', 'branch.{}.remote'.format(branch)],
            self.working_copy,
            ignore_errors='.*'
        )
        if not remote:
            return False

        res = self.execute(
            [binary, 'config', '--get', 'branch.{}.merge'.format(branch)],
            self.working_copy,
            ignore_errors='.*'
        )
        if not res:
            return False

        remote_branch = res.replace('refs/heads/', '')

        # git would treat them as options, `git pull` even if passed after `--`
        if remote.startswith('-') or remote_branch.startswith('-'):
            console_write(
                '''
                Not updating "%s", as the name of its remote "%s" or branch "%s" is invalid.
                ''',
                (self.working_copy, remote, remote_branch)
            )
            return False

        return {
            'branch': branch,
            'remote': remote,
            'remote_branch': remote_branch
        }

    def run(self):
        """
        Updates the repository with remote changes

        :return: False on error, or True on success
        """

        binary = self.retrieve_binary()
        if not binary:
            return False

        info = self.get_working_copy_info()
        if info is False:
            return False

        args = [binary]
        args.extend(self.update_command)
        args.extend([info['remote'], info['remote_branch']])
        result = self.execute(args, self.working_copy, meaningful_output=True)
        if result is False:
            return False

        cache_key = self.working_copy + '.incoming'
        set_cache(cache_key, None, 0)
        return True

    def incoming(self):
        """:return: bool if remote revisions are available"""

        cache_key = self.working_copy + '.incoming'
        incoming = get_cache(cache_key)
        if incoming is not None:
            return incoming

        binary = self.retrieve_binary()
        if not binary:
            return False

        info = self.get_working_copy_info()
        if info is False:
            return False

        res = self.execute([binary, 'fetch', info['remote']], self.working_copy)
        if res is False:
            return False

        # `git log` fails, if the remote branch no longer exists.
        # In this case `rev-parse -q` exits with 1 without any output.
        remote_ref = 'refs/remotes/{}/{}'.format(info['remote'], info['remote_branch'])
        args = [binary, 'rev-parse', '-q', '--verify', remote_ref]
        output = self.execute(args, self.working_copy, ignore_errors='^$')
        if output:
            # Note: Revisions must precede `--` as everything after it is interpreted as path.
            args = [binary, 'log', '..' + remote_ref, '--']
            output = self.execute(args, self.working_copy, meaningful_output=True)
        if output is False:
            return False

        incoming = len(output) > 0

        set_cache(cache_key, incoming, self.cache_length)
        return incoming

    def latest_commit(self):
        """
        :return:
            The latest commit hash
        """

        binary = self.retrieve_binary()
        if not binary:
            return False

        args = [binary, 'rev-parse', '--short', 'HEAD']
        output = self.execute(args, self.working_copy)
        if output is False:
            return False

        return output.strip()

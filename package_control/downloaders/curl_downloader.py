import os
import re
import shutil
import tempfile

from ..ca_certs import get_ca_bundle_path
from ..console_write import console_write
from ..sys_path import shortpath
from ..text import REDACTED, redact
from .basic_auth_downloader import BasicAuthDownloader, strip_credentials
from .caching_downloader import CachingDownloader
from .cli_downloader import CliDownloader
from .decoding_downloader import DecodingDownloader
from .downloader_exception import DownloaderException, NetworkException
from .limiting_downloader import LimitingDownloader
from .non_clean_exit_error import NonCleanExitError

# exit codes, which are not caused by the network or the server:
# unsupported protocol, failed initialization, malformed URL, write error,
# read error, out of memory, bad argument and unreadable CA certificates
LOCAL_ERRORS = {1, 2, 3, 23, 26, 27, 43, 77}


class CurlDownloader(CliDownloader, DecodingDownloader, LimitingDownloader, CachingDownloader, BasicAuthDownloader):

    """
    A downloader that uses the command line program curl

    :param settings:
        A dict of the various Package Control settings. The Sublime Text
        Settings API is not used because this code is run in a thread.

    :raises:
        BinaryNotFoundError: when curl can not be found
    """

    def __init__(self, settings):
        self.settings = settings
        self.curl = self.find_binary('curl')

    def close(self):
        """
        No-op for compatibility with UrllibDownloader and WinINetDownloader
        """

        pass

    def download(self, url, error_message, timeout, tries):
        """
        Downloads a URL and returns the contents

        :param url:
            The URL to download

        :param error_message:
            A string to include in the console error that is printed
            when an error occurs

        :param timeout:
            The int number of seconds to set the timeout to

        :param tries:
            The int number of times to try and download the URL in the case of
            a timeout or HTTP 503 error

        :raises:
            RateLimitException: when a rate limit is hit
            DownloaderException: when any other download error occurs

        :return:
            The string contents of the URL
        """

        if self.is_cache_fresh(url):
            cached = self.retrieve_cached(url)
            if cached:
                return cached

        # a private directory keeps other users from reading or replacing files
        tmp_dir = tempfile.mkdtemp()
        try:
            self.tmp_file = os.path.join(tmp_dir, 'headers')
            return self._download(url, error_message, timeout, tries)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _download(self, url, error_message, timeout, tries):
        """
        Downloads a URL using ``self.tmp_file`` to receive the response headers
        """

        command = [
            self.curl,
            '--connect-timeout',
            str(int(timeout)),
            # Abort stalled transfers, but don't limit the duration of the whole
            # download, as large packages may take a while on slow connections.
            '--speed-limit',
            '1',
            '--speed-time',
            # curl measures the speed once a second only, so it may abort healthy
            # transfers, if less than 2 seconds are allowed.
            str(max(2, int(timeout))),
            '-sSL',
            '--tlsv1.2',
            # We have to capture the headers to check for rate limit info
            '--dump-header',
            self.tmp_file
        ]

        user_agent = self.settings.get('user_agent')
        if user_agent:
            command.extend(['--user-agent', user_agent])

        request_headers = self.add_conditional_headers(url, {})
        # Don't be alarmed if the response from the server does not select
        # one of these since the server runs a relatively new version of
        # OpenSSL which supports compression on the SSL layer, and Apache
        # will use that instead of HTTP-level encoding.
        request_headers['Accept-Encoding'] = self.supported_encodings()

        # credentials are passed via stdin, as other users can see the arguments
        secrets = []

        auth_string = self.get_auth_string(url)
        if auth_string:
            secrets.append(('user', auth_string))

        for name, value in request_headers.items():
            command.extend(['--header', "%s: %s" % (name, value)])

        if url[:8].lower() == 'https://':
            bundle_path = shortpath(get_ca_bundle_path(self.settings))
            command.extend(['--cacert', bundle_path])
            # don't follow redirects to unencrypted connections
            command.extend(['--proto-redir', '=https'])

        debug = self.settings.get('debug')
        # We always trigger debug output so that we can detect certain errors
        command.append('-v')

        http_proxy = self.settings.get('http_proxy')
        https_proxy = self.settings.get('https_proxy')
        proxy_username = self.settings.get('proxy_username')
        proxy_password = self.settings.get('proxy_password')

        if debug:
            console_write(
                '''
                Curl Debug Proxy
                  http_proxy: %s
                  https_proxy: %s
                  proxy_username: %s
                  proxy_password: %s
                ''',
                (
                    redact(http_proxy, self.settings), redact(https_proxy, self.settings),
                    proxy_username, proxy_password and REDACTED
                )
            )

        if http_proxy or https_proxy:
            command.append('--proxy-anyauth')

        if proxy_username or proxy_password:
            secrets.append(('proxy-user', "%s:%s" % (proxy_username, proxy_password)))

        config = None
        if secrets:
            command.extend(['--config', '-'])
            config = self.encode_config(''.join(
                '%s = "%s"\n' % (
                    name,
                    value.replace('\\', '\\\\').replace('"', '\\"').replace('\r', '\\r').replace('\n', '\\n')
                )
                for name, value in secrets
            ))

        if http_proxy:
            os.putenv('http_proxy', http_proxy)
        if https_proxy:
            os.putenv('HTTPS_PROXY', https_proxy)

        # the URL must never be treated as an option
        command.extend(['--', strip_credentials(url)])

        error_string = None
        error_class = NetworkException
        attempts = tries
        while tries > 0:
            tries -= 1
            try:
                output = self.execute(command, input=config)

                with open(self.tmp_file, 'r') as fobj:
                    headers_str = fobj.read()
                self.clean_tmp_file()

                message = 'OK'
                status = 200
                headers = {}
                for header in headers_str.splitlines():
                    if header[0:5] == 'HTTP/':
                        message = re.sub(r'^HTTP/\d(?:\.\d)?\s+\d+\s*', '', header)
                        status = int(re.sub(r'^HTTP/\d(?:\.\d)?\s+(\d+)(\s+.*)?$', '\\1', header))
                        continue
                    if header.strip() == '':
                        continue
                    name, value = header.split(':', 1)
                    name = name.lower()
                    if name in headers:
                        headers[name] += ', %s' % value.strip()
                    else:
                        headers[name] = value.strip()

                error, debug_sections = self.split_debug(self.stderr.decode('utf-8'))
                if debug:
                    self.print_debug(debug_sections)

                self.handle_rate_limit(headers, url)

                if status not in [200, 304]:
                    e = NonCleanExitError(22)
                    e.stderr = "%s %s" % (status, message)
                    raise e

                encoding = headers.get('content-encoding')
                output = self.decode_response(encoding, output)

                output = self.cache_result('get', url, status, headers, output)

                return output

            except (NonCleanExitError) as e:
                if hasattr(e.stderr, 'decode'):
                    e.stderr = e.stderr.decode('utf-8', 'replace')

                # Stderr is used for both the error message and the debug info
                # so we need to process it to extract the debug info
                e.stderr, debug_sections = self.split_debug(e.stderr)

                if debug:
                    self.print_debug(debug_sections)

                self.clean_tmp_file()

                download_error = e.stderr.rstrip()

                if e.returncode == 22:
                    code = re.sub(r'^.*?(\d+)([\w\s]+)?$', '\\1', e.stderr)
                    if code == '503' and tries != 0:
                        # GitHub and BitBucket seem to rate limit via 503
                        if tries and debug:
                            console_write(
                                '''
                                Downloading %s was rate limited, trying again
                                ''',
                                url
                            )
                        continue

                    download_error = 'HTTP error ' + code
                    # a proxy, which requires authentication, prevents any connection
                    if code != '407':
                        error_class = DownloaderException

                elif e.returncode == 7:
                    # If the user could not connect, check for ipv6 errors and
                    # if so, force curl to use ipv4. Apparently some users have
                    # network configuration where curl will try ipv6 and resolve
                    # it, but their ISP won't actually route it.
                    full_debug = "\n".join([section['contents'] for section in debug_sections])
                    ipv6_error = re.search(
                        r'^\s*connect to ([0-9a-f]+(:+[0-9a-f]+)+) port \d+ failed: Network is unreachable',
                        full_debug,
                        re.I | re.M
                    )
                    if ipv6_error and tries != 0:
                        if debug:
                            console_write(
                                '''
                                Downloading %s failed because the ipv6 address
                                %s was not reachable, retrying using ipv4
                                ''',
                                (url, ipv6_error.group(1))
                            )
                        command.insert(1, '-4')
                        continue

                elif e.returncode == 2 and '--tlsv1.2' in command:
                    # curl older than 7.34 doesn't know the option
                    command[command.index('--tlsv1.2')] = '--tlsv1'
                    tries += 1
                    continue

                elif e.returncode == 6:
                    download_error = 'URL error host not found'

                elif e.returncode == 28:
                    # GitHub and BitBucket seem to time out a lot
                    if tries and debug:
                        console_write(
                            '''
                            Downloading %s timed out, trying again
                            ''',
                            url
                        )
                    continue

                if e.returncode in LOCAL_ERRORS:
                    error_class = DownloaderException

                error_string = '%s %s downloading %s.' % (error_message, download_error, url)

            break

        if error_string is None:
            plural = 's' if attempts > 1 else ''
            error_string = '%s Timed out downloading %s after %d attempt%s.' % (error_message, url, attempts, plural)

        raise error_class(error_string)

    def print_debug(self, sections):
        """
        Prints out the debug output from split_debug()

        :param sections:
            The second element in the tuple that is returned from split_debug()
        """

        for section in sections:
            type = section['type']
            indented_contents = redact(section['contents'], self.settings).replace("\n", "\n  ")
            console_write(
                '''
                Curl HTTP Debug %s
                  %s
                ''',
                (type, indented_contents)
            )

    def supports_ssl(self):
        """
        Indicates if the object can handle HTTPS requests

        :return:
            If the object supports HTTPS requests
        """

        return True

    def supports_plaintext(self):
        """
        Indicates if the object can handle non-secure HTTP requests

        :return:
            If the object supports non-secure HTTP requests
        """

        return True

    def split_debug(self, string):
        """
        Takes debug output from curl and splits it into stderr and
        structured debug info

        :param string:
            The complete debug output from curl

        :return:
            A tuple with [0] stderr output and [1] a list of dict
            objects containing the keys "type" and "contents"
        """

        section = 'General'
        last_section = None

        stderr = ''
        debug_sections = []
        debug_section = ''

        for line in string.splitlines():
            # Placeholder for body of request
            if line and line[0:2] == '{ ':
                continue
            if line and line[0:18] == '} [data not shown]':
                continue

            if len(line) > 1:
                subtract = 0
                if line[0:2] == '* ':
                    section = 'General'
                    subtract = 2
                elif line[0:2] == '> ':
                    section = 'Write'
                    subtract = 2
                elif line[0:2] == '< ':
                    section = 'Read'
                    subtract = 2
                line = line[subtract:]

                # If the line does not start with "* ", "< ", "> " or "  "
                # then it is a real stderr message
                if subtract == 0 and line[0:2] != '  ':
                    stderr += line.rstrip() + ' '
                    continue

            if line.strip() == '':
                continue

            if section != last_section and len(debug_section.rstrip()) > 0:
                debug_sections.append({
                    'type': section,
                    'contents': debug_section.rstrip()
                })
                debug_section = ''

            debug_section += "%s\n" % line
            last_section = section

        if len(debug_section.rstrip()) > 0:
            debug_sections.append({
                'type': section,
                'contents': debug_section.rstrip()
            })

        return (stderr.rstrip(), debug_sections)

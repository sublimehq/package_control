import os
import re
import shutil
import sys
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
from .non_http_error import NonHttpError


class WgetDownloader(CliDownloader, DecodingDownloader, LimitingDownloader, CachingDownloader, BasicAuthDownloader):

    """
    A downloader that uses the command line program wget

    :param settings:
        A dict of the various Package Control settings. The Sublime Text
        Settings API is not used because this code is run in a thread.

    :raises:
        BinaryNotFoundError: when wget can not be found
    """

    def __init__(self, settings):
        self.settings = settings
        self.debug = settings.get('debug')
        self.wget = self.find_binary('wget')

    def close(self):
        """
        No-op for compatibility with UrllibDownloader and WinINetDownloader
        """

        pass

    def download(self, url, error_message, timeout, tries, redirects=10):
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

        :param redirects:
            The number of redirects to follow, if credentials are sent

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
            self.tmp_file = os.path.join(tmp_dir, 'wget.log')
            return self._download(tmp_dir, url, error_message, timeout, tries, redirects)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _download(self, tmp_dir, url, error_message, timeout, tries, redirects):
        """
        Downloads a URL using ``self.tmp_file`` to receive wget's log
        """

        command = [
            self.wget,
            # applies to resolving, connecting and each read
            '--timeout=' + str(int(timeout)),
            # Wget tries 20 times by default, which takes far longer than the
            # timeout. One retry is needed, as wget also re-uses connections,
            # which the server has closed.
            '--tries=2',
            '-o',
            self.tmp_file,
            '-O',
            '-',
            '--secure-protocol=TLSv1_2'
        ]

        user_agent = self.settings.get('user_agent')
        if user_agent:
            command.extend(['-U', user_agent])

        request_headers = {
            # Don't be alarmed if the response from the server does not select
            # one of these since the server runs a relatively new version of
            # OpenSSL which supports compression on the SSL layer, and Apache
            # will use that instead of HTTP-level encoding.
            'Accept-Encoding': self.supported_encodings()
        }
        request_headers = self.add_conditional_headers(url, request_headers)

        # credentials are passed via wgetrc, as other users can see the arguments
        secrets = []

        username, password = self.get_username_password(url)
        if username and password is not None:
            if username == username.strip() and password == password.strip():
                secrets.extend([('user', username), ('password', password)])
            else:
                # wgetrc can't express leading or trailing spaces, but base64 can
                header = self.build_auth_header(url)['Authorization']
                secrets.append(('header', 'Authorization: ' + header))
            # wget would send the credentials to any redirect target asking for them
            command.append('--max-redirect=0')

        for name, value in request_headers.items():
            command.extend(['--header', "%s: %s" % (name, value)])

        secure_url = url[:8].lower() == 'https://'
        if secure_url:
            bundle_path = shortpath(get_ca_bundle_path(self.settings))
            command.append('--ca-certificate=' + bundle_path)

        command.append('-S')
        if self.debug:
            command.append('-d')
        else:
            command.append('-q')

        http_proxy = self.settings.get('http_proxy')
        https_proxy = self.settings.get('https_proxy')
        proxy_username = self.settings.get('proxy_username')
        proxy_password = self.settings.get('proxy_password')

        if proxy_username:
            secrets.append(('proxy_user', proxy_username))
        if proxy_password:
            secrets.append(('proxy_password', proxy_password))

        if self.debug:
            console_write(
                '''
                Wget Debug Proxy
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

        # the URL must never be treated as an option
        command.extend(['--', strip_credentials(url)])

        if http_proxy:
            os.putenv('http_proxy', http_proxy)
        if https_proxy:
            os.putenv('https_proxy', https_proxy)

        env = None
        if secrets:
            env = os.environ.copy()
            env['WGETRC'] = os.path.join(tmp_dir, 'wgetrc')
            self.write_wgetrc(env['WGETRC'], secrets)
            # values set via `os.putenv()` are not part of `os.environ`
            if http_proxy:
                env['http_proxy'] = http_proxy
            if https_proxy:
                env['https_proxy'] = https_proxy

        error_string = None
        error_class = NetworkException
        attempts = tries
        while tries > 0:
            tries -= 1
            try:
                result = self.execute(command, env=env)

                general, headers = self.parse_output(True)
                # wget can't be told not to follow such redirects, so discard the result
                if secure_url and re.search(r'(?:^|, )(?:http|ftp):', headers.get('location', ''), re.I):
                    raise DownloaderException(
                        '%s Refusing redirect to unencrypted connection downloading %s.' % (error_message, url)
                    )
                encoding = headers.get('content-encoding')
                result = self.decode_response(encoding, result)

                result = self.cache_result('get', url, general['status'], headers, result)

                return result

            except (NonCleanExitError) as e:
                e_returncode = e.returncode

                secure_option = '--secure-protocol=TLSv1_2'
                if e.returncode == 2 and secure_option in command:
                    # wget older than 1.16.1 doesn't know the value
                    command[command.index(secure_option)] = '--secure-protocol=TLSv1'
                    tries += 1
                    continue

                try:
                    general, headers = self.parse_output(False)
                    # wget doesn't report e.g. read timeouts, if it is quiet
                    if e.returncode == 4 and general['status'] == 200:
                        raise NonHttpError('Connection failed or timed out')
                    self.handle_rate_limit(headers, url)

                    if general['status'] == 304:
                        return self.cache_result('get', url, general['status'], headers, None)

                    location = headers.get('location')
                    if username and password and location and general['status'] in (301, 302, 303, 307, 308):
                        location = self.resolve_redirect(url, location, redirects)
                        return self.download(location, error_message, timeout, tries + 1, redirects - 1)

                    if general['status'] == 503 and tries != 0:
                        # GitHub and BitBucket seem to rate limit via 503
                        if tries and self.debug:
                            console_write(
                                '''
                                Downloading %s was rate limited, trying again
                                ''',
                                url
                            )
                        continue

                    download_error = 'HTTP error %s' % general['status']
                    # a proxy, which requires authentication, prevents any connection
                    if general['status'] != 407:
                        error_class = DownloaderException

                except (NonHttpError) as e:

                    download_error = str(e)

                    # GitHub and BitBucket seem to time out a lot
                    if download_error.find('timed out') != -1:
                        if tries and self.debug:
                            console_write(
                                '''
                                Downloading %s timed out, trying again
                                ''',
                                url
                            )
                        continue

                    # parse errors and file I/O errors
                    if e_returncode in (2, 3):
                        error_class = DownloaderException

                error_string = '%s %s downloading %s.' % (error_message, download_error, url)

            break

        if error_string is None:
            plural = 's' if attempts > 1 else ''
            error_string = '%s Timed out downloading %s after %d attempt%s.' % (error_message, url, attempts, plural)

        raise error_class(error_string)

    def write_wgetrc(self, path, options):
        """
        Writes a startup file, which extends the user's one

        :param path:
            The filesystem path of the file to create

        :param options:
            A list of ``(command, value)`` tuples
        """

        user_wgetrc = os.environ.get('WGETRC') or os.path.join(os.path.expanduser('~'), '.wgetrc')
        try:
            with open(user_wgetrc, 'rb') as fobj:
                content = fobj.read()
        except OSError:
            content = b''

        lines = ''.join(
            '%s = %s\n' % (name, value.replace('\r', '').replace('\n', ''))
            for name, value in options
        )
        with open(path, 'wb') as fobj:
            fobj.write(content + b'\n' + self.encode_config(lines))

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

    def parse_output(self, clean_run):
        """
        Parses the wget output file, prints debug information and returns headers

        :param clean_run:
            If wget executed with a successful exit code

        :raises:
            NonHttpError - when clean_run is false and an error is detected

        :return:
            A tuple of (general, headers) where general is a dict with the keys:
              `version` - HTTP version number (string)
              `status` - HTTP status code (integer)
              `message` - HTTP status message (string)
            And headers is a dict with the keys being lower-case version of the
            HTTP header names.
        """

        with open(self.tmp_file, 'r', encoding=sys.getdefaultencoding()) as fobj:
            output = fobj.read().splitlines()
        self.clean_tmp_file()

        debug_missing = False
        error = None
        header_lines = []
        if self.debug:
            section = 'General'
            last_section = None
            for line in output:
                if section == 'General':
                    if self.skippable_line(line):
                        continue

                    # This handles situations where debug is not compiled in
                    if line.startswith('HTTP request sent, awaiting response'):
                        last_section = 'General'
                        section = 'Read'
                        debug_missing = True
                        continue

                # Skip blank lines
                if line.strip() == '':
                    continue

                # Error lines
                if line[0:5] == 'wget:':
                    error = line[5:].strip()
                if line[0:7] == 'failed:':
                    error = line[7:].strip()

                if line == '---request begin---':
                    section = 'Write'
                    continue
                elif line == '---request end---':
                    section = 'General'
                    continue
                elif line == '---response begin---':
                    section = 'Read'
                    continue
                elif line == '---response end---':
                    section = 'General'
                    continue

                if section != last_section:
                    console_write('Wget HTTP Debug %s', section)

                if section == 'Read':
                    if debug_missing:
                        if ':' in line:
                            header_lines.append(line.lstrip())
                    else:
                        header_lines.append(line)

                console_write('  %s', redact(line, self.settings), prefix=False)
                last_section = section

        else:
            for line in output:
                if self.skippable_line(line):
                    continue

                # Check the resolving and connecting to lines for errors
                if re.match('(Resolving |Connecting to )', line):
                    failed_match = re.search(' failed: (.*)$', line)
                    if failed_match:
                        error = failed_match.group(1).strip()

                # Error lines
                if line[0:5] == 'wget:':
                    error = line[5:].strip()
                if line[0:7] == 'failed:':
                    error = line[7:].strip()

                if line[0:2] == '  ':
                    header_lines.append(line.lstrip())

        if not clean_run and error:
            raise NonHttpError(error)

        return self.parse_headers(header_lines)

    def skippable_line(self, line):
        """
        Determines if a debug line is skippable - usually because of extraneous
        or duplicate information.

        :param line:
            The debug line to check

        :return:
            True if the line is skippable, otherwise None
        """

        # Skip date lines
        if re.match(r'--\d{4}-\d{2}-\d{2}', line):
            return True
        if re.match(r'\d{4}-\d{2}-\d{2}', line):
            return True
        # Skip HTTP status code lines since we already have that info
        if re.match(r'\d{3} ', line):
            return True
        # Skip Saving to and progress lines
        if re.match(r'(Saving to:|\s*\d+K)', line):
            return True
        # Skip notice about ignoring body on HTTP error
        if re.match(r'Skipping \d+ byte', line):
            return True

    def parse_headers(self, output):
        """
        Parses HTTP headers into two dict objects

        :param output:
            An array of header lines

        :return:
            A tuple of (general, headers) where general is a dict with the keys:
              `version` - HTTP version number (string)
              `status` - HTTP status code (integer)
              `message` - HTTP status message (string)
            And headers is a dict with the keys being lower-case version of the
            HTTP header names.
        """

        general = {
            'version': '0.9',
            'status':  200,
            'message': 'OK'
        }
        headers = {}
        for line in output:
            # When using the -S option, headers have two spaces before them,
            # additionally, valid headers won't have spaces, so this is always
            # a safe operation to perform
            line = line.lstrip()
            if line.find('HTTP/') == 0:
                match = re.match(r'HTTP/(\d\.\d)\s+(\d+)(?:\s+(.*))?$', line)
                general['version'] = match.group(1)
                general['status'] = int(match.group(2))
                general['message'] = match.group(3) or ''
            else:
                name, value = line.split(':', 1)
                name = name.lower()
                if name in headers:
                    headers[name] += ', %s' % value.strip()
                else:
                    headers[name] = value.strip()

        return (general, headers)

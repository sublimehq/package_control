import ctypes
import datetime

# To prevent import errors in thread with datetime
import locale  # noqa
import re
import struct
from ctypes import windll, wintypes
from urllib.parse import urlparse

from .. import text
from ..console_write import console_write
from ..text import REDACTED, redact
from .basic_auth_downloader import BasicAuthDownloader
from .caching_downloader import CachingDownloader
from .decoding_downloader import DecodingDownloader
from .download_size_limit import check_size
from .downloader_exception import DownloaderException, NetworkException
from .http_error import HttpError
from .limiting_downloader import LimitingDownloader
from .non_http_error import NonHttpError
from .rate_limit_exception import RateLimitException
from .win_downloader_exception import WinDownloaderException

wininet = windll.wininet


class WinINetDownloader(DecodingDownloader, LimitingDownloader, CachingDownloader, BasicAuthDownloader):

    """
    A downloader that uses the Windows WinINet DLL to perform downloads. This
    has the benefit of utilizing system-level proxy configuration and CA certs.

    :param settings:
        A dict of the various Package Control settings. The Sublime Text
        Settings API is not used because this code is run in a thread.
    """

    # General constants
    ERROR_INSUFFICIENT_BUFFER = 122

    # InternetOpen constants
    INTERNET_OPEN_TYPE_PRECONFIG = 0

    # InternetConnect constants
    INTERNET_SERVICE_HTTP = 3
    INTERNET_FLAG_EXISTING_CONNECT = 0x20000000
    INTERNET_FLAG_IGNORE_REDIRECT_TO_HTTPS = 0x00004000

    # InternetSetOption constants
    INTERNET_OPTION_CONNECT_TIMEOUT = 2
    INTERNET_OPTION_SEND_TIMEOUT = 5
    INTERNET_OPTION_RECEIVE_TIMEOUT = 6

    # InternetQueryOption constants
    INTERNET_OPTION_SECURITY_CERTIFICATE_STRUCT = 32
    INTERNET_OPTION_PROXY = 38
    INTERNET_OPTION_PROXY_USERNAME = 43
    INTERNET_OPTION_PROXY_PASSWORD = 44
    INTERNET_OPTION_CONNECTED_STATE = 50

    # HttpOpenRequest constants
    INTERNET_FLAG_KEEP_CONNECTION = 0x00400000
    INTERNET_FLAG_NO_AUTO_REDIRECT = 0x00200000
    INTERNET_FLAG_RELOAD = 0x80000000
    INTERNET_FLAG_NO_CACHE_WRITE = 0x04000000
    INTERNET_FLAG_PRAGMA_NOCACHE = 0x00000100
    INTERNET_FLAG_SECURE = 0x00800000

    # HttpQueryInfo constants
    HTTP_QUERY_RAW_HEADERS_CRLF = 22

    # InternetConnectedState constants
    INTERNET_STATE_CONNECTED = 1
    INTERNET_STATE_DISCONNECTED = 2
    INTERNET_STATE_DISCONNECTED_BY_USER = 0x10
    INTERNET_STATE_IDLE = 0x100
    INTERNET_STATE_BUSY = 0x200

    HTTP_STATUS_MESSAGES = {
        100: "Continue",
        101: "Switching Protocols",
        102: "Processing",
        200: "OK",
        201: "Created",
        202: "Accepted",
        203: "Non-Authoritative Information",
        204: "No Content",
        205: "Reset Content",
        206: "Partial Content",
        207: "Multi-Status",
        208: "Already Reported",
        226: "IM Used",
        300: "Multiple Choices",
        301: "Moved Permanently",
        302: "Found",
        303: "See Other",
        304: "Not Modified",
        305: "Use Proxy",
        306: "Switch Proxy",
        307: "Temporary Redirect",
        308: "Permanent Redirect",
        400: "Bad Request",
        401: "Unauthorized",
        402: "Payment Required",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        406: "Not Acceptable",
        407: "Proxy Authentication Required",
        408: "Request Timeout",
        409: "Conflict",
        410: "Gone",
        411: "Length Required",
        412: "Precondition Failed",
        413: "Request Entity Too Large",
        414: "Request-URI Too Long",
        415: "Unsupported Media Type",
        416: "Requested Range Not Satisfiable",
        417: "Expectation Failed",
        418: "I'm a teapot",
        419: "Authentication Timeout",
        420: "Enhance Your Calm",
        422: "Unprocessable Entity",
        423: "Locked",
        424: "Failed Dependency",
        425: "Unordered Collection",
        426: "Upgrade Required",
        428: "Precondition Required",
        429: "Too Many Requests",
        431: "Request Header Fields Too Large",
        440: "Login Timeout",
        449: "Retry With",
        450: "Blocked by Windows Parental Controls",
        451: "Redirect",
        500: "Internal Server Error",
        501: "Not Implemented",
        502: "Bad Gateway",
        503: "Service Unavailable",
        504: "Gateway Timeout",
        505: "HTTP Version Not Supported",
        506: "Variant Also Negotiates",
        507: "Insufficient Storage",
        508: "Loop Detected",
        509: "Bandwidth Limit Exceeded",
        510: "Not Extended",
        511: "Network Authentication Required",
        520: "Origin Error",
        522: "Connection Timed Out",
        523: "Proxy Declined Request",
        524: "A Timeout Occurred",
        598: "Network Read Timeout Error",
        599: "Network Connect Timeout Error"
    }

    def __init__(self, settings):
        self.settings = settings
        self.debug = settings.get('debug')
        self.network_connection = None
        self.tcp_connection = None
        self.use_count = 0
        self.hostname = None
        self.port = None
        self.scheme = None
        self.was_offline = None

        self.proxy = ''
        self.proxy_bypass = ''
        self.proxy_username = None
        self.proxy_password = None

    def close(self):
        """
        Closes any persistent/open connections
        """

        changed_state_back = False

        if self.tcp_connection:
            wininet.InternetCloseHandle(self.tcp_connection)
            self.tcp_connection = None

        if self.network_connection:
            wininet.InternetCloseHandle(self.network_connection)
            self.network_connection = None

        if self.was_offline:
            dw_connected_state = wintypes.DWORD(self.INTERNET_STATE_DISCONNECTED_BY_USER)
            dw_flags = wintypes.DWORD(0)
            connected_info = InternetConnectedInfo(dw_connected_state, dw_flags)
            wininet.InternetSetOptionA(
                None,
                self.INTERNET_OPTION_CONNECTED_STATE,
                ctypes.byref(connected_info),
                ctypes.sizeof(connected_info)
            )
            changed_state_back = True

        if self.debug and self.scheme and self.hostname:
            s = '' if self.use_count == 1 else 's'
            console_write(
                '''
                WinINet %s Debug General
                  Closing connection to %s on port %s after %s request%s
                ''',
                (self.scheme.upper(), self.hostname, self.port, self.use_count, s)
            )
            if changed_state_back:
                console_write(
                    '  Changed Internet Explorer back to Work Offline',
                    prefix=False
                )

        self.hostname = None
        self.port = None
        self.scheme = None
        self.use_count = 0
        self.was_offline = None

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
            WinDownloaderException: when an internal Windows error occurs

        :return:
            The string contents of the URL
        """

        if self.is_cache_fresh(url):
            cached = self.retrieve_cached(url)
            if cached:
                return cached

        url_info = urlparse(url)

        if not url_info.port:
            port = 443 if url_info.scheme == 'https' else 80
            hostname = url_info.netloc
        else:
            port = url_info.port
            hostname = url_info.hostname

        path = url_info.path
        if url_info.params:
            path += ';' + url_info.params
        if url_info.query:
            path += '?' + url_info.query

        username = url_info.username
        password = url_info.password

        request_headers = {
            'Accept-Encoding': self.supported_encodings()
        }
        if not username and not password:
            request_headers.update(self.build_auth_header(url))

        request_headers = self.add_conditional_headers(url, request_headers)

        created_connection = False
        # If we switched Internet Explorer out of "Work Offline" mode
        changed_to_online = False

        # If the user is requesting a connection to another server, close the connection
        if (self.hostname and self.hostname != hostname) or (self.port and self.port != port):
            self.close()

        # Reset the error info to a known clean state
        ctypes.windll.kernel32.SetLastError(0)

        # Save the internet setup in the class for re-use
        if not self.tcp_connection:
            created_connection = True

            # Connect to the internet if necessary
            state = self.read_option(None, self.INTERNET_OPTION_CONNECTED_STATE)
            state = ord(state)
            if state & self.INTERNET_STATE_DISCONNECTED or state & self.INTERNET_STATE_DISCONNECTED_BY_USER:
                # Track the previous state so we can go back once complete
                self.was_offline = True

                dw_connected_state = wintypes.DWORD(self.INTERNET_STATE_CONNECTED)
                dw_flags = wintypes.DWORD(0)
                connected_info = InternetConnectedInfo(dw_connected_state, dw_flags)
                wininet.InternetSetOptionA(
                    None,
                    self.INTERNET_OPTION_CONNECTED_STATE,
                    ctypes.byref(connected_info),
                    ctypes.sizeof(connected_info)
                )
                changed_to_online = True

            self.network_connection = wininet.InternetOpenW(
                self.settings.get('user_agent', ''),
                self.INTERNET_OPEN_TYPE_PRECONFIG,
                None,
                None,
                0
            )

            if not self.network_connection:
                error_string = text.format(
                    '''
                    %s %s during network phase of downloading %s.
                    ''',
                    (error_message, self.extract_error(), url)
                )
                raise WinDownloaderException(error_string)

            win_timeout = wintypes.DWORD(int(timeout) * 1000)
            wininet.InternetSetOptionA(
                self.network_connection,
                self.INTERNET_OPTION_CONNECT_TIMEOUT,
                ctypes.byref(win_timeout),
                ctypes.sizeof(win_timeout)
            )
            wininet.InternetSetOptionA(
                self.network_connection,
                self.INTERNET_OPTION_SEND_TIMEOUT,
                ctypes.byref(win_timeout),
                ctypes.sizeof(win_timeout)
            )
            wininet.InternetSetOptionA(
                self.network_connection,
                self.INTERNET_OPTION_RECEIVE_TIMEOUT,
                ctypes.byref(win_timeout),
                ctypes.sizeof(win_timeout)
            )

            # Don't allow HTTPS sites to redirect to HTTP sites
            tcp_flags = self.INTERNET_FLAG_IGNORE_REDIRECT_TO_HTTPS
            # Try to re-use an existing connection to the server
            tcp_flags |= self.INTERNET_FLAG_EXISTING_CONNECT
            self.tcp_connection = wininet.InternetConnectW(
                self.network_connection,
                hostname,
                port,
                username,
                password,
                self.INTERNET_SERVICE_HTTP,
                tcp_flags,
                0
            )

            if not self.tcp_connection:
                error_string = text.format(
                    '''
                    %s %s during connection phase of downloading %s.
                    ''',
                    (error_message, self.extract_error(), url)
                )
                raise WinDownloaderException(error_string)

            # Normally the proxy info would come from IE, but this allows storing it in
            # the Package Control settings file.
            proxy_username = self.settings.get('proxy_username')
            proxy_password = self.settings.get('proxy_password')
            if proxy_username and proxy_password:
                username = ctypes.c_wchar_p(proxy_username)
                password = ctypes.c_wchar_p(proxy_password)
                wininet.InternetSetOptionW(
                    self.tcp_connection,
                    self.INTERNET_OPTION_PROXY_USERNAME,
                    ctypes.cast(username, ctypes.c_void_p),
                    len(proxy_username)
                )
                wininet.InternetSetOptionW(
                    self.tcp_connection,
                    self.INTERNET_OPTION_PROXY_PASSWORD,
                    ctypes.cast(password, ctypes.c_void_p),
                    len(proxy_password)
                )

            self.hostname = hostname
            self.port = port
            self.scheme = url_info.scheme

        else:
            if self.debug:
                console_write(
                    '''
                    WinINet %s Debug General
                      Re-using connection to %s on port %s for request #%s
                    ''',
                    (
                        self.scheme.upper(),
                        self.hostname,
                        self.port,
                        self.use_count
                    )
                )

        error_string = None
        error_class = NetworkException
        location = None
        while tries > 0:
            tries -= 1
            try:
                http_connection = None

                # Keep-alive for better performance
                http_flags = self.INTERNET_FLAG_KEEP_CONNECTION
                # Prevent caching/retrieving from cache
                http_flags |= self.INTERNET_FLAG_RELOAD
                http_flags |= self.INTERNET_FLAG_NO_CACHE_WRITE
                http_flags |= self.INTERNET_FLAG_PRAGMA_NOCACHE
                # Use SSL
                if self.scheme == 'https':
                    http_flags |= self.INTERNET_FLAG_SECURE
                # WinINet would forward the credentials to any redirect target
                if 'Authorization' in request_headers:
                    http_flags |= self.INTERNET_FLAG_NO_AUTO_REDIRECT

                http_connection = wininet.HttpOpenRequestW(
                    self.tcp_connection,
                    'GET',
                    path,
                    'HTTP/1.1',
                    None,
                    None,
                    http_flags,
                    0
                )
                if not http_connection:
                    error_string = text.format(
                        '''
                        %s %s during HTTP connection phase of downloading %s.
                        ''',
                        (error_message, self.extract_error(), url)
                    )
                    raise WinDownloaderException(error_string)

                request_header_lines = []
                for header, value in request_headers.items():
                    request_header_lines.append("%s: %s" % (header, value))
                request_header_lines = "\r\n".join(request_header_lines)

                success = wininet.HttpSendRequestW(
                    http_connection,
                    request_header_lines,
                    len(request_header_lines),
                    None,
                    0
                )

                if not success:
                    error_string = text.format(
                        '''
                        %s %s during HTTP write phase of downloading %s.
                        ''',
                        (error_message, self.extract_error(), url)
                    )
                    raise WinDownloaderException(error_string)

                # If we try to query before here, the proxy info will not be available to the first request
                self.cache_proxy_info()
                if self.debug:
                    console_write(
                        '''
                        WinINet Debug Proxy
                          proxy: %s
                          proxy bypass: %s
                          proxy username: %s
                          proxy password: %s
                        ''',
                        (
                            redact(self.proxy, self.settings),
                            self.proxy_bypass,
                            self.proxy_username,
                            self.proxy_password and REDACTED
                        )
                    )

                self.use_count += 1

                if self.debug and created_connection:
                    if changed_to_online:
                        console_write(
                            '''
                            WinINet HTTP Debug General
                              Internet Explorer was set to Work Offline, temporarily going online
                            '''
                        )
                    if self.scheme == 'https':
                        cert_struct = self.read_option(
                            http_connection,
                            self.INTERNET_OPTION_SECURITY_CERTIFICATE_STRUCT
                        )

                        if cert_struct.lpszIssuerInfo:
                            issuer_info = cert_struct.lpszIssuerInfo.decode('cp1252')
                            issuer_parts = issuer_info.split("\r\n")
                        else:
                            issuer_parts = ['No issuer info']

                        if cert_struct.lpszSubjectInfo:
                            subject_info = cert_struct.lpszSubjectInfo.decode('cp1252')
                            subject_parts = subject_info.split("\r\n")
                        else:
                            subject_parts = ["No subject info"]

                        common_name = subject_parts[-1]

                        if cert_struct.ftStart.dwLowDateTime != 0 and cert_struct.ftStart.dwHighDateTime != 0:
                            issue_date = self.convert_filetime_to_datetime(cert_struct.ftStart)
                            issue_date = issue_date.strftime('%a, %d %b %Y %H:%M:%S GMT')
                        else:
                            issue_date = "No issue date"

                        if cert_struct.ftExpiry.dwLowDateTime != 0 and cert_struct.ftExpiry.dwHighDateTime != 0:
                            expiration_date = self.convert_filetime_to_datetime(cert_struct.ftExpiry)
                            expiration_date = expiration_date.strftime('%a, %d %b %Y %H:%M:%S GMT')
                        else:
                            expiration_date = "No expiration date"

                        console_write(
                            '''
                            WinINet HTTPS Debug General
                              Server SSL Certificate:
                                subject: %s
                                issuer: %s
                                common name: %s
                                issue date: %s
                                expire date: %s
                            ''',
                            (
                                ', '.join(subject_parts),
                                ', '.join(issuer_parts),
                                common_name,
                                issue_date,
                                expiration_date
                            )
                        )

                if self.debug:
                    # We can't get the real list of headers, so we generate one
                    # from what we do know

                    other_headers = []
                    for header, value in request_headers.items():
                        other_headers.append('%s: %s' % (header, value))
                    indented_headers = redact('\n  '.join(other_headers), self.settings)

                    console_write(
                        '''
                        WinINet %s Debug Write
                          GET %s HTTP/1.1
                          User-Agent: %s
                          Host: %s
                          Connection: Keep-Alive
                          Cache-Control: no-cache
                          %s
                        ''',
                        (
                            self.scheme.upper(),
                            path,
                            self.settings.get('user_agent'),
                            hostname,
                            indented_headers
                        )
                    )

                header_buffer_size = 8192

                try_again = True
                while try_again:
                    try_again = False

                    to_read_was_read = wintypes.DWORD(header_buffer_size)
                    headers_buffer = ctypes.create_string_buffer(header_buffer_size)

                    success = wininet.HttpQueryInfoA(
                        http_connection,
                        self.HTTP_QUERY_RAW_HEADERS_CRLF,
                        ctypes.byref(headers_buffer),
                        ctypes.byref(to_read_was_read),
                        None
                    )
                    if not success:
                        if ctypes.GetLastError() != self.ERROR_INSUFFICIENT_BUFFER:
                            error_string = text.format(
                                '''
                                %s %s during header read phase of downloading %s.
                                ''',
                                (error_message, self.extract_error(), url)
                            )
                            raise WinDownloaderException(error_string)
                        # The error was a buffer that was too small, so try again
                        header_buffer_size = to_read_was_read.value
                        try_again = True
                        continue

                    headers = b''
                    if to_read_was_read.value > 0:
                        headers += headers_buffer.raw[:to_read_was_read.value]
                    headers = headers.decode('iso-8859-1').rstrip("\r\n").split("\r\n")

                    if self.debug:
                        indented_headers = '\n  '.join(headers)
                        console_write(
                            '''
                            WinINet %s Debug Read
                              %s
                            ''',
                            (self.scheme.upper(), indented_headers)
                        )

                buffer_length = 65536
                output_buffer = ctypes.create_string_buffer(buffer_length)
                bytes_read = wintypes.DWORD()

                result = b''
                try_again = True
                while try_again:
                    try_again = False
                    wininet.InternetReadFile(http_connection, output_buffer, buffer_length, ctypes.byref(bytes_read))
                    if bytes_read.value > 0:
                        result += output_buffer.raw[:bytes_read.value]
                        check_size(len(result))
                        try_again = True

                general, headers = self.parse_headers(headers)
                self.handle_rate_limit(headers, url)

                if 'Authorization' in request_headers and general['status'] in (301, 302, 303, 307, 308):
                    if headers.get('location'):
                        location = self.resolve_redirect(url, headers['location'], redirects)
                        break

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

                # a 304 response has no body, but may still send the content's length
                if general['status'] != 304 and 'content-length' in headers \
                        and len(result) != int(headers['content-length']):
                    if self.debug:
                        console_write(
                            '''
                            Downloading %s returned incomplete body, trying again
                            ''',
                            url
                        )
                    continue

                encoding = headers.get('content-encoding')
                result = self.decode_response(encoding, result)

                result = self.cache_result('get', url, general['status'], headers, result)

                if general['status'] not in [200, 304]:
                    raise HttpError("HTTP error %s" % general['status'], general['status'])

                return result

            except RateLimitException:
                raise

            except Exception as e:

                # GitHub and BitBucket seem to time out a lot
                if str(e).find('timed out') != -1:
                    if tries and self.debug:
                        console_write(
                            '''
                            Downloading %s timed out, trying again
                            ''',
                            url
                        )
                    continue

                error_string = text.format(
                    '''
                    %s %s downloading %s.
                    ''',
                    (error_message, str(e), url)
                )
                # only an unreachable server or proxy counts as network failure
                if isinstance(e, HttpError):
                    if str(e.code) != '407':
                        error_class = DownloaderException
                elif not isinstance(e, (NetworkException, NonHttpError)):
                    error_class = DownloaderException

            finally:
                if http_connection:
                    wininet.InternetCloseHandle(http_connection)

            break

        if location:
            return self.download(location, error_message, timeout, tries + 1, redirects - 1)

        if error_string is None:
            # timeouts and incomplete responses, which were tried again
            error_string = '%s Timed out or incomplete response downloading %s.' % (error_message, url)

        raise error_class(error_string)

    def convert_filetime_to_datetime(self, filetime):
        """
        Windows returns times as 64-bit unsigned longs that are the number
        of hundreds of nanoseconds since Jan 1 1601. This converts it to
        a datetime object.

        :param filetime:
            A FileTime struct object

        :return:
            A (UTC) datetime object
        """

        hundreds_nano_seconds = struct.unpack(
            '>Q',
            struct.pack('>LL', filetime.dwHighDateTime, filetime.dwLowDateTime)
        )[0]
        seconds_since_1601 = hundreds_nano_seconds / 10000000
        epoch_seconds = seconds_since_1601 - 11644473600  # Seconds from Jan 1 1601 to Jan 1 1970
        return datetime.datetime.fromtimestamp(epoch_seconds)

    def extract_error(self):
        """
        Retrieves and formats an error from WinINet

        :return:
            A string with a nice description of the error
        """

        error_num = ctypes.GetLastError()
        raw_error_string = ctypes.FormatError(error_num)

        error_string = str(raw_error_string)

        # Try to fill in some known errors
        if error_string == "<no description>":
            error_lookup = {
                12007: 'host not found',
                12029: 'connection refused',
                12057: 'error checking for server certificate revocation',
                12169: 'invalid secure certificate',
                12157: 'secure channel error, server not providing SSL',
                12002: 'operation timed out'
            }
            if error_num in error_lookup:
                error_string = error_lookup[error_num]

        if error_string == "<no description>":
            return "(errno %s)" % error_num

        error_string = error_string[0].upper() + error_string[1:]
        return "%s (errno %s)" % (error_string, error_num)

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

    def cache_proxy_info(self):
        proxy_struct = self.read_option(self.network_connection, self.INTERNET_OPTION_PROXY)
        if proxy_struct.lpszProxy:
            self.proxy = proxy_struct.lpszProxy.decode('cp1252')
        if proxy_struct.lpszProxyBypass:
            self.proxy_bypass = proxy_struct.lpszProxyBypass.decode('cp1252')

        # Only try to read proxy username and password if there is a proxy server
        # Attempting to prevent https://github.com/wbond/package_control/issues/1122
        if self.proxy:
            self.proxy_username = self.read_option(self.tcp_connection, self.INTERNET_OPTION_PROXY_USERNAME)
            self.proxy_password = self.read_option(self.tcp_connection, self.INTERNET_OPTION_PROXY_PASSWORD)
        else:
            self.proxy_username = ''
            self.proxy_password = ''

    def read_option(self, handle, option):
        """
        Reads information about the internet connection, which may be a string or struct

        :param handle:
            The handle to query for the info

        :param option:
            The (int) option to get

        :return:
            A string, or one of the InternetCertificateInfo or InternetProxyInfo structs
        """

        option_buffer_size = 8192
        try_again = True

        while try_again:
            try_again = False

            to_read_was_read = wintypes.DWORD(option_buffer_size)
            option_buffer = ctypes.create_string_buffer(option_buffer_size)
            ref = ctypes.byref(option_buffer)

            success = wininet.InternetQueryOptionA(handle, option, ref, ctypes.byref(to_read_was_read))
            if not success:
                if ctypes.GetLastError() != self.ERROR_INSUFFICIENT_BUFFER:

                    # Some users report issues trying to fetch proxy information.
                    # Rather than bailing on the connection, we just return
                    # blank info.
                    if option == self.INTERNET_OPTION_PROXY:
                        return InternetProxyInfo()

                    raise NonHttpError(self.extract_error())

                # The error was a buffer that was too small, so try again
                option_buffer_size = to_read_was_read.value
                try_again = True
                continue

            if option == self.INTERNET_OPTION_SECURITY_CERTIFICATE_STRUCT:
                length = min(len(option_buffer), ctypes.sizeof(InternetCertificateInfo))
                cert_info = InternetCertificateInfo()
                ctypes.memmove(ctypes.addressof(cert_info), option_buffer, length)
                return cert_info
            elif option == self.INTERNET_OPTION_PROXY:
                length = min(len(option_buffer), ctypes.sizeof(InternetProxyInfo))
                proxy_info = InternetProxyInfo()
                ctypes.memmove(ctypes.addressof(proxy_info), option_buffer, length)
                return proxy_info
            else:
                option = b''
                if to_read_was_read.value > 0:
                    option += option_buffer.raw[:to_read_was_read.value]
                return option.decode('cp1252').rstrip("\x00")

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
            line = line.lstrip()
            if line.find('HTTP/') == 0:
                match = re.match(r'HTTP/(\d\.\d)\s+(\d+)\s+(.*)$', line)
                if match:
                    general['version'] = match.group(1)
                    general['status'] = int(match.group(2))
                    general['message'] = match.group(3)
                # The user's proxy is sending bad HTTP headers :-(
                else:
                    match = re.match(r'HTTP/(\d\.\d)\s+(\d+)$', line)
                    general['version'] = match.group(1)
                    general['status'] = int(match.group(2))
                    # Since the header didn't include the message, use our copy
                    message = self.HTTP_STATUS_MESSAGES[general['status']]
                    general['message'] = message
            else:
                name, value = line.split(':', 1)
                name = name.lower()
                if name in headers:
                    headers[name] += ', %s' % value.strip()
                else:
                    headers[name] = value.strip()

        return (general, headers)


class FileTime(ctypes.Structure):

    """
    A Windows struct used by InternetCertificateInfo for certificate
    date information
    """

    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD)
    ]


class InternetCertificateInfo(ctypes.Structure):

    """
    A Windows struct used to store information about an SSL certificate
    """

    _fields_ = [
        ("ftExpiry", FileTime),
        ("ftStart", FileTime),
        ("lpszSubjectInfo", ctypes.c_char_p),
        ("lpszIssuerInfo", ctypes.c_char_p),
        ("lpszProtocolName", ctypes.c_char_p),
        ("lpszSignatureAlgName", ctypes.c_char_p),
        ("lpszEncryptionAlgName", ctypes.c_char_p),
        ("dwKeySize", wintypes.DWORD)
    ]


class InternetProxyInfo(ctypes.Structure):

    """
    A Windows struct usd to store information about the configured proxy server
    """

    _fields_ = [
        ("dwAccessType", wintypes.DWORD),
        ("lpszProxy", ctypes.c_char_p),
        ("lpszProxyBypass", ctypes.c_char_p)
    ]


class InternetConnectedInfo(ctypes.Structure):

    """
    A Windows struct usd to store information about the global internet connection state
    """

    _fields_ = [
        ("dwConnectedState", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD)
    ]

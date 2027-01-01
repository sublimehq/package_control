import base64
from urllib.parse import unquote, urljoin, urlparse, urlunparse

from ..console_write import console_write
from .downloader_exception import DownloaderException


def strip_credentials(url):
    """
    Removes credentials from a URL, which are sent as header instead

    Otherwise other users could see them in the arguments of a process and
    urllib would treat them as part of the host name.

    :param url:
        A unicode string of the URL

    :return:
        The URL without user name and password
    """

    url_info = urlparse(url)
    if '@' not in url_info.netloc:
        return url
    return urlunparse(url_info._replace(netloc=url_info.netloc.rpartition('@')[2]))


class BasicAuthDownloader:

    """
    A base for downloaders to add an HTTP basic auth header
    """

    def build_auth_header(self, url):
        """
        Constructs an HTTP basic auth header for a URL, if present in
        settings

        :param url:
            A unicode string of the URL being downloaded

        :return:
            A dict with an HTTP header name as the key and the value as the
            value. Both are unicode strings.
        """

        auth_string = self.get_auth_string(url)
        if not auth_string:
            return {}
        b64_auth = base64.b64encode(auth_string.encode('utf-8')).decode('utf-8')
        return {"Authorization": "Basic %s" % b64_auth}

    def get_auth_string(self, url):
        """
        Constructs a string of username:password for use in HTTP basic auth

        :param url:
            A unicode string of the URL being downloaded

        :return:
            None, or a unicode string of the username:password for the URL
        """

        username, password = self.get_username_password(url)
        if username and password is not None:
            return "%s:%s" % (username, password)
        return None

    def get_username_password(self, url):
        """
        Returns a tuple of (username, password) for use in HTTP basic auth

        Those of the "http_basic_auth" setting take priority over the ones
        within the URL.

        Credentials are only returned for unencrypted http URLs, if they are
        configured for ``http://domain`` rather than just ``domain``.

        :param url:
            A unicode string of the URL being downloaded

        :return:
            A 2-element tuple of either (None, None) or (username, password)
            as unicode strings
        """

        url_info = urlparse(url)
        netloc = url_info.netloc.rpartition('@')[2]
        domain_name = netloc

        auth_settings = self.settings.get('http_basic_auth')
        if auth_settings and isinstance(auth_settings, dict):
            if url_info.scheme != 'https':
                key = 'http://' + domain_name
                if domain_name in auth_settings and key not in auth_settings:
                    console_write(
                        '''
                        Not sending credentials for "%s" over an unencrypted connection.
                        Add "%s" to the "http_basic_auth" setting to send them anyway.
                        ''',
                        (domain_name, key)
                    )
                domain_name = key

            params = auth_settings.get(domain_name)
            if params and isinstance(params, (list, tuple)) and len(params) == 2 and all(params):
                return (params[0], params[1])

        # the password is empty, if a token is specified as user name
        if url_info.username:
            return (unquote(url_info.username), unquote(url_info.password or ''))
        return (None, None)

    def resolve_redirect(self, url, location, redirects):
        """
        Used by downloaders, which need to follow redirects themselves to
        avoid credentials being forwarded to the redirect target

        :param url:
            The URL which responded with a redirect

        :param location:
            The value of the ``Location`` header of the response

        :param redirects:
            The number of redirects still allowed to follow

        :raises:
            DownloaderException: if the redirect must not be followed

        :return:
            The absolute URL to download
        """

        if redirects <= 0:
            raise DownloaderException('Too many redirects downloading %s.' % url)

        target = urljoin(url, location)
        allowed_schemes = ('https',) if urlparse(url).scheme == 'https' else ('http', 'https')
        if urlparse(target).scheme not in allowed_schemes:
            raise DownloaderException('Refusing redirect from %s to %s.' % (url, target))

        return target

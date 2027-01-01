from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler


class SafeRedirectHandler(HTTPRedirectHandler):

    """
    A urllib handler, which neither forwards credentials to redirect targets
    nor follows redirects from https to http

    :param build_auth_header:
        A function returning the ``Authorization`` header to send to a URL
    """

    def __init__(self, build_auth_header):
        self.build_auth_header = build_auth_header

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # `req.type` is not reliable, as proxies modify it
        if urlparse(req.get_full_url()).scheme == 'https' and urlparse(newurl).scheme != 'https':
            # Make sure the response is closed so we can re-use the connection
            fp.read()
            fp.close()
            raise URLError('Refusing redirect to {}'.format(newurl))

        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            # urllib copies all headers of the original request
            new_req.headers.pop('Authorization', None)
            # the proxy handlers add it again, if the target is reached via a proxy
            new_req.headers.pop('Proxy-authorization', None)
            new_req.headers.update(self.build_auth_header(new_req.get_full_url()))
        return new_req

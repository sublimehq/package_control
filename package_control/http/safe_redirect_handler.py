from urllib.request import HTTPRedirectHandler


class SafeRedirectHandler(HTTPRedirectHandler):

    """
    A urllib handler, which does not forward credentials to redirect targets

    :param build_auth_header:
        A function returning the ``Authorization`` header to send to a URL
    """

    def __init__(self, build_auth_header):
        self.build_auth_header = build_auth_header

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            # urllib copies all headers of the original request
            new_req.headers.pop('Authorization', None)
            new_req.headers.update(self.build_auth_header(new_req.get_full_url()))
        return new_req

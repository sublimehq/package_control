"""
Web servers on the loopback interface to test downloaders against
"""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn


class RequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers))
        status, headers, body = self.server.respond(self.path, self.headers)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if 'Content-Length' not in headers:
            self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class LoopbackServer(ThreadingMixIn, HTTPServer):

    """
    A server, which is running until ``close()`` is called

    :param respond:
        A function, which is passed the requested path and headers and returns
        a tuple of status code, dict of headers and binary body.

    :param ssl_context:
        An ``ssl.SSLContext`` to serve https.

    :ivar requests:
        A list of ``(path, headers)`` tuples of all received requests
    """

    daemon_threads = True

    def __init__(self, respond, ssl_context=None):
        super().__init__(('127.0.0.1', 0), RequestHandler)
        self.respond = respond
        self.requests = []
        if ssl_context:
            self.socket = ssl_context.wrap_socket(self.socket, server_side=True)
            self.url = 'https://localhost:{}'.format(self.server_port)
        else:
            self.url = 'http://127.0.0.1:{}'.format(self.server_port)
        self.netloc = self.url.split('/')[2]
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    def handle_error(self, request, client_address):
        pass

    def close(self):
        self.shutdown()
        self.server_close()

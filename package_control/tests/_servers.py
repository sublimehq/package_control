"""
Web servers on the loopback interface to test downloaders against
"""

import base64
import hashlib
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.request import parse_http_list, parse_keqv_list

PROXY_USERNAME = 'proxy-user'
PROXY_PASSWORD = 'proxy p\u00e4ss:word'


def _md5(string):
    return hashlib.md5(string.encode('utf-8')).hexdigest()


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


class ConnectProxy:

    """
    A proxy, which tunnels CONNECT requests

    :param ssl_context:
        An ``ssl.SSLContext`` to act as https proxy

    :param inject:
        Bytes to answer with, instead of tunneling to the server

    :param challenges:
        A list of "Proxy-Authenticate" headers to require authentication of
        ``PROXY_USERNAME``

    :param reply:
        Bytes to answer successful requests with

    :ivar requests:
        A list of all received request lines

    :ivar authorizations:
        A list of all received "Proxy-Authorization" headers
    """

    BASIC = ['Basic realm="proxy"']
    DIGEST = ['Digest realm="proxy", nonce="1a2b3c", qop="auth,auth-int", opaque="4d"']

    def __init__(self, ssl_context=None, inject=None, challenges=None,
                 reply=b'HTTP/1.1 200 Connection established\r\n\r\n'):
        self.ssl_context = ssl_context
        self.inject = inject
        self.challenges = challenges
        self.reply = reply
        self.requests = []
        self.authorizations = []
        self.tunneled = []
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(5)
        self.netloc = 'localhost:{}'.format(self.listener.getsockname()[1])
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self):
        self.listener.close()

    def serve(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()

    def read_request(self, client):
        head = b''
        while not head.endswith(b'\r\n\r\n'):
            byte = client.recv(1)
            if not byte:
                raise OSError('Connection closed')
            head += byte
        lines = head.decode('iso-8859-1').split('\r\n')
        headers = dict(line.split(': ', 1) for line in lines[1:] if ': ' in line)
        self.requests.append(lines[0])
        return lines[0].split()[1], headers.get('Proxy-Authorization')

    def is_authorized(self, target, authorization):
        if not authorization:
            return False
        self.authorizations.append(authorization)
        method, value = authorization.split(' ', 1)
        if method == 'Basic':
            credentials = '{}:{}'.format(PROXY_USERNAME, PROXY_PASSWORD).encode('utf-8')
            return value == base64.b64encode(credentials).decode('ascii')
        fields = parse_keqv_list(parse_http_list(value))
        expected = _md5(':'.join((
            _md5('{}:proxy:{}'.format(PROXY_USERNAME, PROXY_PASSWORD)),
            '1a2b3c', fields['nc'], fields['cnonce'], 'auth',
            _md5('CONNECT:' + target)
        )))
        return fields['response'] == expected and fields['uri'] == target and fields['opaque'] == '4d'

    def handle(self, client):
        try:
            client.settimeout(3)
            if self.ssl_context:
                client = self.ssl_context.wrap_socket(client, server_side=True)
            target, authorization = self.read_request(client)
            while self.challenges and not self.is_authorized(target, authorization):
                headers = ''.join('Proxy-Authenticate: {}\r\n'.format(c) for c in self.challenges)
                client.sendall((
                    'HTTP/1.1 407 Proxy Authentication Required\r\n'
                    + headers + 'Content-Length: 6\r\n\r\ndenied'
                ).encode('ascii'))
                target, authorization = self.read_request(client)
            client.sendall(self.reply)
            data = client.recv(65536)
            self.tunneled.append(data)
            if self.inject:
                client.sendall(self.inject)
                return
            port = int(target.split(':')[1])
            server = socket.create_connection(('127.0.0.1', port), 3)
            server.sendall(data)
            thread = threading.Thread(target=self.pipe, args=(server, client), daemon=True)
            thread.start()
            self.pipe(client, server)
        except OSError:
            pass
        finally:
            client.close()

    @staticmethod
    def pipe(source, target):
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass

import ipaddress
import re
import socket
import ssl
from http.client import HTTPS_PORT

from ..console_write import console_write
from .debuggable_http_connection import DebuggableHTTPConnection
from .debuggable_https_response import DebuggableHTTPSResponse
from .invalid_certificate_exception import InvalidCertificateException
from .proxy_auth import build_proxy_authorization


class ValidatingHTTPSConnection(DebuggableHTTPConnection):

    """
    A custom HTTPConnection class that validates SSL certificates, and
    allows proxy authentication for HTTPS connections.
    """

    default_port = HTTPS_PORT

    response_class = DebuggableHTTPSResponse
    _debug_protocol = 'HTTPS'

    def __init__(self, host, port=None, ca_certs=None, extra_ca_certs=None, **kwargs):
        passed_args = {}
        if 'timeout' in kwargs:
            passed_args['timeout'] = kwargs['timeout']
        if 'debug' in kwargs:
            passed_args['debug'] = kwargs['debug']
        DebuggableHTTPConnection.__init__(self, host, port, **passed_args)

        self.passwd = kwargs.get('passwd')

        if 'user_agent' in kwargs:
            self.user_agent = kwargs['user_agent']

        # build ssl context

        context = ssl.SSLContext(
            ssl.PROTOCOL_TLS_CLIENT if hasattr(ssl, 'PROTOCOL_TLS_CLIENT') else ssl.PROTOCOL_SSLv23)

        if hasattr(context, 'minimum_version'):
            context.minimum_version = ssl.TLSVersion.TLSv1_2
        else:
            context.options = ssl.OP_ALL | ssl.OP_NO_SSLv2 | ssl.OP_NO_SSLv3 \
                | ssl.OP_NO_COMPRESSION | ssl.OP_CIPHER_SERVER_PREFERENCE
            # older versions don't support TLS 1.2
            if ssl.OPENSSL_VERSION_INFO >= (1, 0, 1):
                # python 3.3 lacks `ssl.OP_NO_TLSv1_1`, which is 0x10000000
                context.options |= ssl.OP_NO_TLSv1 | 0x10000000

        context.verify_mode = ssl.CERT_REQUIRED
        if hasattr(context, 'check_hostname'):
            context.check_hostname = True
        if hasattr(context, 'post_handshake_auth'):
            context.post_handshake_auth = True

        if ca_certs:
            context.load_verify_locations(ca_certs)
            self.ca_certs = ca_certs
        elif hasattr(context, 'load_default_certs'):
            context.load_default_certs(ssl.Purpose.SERVER_AUTH)
            self.ca_certs = "OS native store"
        else:
            raise InvalidCertificateException(self.host, self.port, "CA missing")

        if extra_ca_certs:
            try:
                context.load_verify_locations(extra_ca_certs)
            except Exception:
                pass

        self._context = context

    def get_valid_hosts_for_cert(self, cert):
        """
        Returns a list of valid hostnames for an SSL certificate

        :param cert: A dict from SSLSocket.getpeercert()

        :return: An array of hostnames
        """

        if 'subjectAltName' in cert:
            return [x[1] for x in cert['subjectAltName'] if x[0].lower() == 'dns']
        else:
            return [x[0][1] for x in cert['subject'] if x[0][0].lower() == 'commonname']

    @staticmethod
    def matches_ip_address(cert, hostname):
        """
        Checks if the cert is valid for an IP address

        :param cert: A dict from SSLSocket.getpeercert()

        :param hostname: A string hostname or IP address

        :return: A boolean if the hostname is an IP address the cert is valid for
        """

        try:
            address = ipaddress.ip_address(hostname)
            return any(
                name == 'IP Address' and ipaddress.ip_address(value.strip()) == address
                for name, value in cert.get('subjectAltName', ())
            )
        except ValueError:
            return False

    def validate_cert_host(self, cert, hostname):
        """
        Checks if the cert is valid for the hostname

        :param cert: A dict from SSLSocket.getpeercert()

        :param hostname: A string hostname to check

        :return: A boolean if the cert is valid for the hostname
        """

        if self.matches_ip_address(cert, hostname):
            return True
        hosts = self.get_valid_hosts_for_cert(cert)
        for host in hosts:
            host_re = host.replace('.', r'\.').replace('*', r'[^.]*')
            if re.search('^%s$' % (host_re,), hostname, re.I):
                return True
        return False

    # Compatibility for python 3.3 vs 3.8
    #   python 3.8 replaced _set_hostport() by _get_hostport()
    if not hasattr(DebuggableHTTPConnection, '_set_hostport'):

        def _set_hostport(self, host, port):
            (self.host, self.port) = self._get_hostport(host, port)
            self._validate_host(self.host)

    def _tunnel(self):
        """
        This custom _tunnel method allows us to read and print the debug
        log for the whole response before throwing an error, and adds
        support for proxy authentication
        """

        self._proxy_host = self.host
        self._proxy_port = self.port
        self._set_hostport(self._tunnel_host, self._tunnel_port)

        self._tunnel_headers['Host'] = "%s:%s" % (self.host, self.port)
        self._tunnel_headers['User-Agent'] = self.user_agent
        self._tunnel_headers['Proxy-Connection'] = 'Keep-Alive'

        request = "CONNECT %s:%d HTTP/1.1\r\n" % (self.host, self.port)
        for header, value in self._tunnel_headers.items():
            request += "%s: %s\r\n" % (header, value)
        request += "\r\n"

        request = bytes(request, 'iso-8859-1')

        self.send(request)

        response = self.response_class(self.sock, method=self._method)
        (version, code, message) = response._read_status()

        status_line = "%s %s %s" % (version, code, message.rstrip())
        headers = [status_line]

        content_length = 0
        close_connection = False
        challenges = []
        while True:
            line = response.fp.readline()

            line = line.decode('iso-8859-1')

            # the end of the headers or of the connection
            if line in ('\r\n', '\n', ''):
                break

            headers.append(line.rstrip())

            name, _, value = line.partition(':')
            name = name.strip().lower()
            value = value.strip()
            if name == 'content-length':
                content_length = int(value)

            elif name in ['connection', 'proxy-connection'] and value.lower() == 'close':
                close_connection = True

            elif name == 'proxy-authenticate':
                challenges.append(value)

        if self.debuglevel in [-1, 5]:
            indented_headers = '\n  '.join(headers)
            console_write(
                '''
                Urllib %s Debug Read
                  %s
                ''',
                (self._debug_protocol, indented_headers)
            )

        # Handle proxy auth for SSL connections since regular urllib punts on this
        if code == 407 and self.passwd and 'Proxy-Authorization' not in self._tunnel_headers:
            if content_length:
                response._safe_read(content_length)

            username, password = self.passwd.find_user_password(None, "%s:%s" % (
                self._proxy_host, self._proxy_port))

            authorization = build_proxy_authorization(
                challenges, username, password, "%s:%s" % (self.host, self.port))
            if authorization:
                self._tunnel_headers['Proxy-Authorization'] = authorization

            if 'Proxy-Authorization' in self._tunnel_headers:
                self.host = self._proxy_host
                self.port = self._proxy_port

                # If the proxy wanted the connection closed, we need to make a new connection
                if close_connection:
                    self.sock.close()
                    self.sock = socket.create_connection((self.host, self.port), self.timeout)

                return self._tunnel()

        if code != 200:
            self.close()
            raise socket.error("Tunnel connection failed: %d %s" % (code, message.strip()))

    def connect(self):
        """
        Adds debugging and SSL certification validation
        """

        if self.debuglevel == -1:
            console_write(
                '''
                Urllib HTTPS Debug General
                  Connecting to %s on port %s
                ''',
                (self.host, self.port)
            )

        self.sock = socket.create_connection((self.host, self.port), self.timeout)
        if self._tunnel_host:
            self._tunnel()

        if self.debuglevel == -1:
            console_write(
                '''
                Urllib HTTPS Debug General
                  Upgrading connection to SSL using CA certs from %s
                ''',
                self.ca_certs
            )

        hostname = self.host.split(':', 0)[0]

        # We don't call load_cert_chain() with self.key_file and self.cert_file
        # since that is for servers, and this code only supports client mode
        if self.debuglevel == -1:
            console_write(
                '''
                  Using hostname "%s" for TLS SNI extension
                ''',
                hostname,
                indent='  ',
                prefix=False
            )
        self.sock = self._context.wrap_socket(
            self.sock,
            server_hostname=hostname
        )

        if self.debuglevel == -1:
            cipher_info = self.sock.cipher()
            console_write(
                '''
                  Successfully upgraded connection to %s:%s with SSL
                  Using %s with cipher %s
                ''',
                (self.host, self.port, cipher_info[1], cipher_info[0]),
                indent='  ',
                prefix=False
            )

        # This debugs and validates the SSL certificate
        if self._context.verify_mode & ssl.CERT_REQUIRED:
            cert = self.sock.getpeercert()

            if self.debuglevel == -1:
                subjectMap = {
                    'organizationName': 'O',
                    'commonName': 'CN',
                    'organizationalUnitName': 'OU',
                    'countryName': 'C',
                    'serialNumber': 'serialNumber',
                    'commonName': 'CN',
                    'localityName': 'L',
                    'stateOrProvinceName': 'S',
                    '1.3.6.1.4.1.311.60.2.1.2': 'incorporationState',
                    '1.3.6.1.4.1.311.60.2.1.3': 'incorporationCountry'
                }
                subject_list = list(cert['subject'])
                subject_list.reverse()
                subject_parts = []
                for pair in subject_list:
                    if pair[0][0] in subjectMap:
                        field_name = subjectMap[pair[0][0]]
                    else:
                        field_name = pair[0][0]
                    subject_parts.append(field_name + '=' + pair[0][1])

                console_write(
                    '''
                      Server SSL certificate:
                        subject: %s
                    ''',
                    ','.join(subject_parts),
                    indent='  ',
                    prefix=False
                )
                if 'subjectAltName' in cert:
                    alt_names = [c[1] for c in cert['subjectAltName']]
                    alt_names = ', '.join(alt_names)
                    console_write('    subject alt name: %s', alt_names, prefix=False)
                if 'notAfter' in cert:
                    console_write('    expire date: %s', cert['notAfter'], prefix=False)

            if not self.validate_cert_host(cert, hostname):
                if self.debuglevel == -1:
                    console_write('  Certificate INVALID', prefix=False)

                raise InvalidCertificateException(hostname, cert, 'hostname mismatch')

            if self.debuglevel == -1:
                console_write('  Certificate validated for %s', hostname, prefix=False)

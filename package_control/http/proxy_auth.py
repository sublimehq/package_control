"""
Authentication at proxies, which tunnel CONNECT requests

Neither urllib nor oscrypto can do it on their own.
"""

import base64
import binascii
import hashlib
import os
from urllib.request import parse_http_list, parse_keqv_list


def build_proxy_authorization(challenges, username, password, target):
    """
    Answers the challenge of a proxy, which requires authentication

    :param challenges:
        A list of unicode strings with the values of all "Proxy-Authenticate"
        headers of the response

    :param username:
        The username to use

    :param password:
        The password to use

    :param target:
        The "host:port" the CONNECT request refers to

    :return:
        The value of the "Proxy-Authorization" header or None, if the proxy
        can't be authenticated at
    """

    if not username or password is None:
        return None

    supported = {}
    for challenge in challenges:
        method, _, fields = challenge.partition(' ')
        supported[method.lower()] = fields

    if 'digest' in supported:
        response = _build_digest_response(supported['digest'], username, password, target)
        return response and 'Digest ' + response

    if 'basic' in supported:
        credentials = '{}:{}'.format(username, password).encode('utf-8')
        return 'Basic ' + base64.b64encode(credentials).decode('ascii')

    return None


def _build_digest_response(fields, username, password, target):
    """
    :param fields:
        The string portion of the "Proxy-Authenticate" header after "Digest "

    :return:
        None if the challenge is not supported, otherwise the string of fields of
        the "Proxy-Authorization: Digest" header
    """

    fields = parse_keqv_list(parse_http_list(fields))

    realm = fields.get('realm')
    nonce = fields.get('nonce')
    qop = fields.get('qop')
    algorithm = fields.get('algorithm')
    opaque = fields.get('opaque')

    # a proxy may offer several kinds of protection, of which "auth" is supported
    if qop is not None:
        if 'auth' not in [value.strip() for value in qop.split(',')]:
            return None
        qop = 'auth'

    hash_function = {'md5': hashlib.md5, 'sha': hashlib.sha1}.get((algorithm or 'md5').lower())
    if not hash_function:
        return None

    def digest(string):
        return hash_function(string.encode('utf-8')).hexdigest()

    ha1 = digest('{}:{}:{}'.format(username, realm, password))
    ha2 = digest('CONNECT:' + target)

    response_fields = [('username', username), ('realm', realm), ('nonce', nonce), ('uri', target)]
    unquoted_fields = []
    if qop is None:
        response = digest('{}:{}:{}'.format(ha1, nonce, ha2))
    else:
        nc = '00000001'
        cnonce = binascii.hexlify(os.urandom(8)).decode('ascii')
        response = digest(':'.join((ha1, nonce, nc, cnonce, qop, ha2)))
        response_fields.append(('cnonce', cnonce))
        unquoted_fields = [('qop', qop), ('nc', nc)]
    response_fields.append(('response', response))
    if opaque is not None:
        response_fields.append(('opaque', opaque))
    if algorithm:
        unquoted_fields.append(('algorithm', algorithm))

    return ', '.join(
        ['{}="{}"'.format(name, value) for name, value in response_fields]
        + ['{}={}'.format(name, value) for name, value in unquoted_fields]
    )

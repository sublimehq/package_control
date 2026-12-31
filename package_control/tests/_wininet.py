"""
A fake of Windows' WinINet library, which allows to test ``WinINetDownloader``
on all platforms without network access
"""

import ctypes
import importlib
import sys
from unittest import mock


class FakeWinINet:

    """
    :param respond:
        A function, which is passed a url and a dict of request headers and
        returns a tuple of status line, dict of headers and binary body.

    :ivar requests:
        A list of ``(url, headers, flags)`` tuples of all sent requests
    """

    def __init__(self, respond):
        self.respond = respond
        self.requests = []
        self.host = None

    def InternetOpenW(self, *args):
        return 1

    def InternetSetOptionA(self, *args):
        return 1

    def InternetSetOptionW(self, *args):
        return 1

    def InternetCloseHandle(self, handle):
        return 1

    def InternetConnectW(self, network, host, port, *args):
        self.host = host
        return 2

    def HttpOpenRequestW(self, connection, method, path, version, referrer, types, flags, context):
        # INTERNET_FLAG_SECURE
        scheme = 'https' if flags & 0x00800000 else 'http'
        self.request = ['{}://{}{}'.format(scheme, self.host, path), {}, flags]
        return 3

    def HttpSendRequestW(self, request, header_lines, *args):
        self.request[1] = dict(line.split(': ', 1) for line in header_lines.split('\r\n') if line)
        self.requests.append(tuple(self.request))
        status, headers, self.body = self.respond(*self.request[:2])
        lines = [status] + ['{}: {}'.format(name, value) for name, value in headers.items()]
        self.response_headers = ('\r\n'.join(lines) + '\r\n\r\n').encode('iso-8859-1')
        return 1

    def HttpQueryInfoA(self, request, level, buffer_ref, size_ref, index):
        ctypes.memmove(buffer_ref._obj, self.response_headers, len(self.response_headers))
        size_ref._obj.value = len(self.response_headers)
        return 1

    def InternetReadFile(self, request, buffer, size, read_ref):
        chunk, self.body = self.body[:size], self.body[size:]
        ctypes.memmove(buffer, chunk, len(chunk))
        read_ref._obj.value = len(chunk)
        return 1


def fake_wininet_downloader(test_case, respond, settings):
    """
    :return:
        A tuple of ``(WinINetDownloader, FakeWinINet)``
    """

    name = '..downloaders.wininet_downloader'
    if sys.platform == 'win32':
        module = importlib.import_module(name, __package__)
    else:
        try:
            with mock.patch.object(ctypes, 'windll', mock.Mock(), create=True):
                module = importlib.import_module(name, __package__)
        except (ImportError, ValueError):
            test_case.skipTest('ctypes.wintypes is not available')

    wininet = FakeWinINet(respond)
    for target, attribute, replacement in (
        (module, 'wininet', wininet),
        (ctypes, 'windll', mock.Mock()),
    ):
        patcher = mock.patch.object(target, attribute, replacement, create=True)
        patcher.start()
        test_case.addCleanup(patcher.stop)

    downloader = module.WinINetDownloader(settings)
    # INTERNET_STATE_CONNECTED
    downloader.read_option = lambda handle, option: b'\x01'
    downloader.cache_proxy_info = lambda: None
    test_case.addCleanup(downloader.close)
    return downloader, wininet

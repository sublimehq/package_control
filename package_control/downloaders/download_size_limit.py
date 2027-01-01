"""
Limits the size of downloads, so no server can exhaust the memory
"""

MAX_DOWNLOAD_SIZE = 512 * 1024 * 1024


class DownloadTooLargeError(Exception):
    def __str__(self):
        return 'Response exceeds the size limit of {} bytes'.format(MAX_DOWNLOAD_SIZE)


def check_size(size):
    """
    :param size:
        The number of bytes of a response

    :raises:
        DownloadTooLargeError, if the response is too large
    """

    if size > MAX_DOWNLOAD_SIZE:
        raise DownloadTooLargeError()


def read_limited(read):
    """
    Reads a response of limited size

    :param read:
        A function returning up to the passed number of bytes or an empty byte
        string at the end of the response

    :raises:
        DownloadTooLargeError, if the response is too large

    :return:
        The byte string of the whole response
    """

    chunks = []
    size = 0
    while True:
        chunk = read(65536)
        if not chunk:
            return b''.join(chunks)
        size += len(chunk)
        check_size(size)
        chunks.append(chunk)

class DownloaderException(Exception):

    """If a downloader could not download a URL"""


class NetworkException(DownloaderException):

    """
    If a server or proxy couldn't be reached or no complete response was
    received, e.g. as there is no network connection.

    Errors reported by a reachable server are plain ``DownloaderException``.
    """

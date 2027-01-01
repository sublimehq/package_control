from .downloader_exception import NetworkException


class WinDownloaderException(NetworkException):

    """
    If the WinInetDownloader ran into a windows-specific error. The means we
    should retry with the UrllibDownloader.
    """

    pass

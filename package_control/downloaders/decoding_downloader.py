import gzip
import zlib
from io import BytesIO

try:
    import bz2
except (ImportError):
    bz2 = None

try:
    from compression import zstd
except (ImportError):
    zstd = None

from . import download_size_limit
from .download_size_limit import check_size, read_limited
from .downloader_exception import DownloaderException


class DecodingDownloader:

    """
    A base for downloaders that provides the ability to decode bzip2ed, gzipped
    or deflated content.
    """

    def supported_encodings(self):
        """
        Determines the supported encodings we can decode

        :return:
            A comma-separated string of valid encodings
        """

        encodings = 'gzip,deflate'
        if bz2:
            encodings = 'bzip2,' + encodings
        if zstd:
            encodings = 'zstd,' + encodings
        return encodings

    def decode_response(self, encoding, response):
        """
        Decodes the raw response from the web server based on the
        Content-Encoding HTTP header

        :param encoding:
            The value of the Content-Encoding HTTP header

        :param response:
            The raw response from the server

        :return:
            The decoded response
        """

        if encoding == 'zstd':
            if zstd:
                try:
                    return read_limited(zstd.ZstdFile(BytesIO(response)).read)
                except Exception as exc:
                    raise DownloaderException('Unable to decompress response! {}'.format(exc)) from None
            # reaching this would mean the server misbehaving
            raise DownloaderException('Received zstd file contents, but was unable to import the zstd module')
        elif encoding == 'bzip2':
            if bz2:
                try:
                    return read_limited(bz2.BZ2File(BytesIO(response)).read)
                except Exception as exc:
                    raise DownloaderException('Unable to decompress response! {}'.format(exc)) from None
            # reaching this would mean the server misbehaving
            raise DownloaderException('Received bzip2 file contents, but was unable to import the bz2 module')
        elif encoding == 'gzip':
            try:
                return read_limited(gzip.GzipFile(fileobj=BytesIO(response)).read)
            except Exception as exc:
                raise DownloaderException('Unable to decompress response! {}'.format(exc)) from None
        elif encoding == 'deflate':
            # e.g. responses without content
            if not response:
                return response
            try:
                try:
                    return self._inflate(response, zlib.MAX_WBITS)
                except zlib.error:
                    return self._inflate(response, -zlib.MAX_WBITS)
            except Exception as exc:
                raise DownloaderException('Unable to decompress response! {}'.format(exc)) from None

        return response

    @staticmethod
    def _inflate(response, wbits):
        decompresser = zlib.decompressobj(wbits)
        # don't inflate more than needed to tell, that it is too much
        content = decompresser.decompress(response, download_size_limit.MAX_DOWNLOAD_SIZE + 1)
        check_size(len(content))
        content += decompresser.flush()
        # `zlib` doesn't complain about missing data
        if not decompresser.eof:
            raise EOFError('Response ended before the end-of-stream marker was reached')
        return content

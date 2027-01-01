# coding: utf-8
from __future__ import unicode_literals, division, absolute_import, print_function

import hashlib
import struct
import time

from .._asn1 import Certificate
from .._ffi import (
    array_from_pointer,
    buffer_from_bytes,
    bytes_from_buffer,
    cast,
    deref,
    is_null,
    new,
    null,
    struct_from_buffer,
    unwrap,
)
from ._crypt32 import crypt32, Crypt32Const, get_error, handle_error


__all__ = [
    'extract_from_system',
    'system_path',
]


def system_path():
    return None


def extract_from_system(cert_callback=None, callback_only_on_failure=False):
    """
    Extracts trusted CA certificates from the Windows certificate store

    :param cert_callback:
        A callback that is called once for each certificate in the trust store.
        It should accept two parameters: an asn1crypto.x509.Certificate object,
        and a reason. The reason will be None if the certificate is being
        exported, otherwise it will be a unicode string of the reason it won't.

    :param callback_only_on_failure:
        A boolean - if the callback should only be called when a certificate is
        not exported.

    :raises:
        OSError - when an error is returned by the OS crypto library

    :return:
        A list of 3-element tuples:
         - 0: a byte string of a DER-encoded certificate
         - 1: a set of unicode strings that are OIDs of purposes to trust the
              certificate for
         - 2: a set of unicode strings that are OIDs of purposes to reject the
              certificate for
    """

    certificates = {}
    processed = {}

    now = time.time()

    # Certificates, which Windows explicitly distrusts, even if they are part of
    # one of the other stores
    for _, _, data in _enumerate_store('Disallowed'):
        processed[hashlib.sha1(data).digest()] = True
        if cert_callback:
            cert_callback(Certificate.load(data), 'explicitly distrusted')

    for store in ["ROOT", "CA"]:
        for context_pointer, context, data in _enumerate_store(store):
            trust_all = False
            digest = hashlib.sha1(data).digest()
            if digest in processed:
                continue

            processed[digest] = True
            cert_info = unwrap(context.pCertInfo)

            # The "CA" store holds intermediate certificates. A self-issued one
            # is not trusted by Windows, unless it is part of the "ROOT" store.
            if store == 'CA' and _blob_bytes(cert_info.Issuer) == _blob_bytes(cert_info.Subject):
                if cert_callback:
                    cert_callback(Certificate.load(data), 'not a trusted root')
                continue

            if _convert_filetime_to_timestamp(cert_info.NotBefore) > now:
                if cert_callback:
                    cert_callback(Certificate.load(data), 'not yet valid')
                continue

            if _convert_filetime_to_timestamp(cert_info.NotAfter) < now:
                if cert_callback:
                    cert_callback(Certificate.load(data), 'no longer valid')
                continue

            trust_oids = set()
            reject_oids = set()

            # Here we grab the extended key usage properties that Windows
            # layers on top of the extended key usage extension that is
            # part of the certificate itself. For highest security, users
            # should only use certificates for the intersection of the two
            # lists of purposes. However, many seen to treat the OS trust
            # list as an override.
            to_read = new(crypt32, 'DWORD *', 0)
            res = crypt32.CertGetEnhancedKeyUsage(
                context_pointer,
                Crypt32Const.CERT_FIND_PROP_ONLY_ENHKEY_USAGE_FLAG,
                null(),
                to_read
            )

            # Per the Microsoft documentation, if CRYPT_E_NOT_FOUND is returned
            # from get_error(), it means the certificate is valid for all purposes
            error_code, _ = get_error()
            if not res:
                if error_code != Crypt32Const.CRYPT_E_NOT_FOUND:
                    handle_error(res)
                trust_all = True
            else:
                usage_buffer = buffer_from_bytes(deref(to_read))
                res = crypt32.CertGetEnhancedKeyUsage(
                    context_pointer,
                    Crypt32Const.CERT_FIND_PROP_ONLY_ENHKEY_USAGE_FLAG,
                    cast(crypt32, 'CERT_ENHKEY_USAGE *', usage_buffer),
                    to_read
                )
                handle_error(res)

                key_usage_pointer = struct_from_buffer(crypt32, 'CERT_ENHKEY_USAGE', usage_buffer)
                key_usage = unwrap(key_usage_pointer)

                if key_usage.cUsageIdentifier == 0:
                    # The error code is only meaningful without any usage, as it
                    # may be a left over of a previous call otherwise
                    if error_code != Crypt32Const.CRYPT_E_NOT_FOUND:
                        # Having no enhanced usage properties means a cert is distrusted
                        if cert_callback:
                            cert_callback(Certificate.load(data), 'explicitly distrusted')
                        continue
                    trust_all = True

                else:
                    oids = array_from_pointer(
                        crypt32,
                        'LPCSTR',
                        key_usage.rgpszUsageIdentifier,
                        key_usage.cUsageIdentifier
                    )
                    for oid in oids:
                        trust_oids.add(oid.decode('ascii'))

            cert = None

            # If the certificate is not under blanket trust, we have to
            # determine what purposes it is rejected for by diffing the
            # set of OIDs from the certificate with the OIDs that are
            # trusted.
            if not trust_all:
                cert = Certificate.load(data)
                if cert.extended_key_usage_value:
                    for cert_oid in cert.extended_key_usage_value:
                        oid = cert_oid.dotted
                        if oid not in trust_oids:
                            reject_oids.add(oid)

            if cert_callback and not callback_only_on_failure:
                if cert is None:
                    cert = Certificate.load(data)
                cert_callback(cert, None)

            certificates[digest] = (data, trust_oids, reject_oids)

    return certificates.values()


def _enumerate_store(name):
    """
    Enumerates the X.509 certificates of a system certificate store

    :param name:
        A unicode string of the store name

    :raises:
        OSError - when an error is returned by the OS crypto library

    :return:
        A generator of 3-element tuples:
         - 0: a pointer to the CERT_CONTEXT
         - 1: the CERT_CONTEXT
         - 2: a byte string of the DER-encoded certificate
    """

    store_handle = crypt32.CertOpenSystemStoreW(null(), name)
    handle_error(store_handle)

    try:
        context_pointer = null()
        while True:
            context_pointer = crypt32.CertEnumCertificatesInStore(store_handle, context_pointer)
            if is_null(context_pointer):
                break
            context = unwrap(context_pointer)

            if context.dwCertEncodingType != Crypt32Const.X509_ASN_ENCODING:
                continue

            data = bytes_from_buffer(context.pbCertEncoded, int(context.cbCertEncoded))
            yield (context_pointer, context, data)

    finally:
        result = crypt32.CertCloseStore(store_handle, 0)
        handle_error(result)


def _blob_bytes(blob):
    """
    :param blob:
        A CRYPTOAPI_BLOB struct object

    :return:
        A byte string of the data of the blob
    """

    return bytes_from_buffer(blob.pbData, int(blob.cbData))


def _convert_filetime_to_timestamp(filetime):
    """
    Windows returns times as 64-bit unsigned longs that are the number
    of hundreds of nanoseconds since Jan 1 1601. This converts it to
    a datetime object.

    :param filetime:
        A FILETIME struct object

    :return:
        An integer unix timestamp
    """

    hundreds_nano_seconds = struct.unpack(
        b'>Q',
        struct.pack(
            b'>LL',
            filetime.dwHighDateTime,
            filetime.dwLowDateTime
        )
    )[0]
    seconds_since_1601 = hundreds_nano_seconds / 10000000
    return seconds_since_1601 - 11644473600  # Seconds from Jan 1 1601 to Jan 1 1970

"""
Stand-ins for APIs which are not available on Python 3.8, because either the standard library
or the last release of a dependency supporting Python 3.8 is lacking them.
"""

from __future__ import annotations

import contextlib
import ipaddress
import sys
import typing

from .. import idna

T = typing.TypeVar("T")

if sys.version_info >= (3, 10):
    from contextlib import nullcontext
else:

    class nullcontext(contextlib.nullcontext, typing.Generic[T]):
        """A `nullcontext` with support for `async with`, as of Python 3.10."""

        enter_result: T

        async def __aenter__(self) -> T:
            return self.enter_result

        async def __aexit__(self, *excinfo: object) -> None:
            pass


if sys.version_info >= (3, 9):
    from ipaddress import IPv6Address, ip_address

    def idna_decode(host: str) -> str:
        return idna.decode(host, display=True)

else:

    class IPv6Address(ipaddress.IPv6Address):
        """An IPv6 address with support for zone identifiers, as of Python 3.9."""

        def __init__(self, address: str) -> None:
            address, separator, zone = address.partition("%")
            if separator and (not zone or "%" in zone):
                raise ipaddress.AddressValueError(f"Invalid IPv6 zone: {zone!r}")
            super().__init__(address)
            self._zone = separator + zone

        def __str__(self) -> str:
            return super().__str__() + self._zone

    def ip_address(address: str) -> ipaddress.IPv4Address | IPv6Address:
        try:
            return ipaddress.IPv4Address(address)
        except ipaddress.AddressValueError:
            return IPv6Address(address)

    def idna_decode(host: str) -> str:
        """Equivalent of `idna.decode(host, display=True)`, which requires `idna>=3.16`."""
        if len(host) > 254:
            raise idna.IDNAError("Domain too long")

        labels = host.split(".")
        trailing = [labels.pop()] if len(labels) > 1 and not labels[-1] else []
        return ".".join([_idna_decode_label(label) for label in labels] + trailing)

    def _idna_decode_label(label: str) -> str:
        try:
            return idna.decode(label)
        except idna.IDNAError:
            if label[:4].lower() == "xn--":
                return label.lower()
            raise


__all__ = ["IPv6Address", "idna_decode", "ip_address", "nullcontext"]

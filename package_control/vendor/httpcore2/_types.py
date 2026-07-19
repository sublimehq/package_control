"""
Type definitions for type checking purposes.
"""

from typing import Any, Mapping, MutableMapping, Sequence, Tuple, Type, Union

ByteOrStr = Union[bytes, str]
HeadersAsSequence = Sequence[Tuple[ByteOrStr, ByteOrStr]]
HeadersAsMapping = Mapping[ByteOrStr, ByteOrStr]
HeaderTypes = Union[HeadersAsSequence, HeadersAsMapping, None]

Extensions = MutableMapping[str, Any]

ExceptionMapping = Mapping[Type[Exception], Type[Exception]]

SOCKET_OPTION = Union[
    Tuple[int, int, int],
    Tuple[int, int, Union[bytes, bytearray]],
    Tuple[int, int, None, int],
]

"""Helpers shared by the model modules."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Literal

from aioubus._parse import (
    JsonObject,
    as_object,
)

_EMPTY: Mapping[str, Any] = MappingProxyType({})


type AddressFamily = Literal[4, 6]
IPV4: AddressFamily = 4
IPV6: AddressFamily = 6


# odhcpd encodes an infinite lease as (uint32_t)-1; blobmsg-json prints int32
# values signed, so it arrives as -1. Accept the unsigned form too.
_INFINITE_U32 = (-1, 0xFFFFFFFF)


def _frozen(obj: JsonObject) -> Mapping[str, Any]:
    return MappingProxyType(obj)


def _payload(payload: object, where: str) -> JsonObject:
    """Validate a top-level payload; ``None`` (no data) reads as empty."""
    return {} if payload is None else as_object(payload, where)

"""Session, board, network devices and UCI."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Self

from aioubus._parse import (
    as_list,
    as_object,
    get_int,
    get_str,
    normalize_mac,
    opt_bool,
    opt_int,
    opt_str,
    str_tuple,
)
from aioubus.exceptions import UbusNotFoundError, UbusResponseError

from ._base import _EMPTY, _frozen, _payload


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """Result of ``session.login``.

    The session token itself is deliberately not exposed.
    """

    timeout: int
    """Idle timeout in seconds; every authorized call resets it."""
    expires: int
    """Seconds until expiry at the time of login."""
    acls: Mapping[str, Mapping[str, tuple[str, ...]]]
    """Granted ACLs by scope (``ubus``, ``uci``, ``file``, ``access-group``)."""

    @classmethod
    def from_json(cls, data: object) -> Self:
        where = "session.login"
        data = _payload(data, where)
        acls: dict[str, Mapping[str, tuple[str, ...]]] = {}
        for scope, entries in as_object(data.get("acls", {}), f"{where}.acls").items():
            scope_obj = as_object(entries, f"{where}.acls.{scope}")
            acls[scope] = MappingProxyType(
                {name: str_tuple(scope_obj, name, f"{where}.acls.{scope}") for name in scope_obj}
            )
        return cls(
            timeout=get_int(data, "timeout", where),
            expires=get_int(data, "expires", where),
            acls=MappingProxyType(acls),
        )


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    """``release`` table of ``system board`` (from ``/usr/lib/os-release``)."""

    distribution: str | None
    version: str | None
    revision: str | None
    target: str | None
    description: str | None
    codename: str | None = None
    builddate: str | None = None
    firmware_url: str | None = None


@dataclass(frozen=True, slots=True)
class SystemBoard:
    """Result of procd's ``system board``: model and firmware version."""

    hostname: str | None
    model: str | None
    board_name: str | None
    kernel: str | None
    system: str | None
    rootfs_type: str | None
    release: ReleaseInfo
    raw: Mapping[str, Any] = field(default=_EMPTY, repr=False, compare=False)

    @classmethod
    def from_json(cls, payload: object) -> Self:
        where = "system.board"
        obj = _payload(payload, where)
        rel = as_object(obj.get("release", {}), f"{where}.release")
        rwhere = f"{where}.release"
        return cls(
            hostname=opt_str(obj, "hostname", where),
            model=opt_str(obj, "model", where),
            board_name=opt_str(obj, "board_name", where),
            kernel=opt_str(obj, "kernel", where),
            system=opt_str(obj, "system", where),
            rootfs_type=opt_str(obj, "rootfs_type", where),
            release=ReleaseInfo(
                distribution=opt_str(rel, "distribution", rwhere),
                version=opt_str(rel, "version", rwhere),
                revision=opt_str(rel, "revision", rwhere),
                target=opt_str(rel, "target", rwhere),
                description=opt_str(rel, "description", rwhere),
                codename=opt_str(rel, "codename", rwhere),
                builddate=opt_str(rel, "builddate", rwhere),
                firmware_url=opt_str(rel, "firmware_url", rwhere),
            ),
            raw=_frozen(obj),
        )


@dataclass(frozen=True, slots=True)
class BoardJson:
    """Result of ``luci-rpc getBoardJSON`` (the contents of ``/etc/board.json``).

    ``board.json`` describes hardware (model, default network layout, LEDs,
    switches); it does not contain the firmware version — use
    :meth:`UbusClient.get_system_board` for that.
    """

    model_id: str | None
    model_name: str | None
    raw: Mapping[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_json(cls, payload: object) -> Self:
        obj = _payload(payload, "getBoardJSON")
        model = as_object(obj.get("model", {}), "getBoardJSON.model")
        return cls(
            model_id=opt_str(model, "id", "getBoardJSON.model"),
            model_name=opt_str(model, "name", "getBoardJSON.model"),
            raw=_frozen(obj),
        )


@dataclass(frozen=True, slots=True)
class InterfaceAddress:
    address: str
    netmask: str | None
    broadcast: str | None = None
    remote: str | None = None


def _addresses(obj: Mapping[str, Any], key: str, where: str) -> tuple[InterfaceAddress, ...]:
    result = []
    for i, item in enumerate(as_list(obj.get(key, []), f"{where}.{key}")):
        entry = as_object(item, f"{where}.{key}[{i}]")
        result.append(
            InterfaceAddress(
                address=get_str(entry, "address", where),
                netmask=opt_str(entry, "netmask", where),
                broadcast=opt_str(entry, "broadcast", where),
                remote=opt_str(entry, "remote", where),
            )
        )
    return tuple(result)


@dataclass(frozen=True, slots=True)
class NetworkDevice:
    """One entry of ``luci-rpc getNetworkDevices``."""

    name: str
    mac: str | None
    up: bool | None
    wireless: bool | None
    bridge: bool
    devtype: str | None
    mtu: int | None
    master: str | None
    ports: tuple[str, ...]
    ipv4_addresses: tuple[InterfaceAddress, ...]
    ipv6_addresses: tuple[InterfaceAddress, ...]
    carrier: bool | None
    speed: int | None
    """Link speed in Mbit/s, if known."""
    stats: Mapping[str, int]
    raw: Mapping[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_json(cls, name: str, data: object) -> Self:
        where = f"getNetworkDevices[{name}]"
        obj = as_object(data, where)
        link = as_object(obj.get("link", {}), f"{where}.link")
        stats = as_object(obj.get("stats", {}), f"{where}.stats")
        mac = opt_str(obj, "mac", where)
        try:
            norm_mac = normalize_mac(mac) if mac is not None else None
        except ValueError:
            # Non-Ethernet link layers (tunnels, loopback) report other formats.
            norm_mac = None
        return cls(
            name=opt_str(obj, "name", where) or name,
            mac=norm_mac,
            up=opt_bool(obj, "up", where),
            wireless=opt_bool(obj, "wireless", where),
            bridge=opt_bool(obj, "bridge", where) or False,
            devtype=opt_str(obj, "devtype", where),
            mtu=opt_int(obj, "mtu", where),
            master=opt_str(obj, "master", where),
            ports=str_tuple(obj, "ports", where),
            ipv4_addresses=_addresses(obj, "ipaddrs", where),
            ipv6_addresses=_addresses(obj, "ip6addrs", where),
            carrier=opt_bool(link, "carrier", f"{where}.link"),
            speed=opt_int(link, "speed", f"{where}.link"),
            stats=MappingProxyType(
                {k: v for k in stats if (v := opt_int(stats, k, f"{where}.stats")) is not None}
            ),
            raw=_frozen(obj),
        )


type UciValue = str | tuple[str, ...]


def _uci_value(value: object, where: str) -> UciValue:
    if isinstance(value, str):
        return value
    items = as_list(value, where)
    if not all(isinstance(item, str) for item in items):
        raise UbusResponseError(f"{where}: expected string or array of strings")
    return tuple(items)


@dataclass(frozen=True, slots=True)
class UciSection:
    """A UCI section from ``uci get``."""

    name: str
    type: str
    anonymous: bool
    index: int | None
    options: Mapping[str, UciValue]
    """Option values: ``str`` for options, ``tuple[str, ...]`` for lists."""

    @classmethod
    def from_json(cls, data: object, where: str) -> Self:
        obj = as_object(data, where)
        options = {
            key: _uci_value(value, f"{where}.{key}")
            for key, value in obj.items()
            if not key.startswith(".")
        }
        return cls(
            name=get_str(obj, ".name", where),
            type=get_str(obj, ".type", where),
            anonymous=opt_bool(obj, ".anonymous", where) or False,
            index=opt_int(obj, ".index", where),
            options=MappingProxyType(options),
        )


def parse_uci_value(payload: object, where: str) -> UciValue:
    # rpcd answers a missing section or option with status 0 and no payload.
    if payload is None:
        raise UbusNotFoundError(f"{where}: no such option")
    payload = _payload(payload, where)
    if "value" not in payload:
        raise UbusResponseError(f"{where}: missing 'value'")
    return _uci_value(payload["value"], f"{where}.value")


def parse_uci_section(payload: object, where: str) -> UciSection:
    if payload is None:
        raise UbusNotFoundError(f"{where}: no such section")
    payload = _payload(payload, where)
    if "values" not in payload:
        raise UbusResponseError(f"{where}: missing 'values'")
    return UciSection.from_json(payload["values"], f"{where}.values")


def parse_uci_config(payload: object, where: str) -> dict[str, UciSection]:
    """Parse a package dump into sections keyed by name, in file order."""
    values = as_object(_payload(payload, where).get("values", {}), f"{where}.values")
    sections = [
        UciSection.from_json(data, f"{where}.values[{name}]") for name, data in values.items()
    ]
    sections.sort(key=lambda s: s.index if s.index is not None else 0)
    return {section.name: section for section in sections}

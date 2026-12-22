"""Hosts the router knows: host hints and DHCP leases (luci-rpc, odhcpd, dnsmasq)."""

from dataclasses import dataclass
from typing import Self

from aioubus._parse import (
    as_list,
    as_object,
    get_str,
    normalize_mac,
    opt_bool,
    opt_int,
    opt_str,
    parse_mac,
    str_tuple,
)
from aioubus.exceptions import UbusResponseError

from ._base import _INFINITE_U32, IPV4, IPV6, AddressFamily, _payload


@dataclass(frozen=True, slots=True)
class HostHint:
    """One entry of ``luci-rpc getHostHints``.

    Host hints merge the kernel neighbour table, DHCP leases, ``/etc/ethers``,
    static leases from UCI, the router's own interfaces and reverse DNS.
    They do not distinguish wired from wireless hosts, and a present entry
    does not imply the host is currently online.
    """

    mac: str
    ipv4_addresses: tuple[str, ...]
    ipv6_addresses: tuple[str, ...]
    name: str | None
    """Hostname, or ``None`` when no source supplied one."""

    @classmethod
    def from_json(cls, mac: str, data: object) -> Self:
        where = f"getHostHints[{mac}]"
        obj = as_object(data, where)
        return cls(
            mac=parse_mac(mac, where),
            ipv4_addresses=str_tuple(obj, "ipaddrs", where),
            ipv6_addresses=str_tuple(obj, "ip6addrs", where),
            name=opt_str(obj, "name", where),
        )


def parse_host_hints(payload: object) -> dict[str, HostHint]:
    """Parse ``getHostHints`` into a dict keyed by normalized MAC."""
    hints = (
        HostHint.from_json(mac, data) for mac, data in _payload(payload, "getHostHints").items()
    )
    return {hint.mac: hint for hint in hints}


@dataclass(frozen=True, slots=True)
class DhcpLease:
    """One entry of ``luci-rpc getDHCPLeases`` (dnsmasq or odhcpd backed)."""

    family: AddressFamily
    ip_address: str
    mac: str | None
    hostname: str | None
    expires: int | None
    """Seconds remaining; 0 if already expired; ``None`` for infinite leases."""
    interface: str | None = None
    duid: str | None = None
    iaid: str | None = None
    ipv6_addresses: tuple[str, ...] = ()
    """For DHCPv6 leases: all assigned addresses/prefixes in CIDR form."""

    @classmethod
    def from_json(cls, data: object, family: AddressFamily, index: int) -> Self:
        where = f"getDHCPLeases.dhcp{'' if family == IPV4 else '6'}_leases[{index}]"
        obj = as_object(data, where)
        # rpcd-mod-luci emits ``"expires": false`` for infinite leases.
        raw_expires = obj.get("expires")
        expires = None if raw_expires is False else opt_int(obj, "expires", where)
        mac = opt_str(obj, "macaddr", where)
        return cls(
            family=family,
            ip_address=get_str(obj, "ipaddr" if family == IPV4 else "ip6addr", where),
            mac=parse_mac(mac, where) if mac is not None else None,
            hostname=opt_str(obj, "hostname", where),
            expires=expires,
            interface=opt_str(obj, "interface", where),
            duid=opt_str(obj, "duid", where),
            iaid=opt_str(obj, "iaid", where),
            ipv6_addresses=str_tuple(obj, "ip6addrs", where),
        )


def parse_dhcp_leases(payload: object) -> tuple[DhcpLease, ...]:
    """Parse ``getDHCPLeases``; IPv4 leases first, then IPv6."""
    payload = _payload(payload, "getDHCPLeases")
    leases: list[DhcpLease] = []
    sections: tuple[tuple[str, AddressFamily], ...] = (
        ("dhcp_leases", IPV4),
        ("dhcp6_leases", IPV6),
    )
    for key, family in sections:
        entries = as_list(payload.get(key, []), f"getDHCPLeases.{key}")
        leases.extend(DhcpLease.from_json(item, family, i) for i, item in enumerate(entries))
    return tuple(leases)


@dataclass(frozen=True, slots=True)
class OdhcpdLease:
    """One entry of odhcpd's ``dhcp ipv4leases``."""

    interface: str
    mac: str
    ip_address: str
    hostname: str | None
    """``None`` when odhcpd reported an empty hostname."""
    valid: int | None
    """Seconds remaining; ``None`` for infinite leases."""
    flags: frozenset[str]
    """e.g. ``bound``, ``static``, ``broken-hostname``."""
    accept_reconfigure: bool | None = None
    duid: str | None = None
    iaid: int | None = None

    @classmethod
    def from_json(cls, interface: str, data: object, index: int) -> Self:
        where = f"ipv4leases.device[{interface}].leases[{index}]"
        obj = as_object(data, where)
        valid = opt_int(obj, "valid", where)
        accept = opt_bool(obj, "accept-reconf", where)
        if accept is None:
            # Name used by odhcpd releases before 2024.
            accept = opt_bool(obj, "accept-reconf-nonce", where)
        return cls(
            interface=interface,
            mac=parse_mac(obj.get("mac"), where),
            ip_address=get_str(obj, "address", where),
            hostname=opt_str(obj, "hostname", where) or None,
            valid=None if valid in _INFINITE_U32 else valid,
            flags=frozenset(str_tuple(obj, "flags", where)),
            accept_reconfigure=accept,
            duid=opt_str(obj, "duid", where),
            iaid=opt_int(obj, "iaid", where),
        )


def parse_odhcpd_leases(payload: object) -> tuple[OdhcpdLease, ...]:
    """Parse odhcpd's ``dhcp ipv4leases``."""
    devices = as_object(_payload(payload, "ipv4leases").get("device", {}), "ipv4leases.device")
    leases: list[OdhcpdLease] = []
    for interface, device in devices.items():
        dev = as_object(device, f"ipv4leases.device[{interface}]")
        entries = as_list(dev.get("leases", []), f"ipv4leases.device[{interface}].leases")
        leases.extend(OdhcpdLease.from_json(interface, item, i) for i, item in enumerate(entries))
    return tuple(leases)


@dataclass(frozen=True, slots=True)
class DnsmasqLease:
    """One IPv4 line of a dnsmasq lease file (read via ``file.read``)."""

    expires_at: int | None
    """Absolute expiry as a Unix timestamp; ``None`` for infinite leases."""
    mac: str | None
    """``None`` if the hardware address is not a 48-bit MAC."""
    hwaddr: str
    """Hardware address exactly as written by dnsmasq."""
    ip_address: str
    hostname: str | None
    client_id: str | None


_DNSMASQ_MIN_FIELDS = 4
_DNSMASQ_CLIENT_ID = 4


def parse_dnsmasq_leases(text: str) -> tuple[DnsmasqLease, ...]:
    """Parse the IPv4 entries of a dnsmasq lease file.

    Format per line: ``<expiry> <hwaddr> <ip> <hostname|*> <client-id|*>``.
    IPv6 entries (after the ``duid`` line) are skipped. Malformed lines raise
    :class:`UbusResponseError`.
    """
    leases: list[DnsmasqLease] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        fields = line.split()
        if not fields:
            continue
        if fields[0] == "duid":
            break
        if len(fields) < _DNSMASQ_MIN_FIELDS:
            raise UbusResponseError(f"dnsmasq lease line {lineno}: expected at least 4 fields")
        try:
            expiry = int(fields[0])
        except ValueError:
            raise UbusResponseError(f"dnsmasq lease line {lineno}: invalid expiry") from None
        try:
            mac: str | None = normalize_mac(fields[1])
        except ValueError:
            mac = None
        client_id = fields[_DNSMASQ_CLIENT_ID] if len(fields) > _DNSMASQ_CLIENT_ID else "*"
        leases.append(
            DnsmasqLease(
                expires_at=expiry or None,
                mac=mac,
                hwaddr=fields[1],
                ip_address=fields[2],
                hostname=None if fields[3] == "*" else fields[3],
                client_id=None if client_id == "*" else client_id,
            )
        )
    return tuple(leases)

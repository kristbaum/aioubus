"""LAN-side command output: ``file exec`` results, the neighbour table, arp-scan."""

import ipaddress
import itertools
import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Self

from aioubus._parse import (
    get_int,
    normalize_mac,
    opt_str,
)

from ._base import IPV4, IPV6, AddressFamily, _payload


@dataclass(frozen=True, slots=True)
class ExecResult:
    """Result of rpcd's ``file exec``."""

    code: int
    """Exit code of the command."""
    stdout: str
    stderr: str

    @classmethod
    def from_json(cls, payload: object, where: str) -> Self:
        obj = _payload(payload, where)
        return cls(
            code=get_int(obj, "code", where),
            stdout=opt_str(obj, "stdout", where) or "",
            stderr=opt_str(obj, "stderr", where) or "",
        )


@dataclass(frozen=True, slots=True)
class Neighbor:
    """One entry of the kernel's IPv4 (ARP) or IPv6 (NDP) neighbour table."""

    ip_address: str
    device: str | None
    mac: str | None
    """``None`` for entries without a link-layer address (``FAILED``, ``INCOMPLETE``)."""
    state: str | None
    """NUD state as printed by ``ip``: ``REACHABLE``, ``STALE``, ``DELAY``,
    ``PROBE``, ``FAILED``, ``INCOMPLETE``, ``PERMANENT``, ``NOARP``, …"""

    @property
    def reachable(self) -> bool:
        """Whether the kernel confirmed the neighbour recently (``REACHABLE``)."""
        return self.state == "REACHABLE"


_STATE_RE = re.compile(r"[A-Z_]+")


def parse_ip_neighbors(text: str, family: AddressFamily = IPV4) -> tuple[Neighbor, ...]:
    """Parse the output of ``ip -4 neigh show`` (busybox or iproute2).

    For ``ip -6 neigh show``, pass ``family=IPV6``.

    Lines look like ``<ip> dev <dev> lladdr <mac> [router] [used …] <STATE>``.
    Spacing varies between implementations, so the line is tokenized; lines
    that do not start with an address of ``family`` are skipped.
    """
    address = ipaddress.IPv4Address if family == IPV4 else ipaddress.IPv6Address
    neighbors: list[Neighbor] = []
    for line in text.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        try:
            ip = str(address(tokens[0]))
        except ValueError:
            continue
        device = mac = state = None
        for key, value in itertools.pairwise(tokens[1:]):
            if key == "dev":
                device = value
            elif key == "lladdr":
                try:
                    mac = normalize_mac(value)
                except ValueError:
                    mac = None
        if len(tokens) > 1 and _STATE_RE.fullmatch(tokens[-1]):
            state = tokens[-1]
        neighbors.append(Neighbor(ip_address=ip, device=device, mac=mac, state=state))
    return tuple(neighbors)


_ARP_SCAN_LINE_RE = re.compile(
    r"(\d{1,3}(?:\.\d{1,3}){3})\t([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})(?:\s|$)"
)


def parse_arp_scan(text: str) -> dict[str, str]:
    """Parse ``arp-scan -q -x`` output into ``{mac: ip}``.

    Only ``<ip><TAB><mac>`` lines are used; the first reply per MAC wins, so
    duplicate replies are ignored.
    """
    replies: dict[str, str] = {}
    for line in text.splitlines():
        match = _ARP_SCAN_LINE_RE.match(line)
        if match is None:
            continue
        try:
            ip = str(ipaddress.IPv4Address(match[1]))
        except ValueError:
            continue
        replies.setdefault(normalize_mac(match[2]), ip)
    return replies


def parse_ping_scan(text: str, targets: Collection[str]) -> dict[str, str]:
    """Parse the ``aioubus-ping6`` wrapper's output into ``{mac: ip}``.

    ``reply <ip>`` lines name the targets that answered; the neighbour table
    after them has the MACs. A target that is ``REACHABLE`` there answered
    the router's neighbour solicitation and counts too, even if it drops
    pings. The first address per MAC wins.
    """
    answered = {
        str(ip)
        for line in text.splitlines()
        if line.startswith("reply ") and (ip := _ipv6(line.removeprefix("reply "))) is not None
    }
    replies: dict[str, str] = {}
    for neighbor in parse_ip_neighbors(text, IPV6):
        if (
            neighbor.mac is not None
            and neighbor.ip_address in targets
            and (neighbor.ip_address in answered or neighbor.reachable)
        ):
            replies.setdefault(neighbor.mac, neighbor.ip_address)
    return replies


def _ipv6(value: str) -> ipaddress.IPv6Address | None:
    try:
        return ipaddress.IPv6Address(value.strip())
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class LanInterface:
    """A LAN-side network device of the router with its subnets."""

    device: str
    """Kernel device name, e.g. ``br-lan`` or ``eth0.10``."""
    addresses: tuple[ipaddress.IPv4Interface, ...]
    """The router's IPv4 addresses on this device, with prefix length."""
    ipv6_addresses: tuple[ipaddress.IPv6Interface, ...] = ()
    """The router's IPv6 addresses on this device, link-local ones left out."""

    def contains(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        """Whether ``ip`` is a host address in one of this device's subnets."""
        if isinstance(ip, ipaddress.IPv6Address):
            return any(ip in iface.network for iface in self.ipv6_addresses)
        return any(
            ip in iface.network
            and ip not in {iface.network.network_address, iface.network.broadcast_address}
            for iface in self.addresses
        )

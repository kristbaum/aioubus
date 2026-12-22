"""LAN-side command output: ``file exec`` results, the neighbour table, arp-scan."""

import ipaddress
import itertools
import re
from dataclasses import dataclass
from typing import Self

from aioubus._parse import (
    get_int,
    normalize_mac,
    opt_str,
)

from ._base import _payload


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
    """One entry of the kernel's IPv4 neighbour (ARP) table."""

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


def parse_ip_neighbors(text: str) -> tuple[Neighbor, ...]:
    """Parse the output of ``ip -4 neigh show`` (busybox or iproute2).

    Lines look like ``<ip> dev <dev> lladdr <mac> [router] [used …] <STATE>``.
    Spacing varies between implementations, so the line is tokenized; lines
    that do not start with an IPv4 address are skipped.
    """
    neighbors: list[Neighbor] = []
    for line in text.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        try:
            ip = str(ipaddress.IPv4Address(tokens[0]))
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


@dataclass(frozen=True, slots=True)
class LanInterface:
    """A LAN-side network device of the router with its IPv4 subnets."""

    device: str
    """Kernel device name, e.g. ``br-lan`` or ``eth0.10``."""
    addresses: tuple[ipaddress.IPv4Interface, ...]
    """The router's addresses on this device, with prefix length."""

    def contains(self, ip: ipaddress.IPv4Address) -> bool:
        """Whether ``ip`` is a host address in one of this device's subnets."""
        return any(
            ip in iface.network
            and ip not in {iface.network.network_address, iface.network.broadcast_address}
            for iface in self.addresses
        )

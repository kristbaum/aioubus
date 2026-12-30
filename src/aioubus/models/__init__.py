"""Typed models for ubus responses.

Each model is a frozen dataclass built by a ``from_json``-style parser that
validates shape and raises :class:`UbusResponseError` on mismatch. MAC
addresses are normalized with :func:`normalize_mac` (lowercase, colon
separated). Models whose upstream schema is open-ended or could not be
verified against a live device also carry the untouched payload as ``raw``.
"""

from ._base import IPV4, IPV6, AddressFamily
from .hosts import (
    DhcpLease,
    DnsmasqLease,
    HostHint,
    OdhcpdLease,
    parse_dhcp_leases,
    parse_dnsmasq_leases,
    parse_host_hints,
    parse_odhcpd_leases,
)
from .lan import (
    ExecResult,
    LanInterface,
    Neighbor,
    parse_arp_scan,
    parse_ip_neighbors,
    parse_ping_scan,
)
from .presence import (
    Capabilities,
    CapabilityReason,
    Presence,
    PresenceInput,
    PresenceSource,
    PresentClient,
    SourceStatus,
)
from .system import (
    BoardJson,
    InterfaceAddress,
    NetworkDevice,
    ReleaseInfo,
    SessionInfo,
    SystemBoard,
    UciSection,
    UciValue,
    parse_uci_config,
    parse_uci_section,
    parse_uci_value,
)
from .wifi import (
    HostapdClient,
    HostapdClients,
    WifiStation,
    WirelessInterface,
    WirelessRadio,
    parse_iwinfo_assoclist,
)

__all__ = [
    "IPV4",
    "IPV6",
    "AddressFamily",
    "BoardJson",
    "Capabilities",
    "CapabilityReason",
    "DhcpLease",
    "DnsmasqLease",
    "ExecResult",
    "HostHint",
    "HostapdClient",
    "HostapdClients",
    "InterfaceAddress",
    "LanInterface",
    "Neighbor",
    "NetworkDevice",
    "OdhcpdLease",
    "Presence",
    "PresenceInput",
    "PresenceSource",
    "PresentClient",
    "ReleaseInfo",
    "SessionInfo",
    "SourceStatus",
    "SystemBoard",
    "UciSection",
    "UciValue",
    "WifiStation",
    "WirelessInterface",
    "WirelessRadio",
    "parse_arp_scan",
    "parse_dhcp_leases",
    "parse_dnsmasq_leases",
    "parse_host_hints",
    "parse_ip_neighbors",
    "parse_iwinfo_assoclist",
    "parse_odhcpd_leases",
    "parse_ping_scan",
    "parse_uci_config",
    "parse_uci_section",
    "parse_uci_value",
]

"""Results of :meth:`UbusClient.get_presence` and :meth:`UbusClient.check_capabilities`."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType


class PresenceSource(StrEnum):
    """How :meth:`UbusClient.get_presence` can observe a client."""

    WIFI = "wifi"
    """Authorized on one of the router's own AP interfaces."""
    NEIGHBOR = "neighbor"
    """``REACHABLE`` in the kernel's IPv4 or IPv6 neighbour table."""
    ARP = "arp"
    """Replied to this call's ``arp-scan``."""
    PING = "ping"
    """Replied to this call's IPv6 ping. Only clients without a known IPv4
    address on the LAN are pinged; the others are ARP-scanned."""


class PresenceInput(StrEnum):
    """Data :meth:`UbusClient.get_presence` needs besides the sources."""

    HOST_HINTS = "host_hints"
    """``luci-rpc getHostHints``: scan targets and names."""
    DHCP_LEASES = "dhcp_leases"
    """``luci-rpc getDHCPLeases``: scan targets and names."""
    NETWORK_DEVICES = "network_devices"
    """``luci-rpc getNetworkDevices``: the LAN devices and the router's own
    addresses. Required by ``arp`` and ``neighbor``."""
    WAN_CONFIG = "wan_config"
    """UCI ``network``/``firewall`` or ``board.json``: which devices are WAN."""


class CapabilityReason(StrEnum):
    """Why a source or input is (not) usable.

    The values are stable, so that applications can translate them.
    """

    OK = "ok"
    NOT_APPLICABLE = "not_applicable"
    """Nothing to read, e.g. no enabled AP interface for ``wifi`` or no
    IPv6-only client for ``ping``. Not an error."""
    ACL_DENIED = "acl_denied"
    """The session's ACL does not grant a call the source needs."""
    NOT_INSTALLED = "not_installed"
    """A package is missing; see :attr:`SourceStatus.package`."""
    MISSING_DEPENDENCY = "missing_dependency"
    """Usable itself, but an input it needs is not; see :attr:`SourceStatus.missing`."""
    NO_TARGETS = "no_targets"
    """``arp`` only: arp-scan works, but no address was known to scan."""
    ERROR = "error"
    """The router answered with an error or a malformed payload."""


@dataclass(frozen=True, slots=True)
class SourceStatus:
    """State of one presence source or input."""

    reason: CapabilityReason
    package: str | None = None
    """OpenWrt package to install, for :attr:`CapabilityReason.NOT_INSTALLED`."""
    missing: frozenset[PresenceInput] = frozenset()
    """Inputs that are not usable, for :attr:`CapabilityReason.MISSING_DEPENDENCY`
    and :attr:`CapabilityReason.NO_TARGETS`."""

    @property
    def usable(self) -> bool:
        """``ok``, or ``no_targets`` (the source works, there was just nothing to do)."""
        return self.reason in {CapabilityReason.OK, CapabilityReason.NO_TARGETS}


@dataclass(frozen=True, slots=True)
class Capabilities:
    """Which presence sources and inputs work with this router and account."""

    sources: Mapping[PresenceSource, SourceStatus] = field(
        default_factory=lambda: MappingProxyType({})
    )
    """Status per requested source."""
    inputs: Mapping[PresenceInput, SourceStatus] = field(
        default_factory=lambda: MappingProxyType({})
    )
    """Status per input that was needed."""


@dataclass(frozen=True, slots=True)
class PresentClient:
    """A client the router observed as present during one :meth:`get_presence` call."""

    mac: str
    """Normalized lowercase MAC address."""
    ip_address: str | None
    """IPv4 address, if known, else an IPv6 address."""
    sources: frozenset[str]
    """Subset of ``{"wifi", "arp", "neighbor", "ping"}``."""
    interface: str | None
    """AP interface for Wi-Fi clients, LAN device otherwise."""
    hostname: str | None = None
    """Name from the DHCP lease (as the client sent it, e.g. ``nas``), else
    from host hints (static leases, ``/etc/hosts``, reverse DNS, e.g.
    ``homeserver.lan``); ``None`` if neither knows one."""


@dataclass(frozen=True, slots=True)
class Presence:
    """Result of :meth:`UbusClient.get_presence`; derived from one call only."""

    clients: Mapping[str, PresentClient]
    """Present clients keyed by MAC."""
    wifi_available: bool
    """At least one local AP interface could be read."""
    arp_scan_available: bool
    """``arp-scan`` is installed and permitted by the ACL."""
    status: Capabilities = field(default_factory=Capabilities)
    """Why each requested source did or did not contribute."""

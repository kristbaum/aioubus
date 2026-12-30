"""One presence observation: what get_presence() and check_capabilities() read.

:class:`Observation` asks the router for each source once, skipping calls the
session's ACL denies (:class:`Probe`), and combines the answers with the pure
helpers in :mod:`aioubus._presence`. Nothing is kept between observations.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from . import _presence
from ._acl import SessionAcl
from .const import DNSMASQ_LEASEFILE, HOSTAPD_PREFIX, PING_WRAPPER, UbusStatus
from .exceptions import (
    UbusArpScanUnavailableError,
    UbusAuthenticationError,
    UbusConnectionError,
    UbusError,
    UbusNotFoundError,
    UbusPermissionError,
    UbusResponseError,
)
from .models import (
    Capabilities,
    CapabilityReason,
    DnsmasqLease,
    Neighbor,
    OdhcpdLease,
    Presence,
    PresenceInput,
    PresenceSource,
    SourceStatus,
)

if TYPE_CHECKING:
    from .client import UbusClient

# Same logger as the client: users filter on "aioubus.client".
_LOGGER = logging.getLogger("aioubus.client")

# Errors get_presence() never swallows: the router could not be asked at all.
_FATAL_ERRORS = (UbusAuthenticationError, UbusConnectionError)


async def optional[T](what: str, awaitable: Awaitable[T]) -> T | None:
    """Await an optional data source; ``None`` if the router cannot supply it."""
    try:
        return await awaitable
    except _FATAL_ERRORS:
        raise
    except UbusResponseError as err:
        _LOGGER.warning("ignoring malformed %s: %s", what, err)
    except UbusError as err:
        _LOGGER.debug("%s unavailable: %s", what, err)
    return None


_OK = SourceStatus(CapabilityReason.OK)
# arp-scan itself ran: the source works even if there was nothing to scan.
_ARP_SCAN_WORKS = frozenset(
    {CapabilityReason.OK, CapabilityReason.NO_TARGETS, CapabilityReason.MISSING_DEPENDENCY}
)
# OpenWrt package behind a ubus object, for CapabilityReason.NOT_INSTALLED.
_PACKAGES = {
    "luci-rpc": "rpcd-mod-luci",
    "iwinfo": "rpcd-mod-iwinfo",
    "file": "rpcd-mod-file",
    "dhcp": "odhcpd",
}


def _status_for(err: UbusError, obj: str) -> SourceStatus:
    """Classify why an optional call failed."""
    if isinstance(err, UbusArpScanUnavailableError):
        return SourceStatus(CapabilityReason.NOT_INSTALLED, package="arp-scan")
    if isinstance(err, UbusPermissionError):
        return SourceStatus(CapabilityReason.ACL_DENIED)
    if isinstance(err, UbusNotFoundError):
        return SourceStatus(CapabilityReason.NOT_INSTALLED, package=_PACKAGES.get(obj))
    return SourceStatus(CapabilityReason.ERROR)


class Probe:
    """One get_presence()/check_capabilities() run: ACL checks and outcomes."""

    def __init__(self, acl: SessionAcl | None, objects: frozenset[str] | None = None) -> None:
        self._acl = acl
        self._objects = objects
        self.denied_any = False

    def grants(self, obj: str, procedure: str) -> bool:
        """Whether the ACL grants ``obj.procedure``; a "no" is not a denial."""
        return self._acl is None or self._acl.allows(obj, procedure)

    def allows(self, obj: str, procedure: str) -> bool:
        if self.grants(obj, procedure):
            return True
        self.denied_any = True
        return False

    def denied(self, obj: str) -> SourceStatus:
        """Status for a call the ACL denies; ``not_installed`` if ``list`` lacks the object."""
        if self._objects is not None and obj not in self._objects:
            return SourceStatus(CapabilityReason.NOT_INSTALLED, package=_PACKAGES.get(obj))
        return SourceStatus(CapabilityReason.ACL_DENIED)

    async def attempt[T](
        self, what: str, obj: str, procedure: str, fetch: Callable[[], Awaitable[T]]
    ) -> tuple[T | None, SourceStatus]:
        """Fetch an optional source; skip it if the ACL denies ``obj.procedure``."""
        if not self.allows(obj, procedure):
            _LOGGER.debug("%s skipped: %s.%s is not in the session's ACL", what, obj, procedure)
            return None, self.denied(obj)
        try:
            return await fetch(), _OK
        except _FATAL_ERRORS:
            raise
        except UbusResponseError as err:
            _LOGGER.warning("ignoring malformed %s: %s", what, err)
            return None, SourceStatus(CapabilityReason.ERROR)
        except UbusError as err:
            _LOGGER.debug("%s unavailable: %s", what, err)
            return None, _status_for(err, obj)


_NOT_REQUESTED = SourceStatus(CapabilityReason.NOT_APPLICABLE)


async def _skipped() -> tuple[None, SourceStatus]:
    return None, _NOT_REQUESTED


async def _no_wifi() -> tuple[dict[str, str], SourceStatus]:
    return {}, _NOT_REQUESTED


async def _no_wan() -> tuple[frozenset[str], SourceStatus]:
    return frozenset(), _NOT_REQUESTED


class Observation:
    """One get_presence() or check_capabilities() run against ``client``."""

    def __init__(self, client: UbusClient, probe: Probe) -> None:
        self.client = client
        self.probe = probe

    async def wan(self) -> tuple[frozenset[str], SourceStatus]:
        wan = set(_presence.DEFAULT_WAN_INTERFACES)
        zones, _ = await self.probe.attempt(
            "firewall zones",
            "uci",
            "get",
            lambda: self.client.uci_get_config("firewall", section_type="zone"),
        )
        if zones:
            wan |= _presence.wan_interfaces_from_zones(zones)
        interfaces, _ = await self.probe.attempt(
            "network interfaces",
            "uci",
            "get",
            lambda: self.client.uci_get_config("network", section_type="interface"),
        )
        if interfaces is not None:
            return _presence.wan_devices_from_uci(interfaces, wan), _OK
        board, status = await self.probe.attempt(
            "board.json", "luci-rpc", "getBoardJSON", self.client.get_board_json
        )
        if board is not None:
            return _presence.wan_devices_from_board(board), _OK
        return frozenset(), status

    async def stations(self, interface: str) -> tuple[frozenset[str] | None, SourceStatus | None]:
        """MACs authorized on ``interface``: ``iwinfo``, else ``hostapd``.

        ``(None, None)`` for a hostapd object that is not Wi-Fi (wired 802.1X).
        """
        stations, iwinfo_status = await self.probe.attempt(
            f"iwinfo assoclist {interface}",
            "iwinfo",
            "assoclist",
            lambda: self.client.get_iwinfo_assoclist(interface),
        )
        if stations is not None:
            return frozenset(s.mac for s in stations if s.authorized), None
        result, _ = await self.probe.attempt(
            f"hostapd {interface}",
            f"{HOSTAPD_PREFIX}{interface}",
            "get_clients",
            lambda: self.client.get_hostapd_clients(interface),
        )
        if result is None:
            # iwinfo is what the documented ACL grants, so its reason is the
            # one to act on (install rpcd-mod-iwinfo, or extend the ACL).
            return None, iwinfo_status
        if result.frequency is None:
            return None, None
        return frozenset(mac for mac, c in result.clients.items() if c.authorized), None

    async def wifi(self) -> tuple[dict[str, str], SourceStatus]:
        """Return the authorized stations (MAC → AP interface) and the ``wifi`` status."""
        ap_interfaces = None
        # The documented ACL leaves getWirelessDevices out on purpose (it
        # returns the Wi-Fi keys): the hostapd objects below replace it, so
        # its absence is no denial worth a re-login.
        if self.probe.grants("luci-rpc", "getWirelessDevices"):
            ap_interfaces, _ = await self.probe.attempt(
                "wireless devices",
                "luci-rpc",
                "getWirelessDevices",
                self.client.list_wifi_ap_interfaces,
            )
        if ap_interfaces is not None:
            interfaces = ap_interfaces
        else:
            # No luci-rpc, or not granted: every AP has a hostapd object
            # (``list`` needs no ACL); wired 802.1X ones drop out later.
            interfaces = (
                await optional("hostapd objects", self.client.list_hostapd_interfaces()) or ()
            )
        results = await asyncio.gather(*(self.stations(i) for i in interfaces))
        wifi: dict[str, str] = {}
        readable = False
        failures: list[SourceStatus] = []
        for interface, (macs, status) in zip(interfaces, results, strict=True):
            if macs is None:
                if status is not None:
                    failures.append(status)
                continue
            readable = True
            for mac in macs:
                wifi.setdefault(mac, interface)
        if readable:
            return wifi, _OK
        if not failures:
            # No AP interface, or only wired 802.1X authenticators.
            return wifi, SourceStatus(CapabilityReason.NOT_APPLICABLE)
        denied = [s for s in failures if s.reason is CapabilityReason.ACL_DENIED]
        return wifi, (denied or failures)[0]

    async def arp(
        self,
        targets: Mapping[str, tuple[str, ...]],
        *,
        scan: bool,
        devices_known: bool,
        target_gaps: frozenset[PresenceInput],
    ) -> tuple[dict[str, dict[str, str]], SourceStatus]:
        if not self.probe.allows("file", "exec"):
            return {}, self.probe.denied("file")
        try:
            arp = await self.scan(targets if scan else {})
        except _FATAL_ERRORS:
            raise
        except UbusError as err:
            _LOGGER.debug("arp-scan unavailable: %s", err)
            return {}, _status_for(err, "file")
        if not devices_known:
            missing = frozenset({PresenceInput.NETWORK_DEVICES})
            return arp, SourceStatus(CapabilityReason.MISSING_DEPENDENCY, missing=missing)
        if not targets:
            return arp, SourceStatus(CapabilityReason.NO_TARGETS, missing=target_gaps)
        return arp, _OK

    async def scan(self, targets: Mapping[str, tuple[str, ...]]) -> dict[str, dict[str, str]]:
        """ARP-scan each LAN device; ``{}`` per device on failure.

        Raises :class:`UbusArpScanUnavailableError`/:class:`UbusPermissionError`
        if arp-scan cannot run at all.
        """
        replies: dict[str, dict[str, str]] = {}
        if not targets:
            # Nothing to probe: still find out whether arp-scan is usable.
            await self.client._exec_arp_scan(["--version"])  # noqa: SLF001
            return replies
        for device, ips in targets.items():
            try:
                replies[device] = await self.client.arp_scan(device, ips)
            except (*_FATAL_ERRORS, UbusArpScanUnavailableError, UbusPermissionError):
                raise
            except UbusError as err:
                _LOGGER.debug("arp-scan on %s failed: %s", device, err)
        return replies

    async def ping(
        self, targets: Mapping[str, tuple[str, ...]], *, scan: bool, devices_known: bool
    ) -> tuple[dict[str, dict[str, str]], SourceStatus]:
        """Ping IPv6-only clients; ``scan=False`` only checks that the wrapper runs."""
        if not self.probe.allows("file", "exec"):
            return {}, self.probe.denied("file")
        if scan and not targets:
            # The usual case: every known client has IPv4. Costs no request.
            return {}, _NOT_REQUESTED
        replies: dict[str, dict[str, str]] = {}
        try:
            if not scan:
                await self.client._exec_checked(PING_WRAPPER, ["--check"])  # noqa: SLF001
            else:
                for device, ips in targets.items():
                    replies[device] = await self.client.ping_scan(device, ips)
        except _FATAL_ERRORS:
            raise
        except UbusError as err:
            _LOGGER.debug("IPv6 ping unavailable: %s", err)
            if isinstance(err, UbusNotFoundError) and err.status == UbusStatus.NOT_FOUND:
                # The wrapper is missing, not rpcd-mod-file; no feed has it yet.
                return replies, SourceStatus(CapabilityReason.NOT_INSTALLED)
            return replies, _status_for(err, "file")
        if not devices_known:
            missing = frozenset({PresenceInput.NETWORK_DEVICES})
            return replies, SourceStatus(CapabilityReason.MISSING_DEPENDENCY, missing=missing)
        return replies, _OK

    async def neighbors(self, *, ipv6: bool) -> tuple[tuple[Neighbor, ...] | None, SourceStatus]:
        """Both neighbour tables; the status is the IPv4 one's.

        ACLs from before IPv6 support allow only the IPv4 command, which is
        no fault: rpcd answers the other one with status 6, without a re-login.
        """
        ipv4, status = await self.probe.attempt(
            "neighbour table", "file", "exec", self.client.get_ipv4_neighbors
        )
        if not ipv6 or not self.probe.grants("file", "exec"):
            return ipv4, status
        found = await optional("IPv6 neighbour table", self.client.get_ipv6_neighbors())
        if ipv4 is None and found is None:
            return None, status
        return (*(ipv4 or ()), *(found or ())), status

    async def lease_file_names(self) -> dict[str, str]:
        """Names from the lease file or odhcpd, for ACLs without ``luci-rpc``."""
        leases: list[DnsmasqLease | OdhcpdLease] = []
        if self.probe.allows("file", "read"):
            # Without `uci get`, read dnsmasq's default lease file directly.
            path = None if self.probe.allows("uci", "get") else DNSMASQ_LEASEFILE
            leases.extend(
                await optional("dnsmasq leases", self.client.get_dnsmasq_leases(path)) or ()
            )
        if not leases:
            odhcpd, _ = await self.probe.attempt(
                "odhcpd leases", "dhcp", "ipv4leases", self.client.get_odhcpd_ipv4_leases
            )
            leases.extend(odhcpd or ())
        return _presence.hostnames({}, leases)

    async def presence(self, sources: frozenset[PresenceSource], *, scan: bool) -> Presence:
        """Observe ``sources`` once; ``scan=False`` only checks that arp-scan runs."""
        want_wifi = PresenceSource.WIFI in sources
        want_lan = bool(sources - {PresenceSource.WIFI})
        want_ipv6 = bool(sources & {PresenceSource.NEIGHBOR, PresenceSource.PING})
        try:
            async with asyncio.TaskGroup() as tg:
                wifi_t = tg.create_task(self.wifi() if want_wifi else _no_wifi())
                devices_t = tg.create_task(
                    self.probe.attempt(
                        "network devices",
                        "luci-rpc",
                        "getNetworkDevices",
                        self.client.get_network_devices,
                    )
                    if want_lan
                    else _skipped()
                )
                wan_t = tg.create_task(self.wan() if want_lan else _no_wan())
                hints_t = tg.create_task(
                    self.probe.attempt(
                        "host hints", "luci-rpc", "getHostHints", self.client.get_host_hints
                    )
                )
                leases_t = tg.create_task(
                    self.probe.attempt(
                        "DHCP leases",
                        "luci-rpc",
                        "getDHCPLeases",
                        lambda: self.client.get_dhcp_leases(0),
                    )
                )
                neigh_t = tg.create_task(self.neighbors(ipv6=want_ipv6) if want_lan else _skipped())
        except ExceptionGroup as group:
            raise group.exceptions[0] from None

        hints, hints_status = hints_t.result()
        leases, leases_status = leases_t.result()
        if hints is None and leases is None:
            names = await self.lease_file_names()
        else:
            names = _presence.hostnames(hints or {}, leases or ())
        hints = hints or {}
        leases = leases or ()
        devices, devices_status = devices_t.result()
        wan_devices, wan_status = wan_t.result()
        neighbors, neigh_status = neigh_t.result()
        neighbors = neighbors or ()
        wifi, wifi_status = wifi_t.result()

        lan = _presence.lan_interfaces(devices or {}, wan_devices, wan_known=wan_status.usable)
        own_ips, own_macs = _presence.own_addresses(devices or {})
        statuses: dict[PresenceSource, SourceStatus] = {}
        inputs: dict[PresenceInput, SourceStatus] = {
            PresenceInput.HOST_HINTS: hints_status,
            PresenceInput.DHCP_LEASES: leases_status,
        }
        if want_lan:
            inputs[PresenceInput.NETWORK_DEVICES] = devices_status
            inputs[PresenceInput.WAN_CONFIG] = wan_status
        if want_wifi:
            statuses[PresenceSource.WIFI] = wifi_status

        arp: dict[str, dict[str, str]] = {}
        ping: dict[str, dict[str, str]] = {}
        candidates = _presence.ip_to_macs(hints, leases, neighbors)
        if PresenceSource.PING in sources:
            has_ipv4 = {
                mac
                for ip, macs in candidates.items()
                if any(iface.contains(ip) for iface in lan)
                for mac in macs
            }
            ping, statuses[PresenceSource.PING] = await self.ping(
                _presence.ping_targets(
                    lan, hints, neighbors, own_macs | frozenset(wifi) | has_ipv4
                ),
                scan=scan,
                devices_known=devices is not None,
            )
        if PresenceSource.ARP in sources:
            targets = _presence.scan_targets(
                lan,
                candidates,
                own_ips,
                own_macs | frozenset(wifi),
            )
            arp, statuses[PresenceSource.ARP] = await self.arp(
                targets,
                scan=scan,
                devices_known=devices is not None,
                target_gaps=frozenset(k for k, st in inputs.items() if not st.usable)
                & {PresenceInput.HOST_HINTS, PresenceInput.DHCP_LEASES},
            )
        if PresenceSource.NEIGHBOR in sources:
            if neigh_status.usable and devices is None:
                neigh_status = SourceStatus(
                    CapabilityReason.MISSING_DEPENDENCY,
                    missing=frozenset({PresenceInput.NETWORK_DEVICES}),
                )
            statuses[PresenceSource.NEIGHBOR] = neigh_status

        arp_status = statuses.get(PresenceSource.ARP)
        return Presence(
            clients=_presence.combine(
                wifi=wifi,
                arp=arp,
                neighbors=neighbors if PresenceSource.NEIGHBOR in sources else (),
                lan_devices=frozenset(iface.device for iface in lan),
                own_macs=own_macs,
                ips=_presence.known_ips(hints, leases, neighbors),
                names=names,
                ping=ping,
            ),
            wifi_available=wifi_status.reason is CapabilityReason.OK,
            arp_scan_available=arp_status is not None and arp_status.reason in _ARP_SCAN_WORKS,
            status=Capabilities(
                sources=MappingProxyType(statuses), inputs=MappingProxyType(inputs)
            ),
        )

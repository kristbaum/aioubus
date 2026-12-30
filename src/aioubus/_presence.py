"""Pure helpers for :meth:`UbusClient.get_presence`.

Everything here works on the results of a single ``get_presence()`` call.
Nothing is remembered between calls: presence is never computed from history.
"""

import ipaddress
from collections.abc import Iterable, Iterator, Mapping
from types import MappingProxyType

from .models import (
    IPV4,
    BoardJson,
    DhcpLease,
    DnsmasqLease,
    HostHint,
    LanInterface,
    Neighbor,
    NetworkDevice,
    OdhcpdLease,
    PresentClient,
    UciSection,
    WirelessRadio,
)

SOURCE_WIFI = "wifi"
SOURCE_ARP = "arp"
SOURCE_NEIGHBOR = "neighbor"
SOURCE_PING = "ping"

#: UCI interfaces that are always treated as WAN.
DEFAULT_WAN_INTERFACES = frozenset({"wan", "wan6"})

# Neighbour states without a usable link-layer address.
_UNRESOLVED = frozenset({"FAILED", "INCOMPLETE"})

# /31 and /32 are point-to-point links (PPP, tunnels): nothing to scan.
_MAX_SCAN_PREFIX = 30
_MAX_IPV6_PREFIX = 126
# A client collects privacy addresses; a few of them are enough.
_MAX_PINGS_PER_MAC = 4


def _ipv4(value: str) -> ipaddress.IPv4Address | None:
    try:
        return ipaddress.IPv4Address(value)
    except ValueError:
        return None


def _ipv6(value: str) -> ipaddress.IPv6Address | None:
    try:
        return ipaddress.IPv6Address(value)
    except ValueError:
        return None


def _ipv6_subnets(dev: NetworkDevice) -> tuple[ipaddress.IPv6Interface, ...]:
    """Return the device's IPv6 subnets, without link-local and point-to-point ones."""
    subnets: list[ipaddress.IPv6Interface] = []
    for addr in dev.ipv6_addresses:
        if (ip := _ipv6(addr.address)) is None or (mask := _ipv6(addr.netmask or "")) is None:
            continue
        prefix = int(mask).bit_count()
        if prefix > _MAX_IPV6_PREFIX or ip.is_link_local or ip.is_loopback:
            continue
        subnets.append(ipaddress.IPv6Interface(f"{ip}/{prefix}"))
    return tuple(subnets)


def _uci_words(value: str | tuple[str, ...] | None) -> tuple[str, ...]:
    """Split a UCI option into words; old configs use space-separated lists."""
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(value.split())
    return tuple(word for item in value for word in item.split())


def wan_interfaces_from_zones(zones: Mapping[str, UciSection]) -> frozenset[str]:
    """UCI interface names in the firewall zone named ``wan``."""
    names: set[str] = set()
    for zone in zones.values():
        if zone.options.get("name") == "wan":
            names.update(_uci_words(zone.options.get("network")))
    return frozenset(names)


def wan_devices_from_uci(
    interfaces: Mapping[str, UciSection], wan_interfaces: Iterable[str]
) -> frozenset[str]:
    """Kernel devices of the given UCI ``network`` interfaces.

    Includes the configured ``device`` (``ifname`` before OpenWrt 21.02),
    the interface name itself (WireGuard, GRE) and ``<proto>-<name>`` for
    protocols where netifd creates its own device (``pppoe-wan``).
    """
    devices: set[str] = set()
    for name in wan_interfaces:
        section = interfaces.get(name)
        if section is None:
            continue
        devices.add(name)
        devices.update(_uci_words(section.options.get("device")))
        devices.update(_uci_words(section.options.get("ifname")))
        proto = section.options.get("proto")
        if isinstance(proto, str) and proto:
            devices.add(f"{proto}-{name}")
    return frozenset(devices)


def wan_devices_from_board(board: BoardJson) -> frozenset[str]:
    """WAN devices from ``board.json`` (``network.wan.device``/``ifname``)."""
    network = board.raw.get("network")
    if not isinstance(network, dict):
        return frozenset()
    devices: set[str] = set()
    for name in DEFAULT_WAN_INTERFACES:
        entry = network.get(name)
        if not isinstance(entry, dict):
            continue
        for key in ("device", "ifname"):
            value = entry.get(key)
            if isinstance(value, str):
                devices.update(value.split())
    return frozenset(devices)


def lan_interfaces(
    devices: Mapping[str, NetworkDevice], wan_devices: frozenset[str], *, wan_known: bool = True
) -> tuple[LanInterface, ...]:
    """Devices that are up, have a scannable subnet and are not WAN.

    A device with only IPv6 subnets counts if ``wan_known``: an uplink often
    looks just like that, and the ISP's router is not a client.
    """
    result: list[LanInterface] = []
    for name in sorted(devices):
        dev = devices[name]
        if name in wan_devices or dev.up is False:
            continue
        addresses: list[ipaddress.IPv4Interface] = []
        for addr in dev.ipv4_addresses:
            if addr.netmask is None:
                continue
            try:
                iface = ipaddress.IPv4Interface(f"{addr.address}/{addr.netmask}")
            except ValueError:
                continue
            if (
                iface.network.prefixlen > _MAX_SCAN_PREFIX
                or iface.ip.is_loopback
                or iface.ip.is_link_local
            ):
                continue
            addresses.append(iface)
        subnets = _ipv6_subnets(dev)
        if addresses or (subnets and wan_known):
            result.append(
                LanInterface(device=name, addresses=tuple(addresses), ipv6_addresses=subnets)
            )
    return tuple(result)


def own_addresses(
    devices: Mapping[str, NetworkDevice],
) -> tuple[frozenset[ipaddress.IPv4Address], frozenset[str]]:
    """Return the router's own IPv4 addresses and MAC addresses."""
    ips = {
        ip
        for dev in devices.values()
        for addr in dev.ipv4_addresses
        if (ip := _ipv4(addr.address)) is not None
    }
    macs = {dev.mac for dev in devices.values() if dev.mac is not None}
    return frozenset(ips), frozenset(macs)


def ap_interfaces(radios: Mapping[str, WirelessRadio]) -> tuple[str, ...]:
    """AP interfaces with an ``ifname`` on radios that are up and enabled."""
    names: set[str] = set()
    for radio in radios.values():
        if radio.disabled or radio.up is False:
            continue
        for iface in radio.interfaces:
            config = iface.raw.get("config")
            config = config if isinstance(config, dict) else {}
            mode = config.get("mode") or iface.mode
            if iface.ifname and mode in {"ap", "Master"} and config.get("disabled") is not True:
                names.add(iface.ifname)
    return tuple(sorted(names))


def ip_to_macs(
    hints: Mapping[str, HostHint],
    leases: Iterable[DhcpLease],
    neighbors: Iterable[Neighbor],
) -> dict[ipaddress.IPv4Address, set[str]]:
    """Every IPv4 address any source associates with a MAC."""
    result: dict[ipaddress.IPv4Address, set[str]] = {}

    def add(ip_text: str, mac: str) -> None:
        if (ip := _ipv4(ip_text)) is not None:
            result.setdefault(ip, set()).add(mac)

    for hint in hints.values():
        for ip_text in hint.ipv4_addresses:
            add(ip_text, hint.mac)
    for lease in leases:
        if lease.family == IPV4 and lease.mac is not None:
            add(lease.ip_address, lease.mac)
    for neighbor in neighbors:
        if neighbor.mac is not None and neighbor.state not in _UNRESOLVED:
            add(neighbor.ip_address, neighbor.mac)
    return result


def _known_ipv6(hints: Mapping[str, HostHint], neighbors: Iterable[Neighbor]) -> dict[str, str]:
    """Best known IPv6 address per MAC: ``REACHABLE`` first, link-local last."""
    texts: dict[str, list[str]] = {}
    for neighbor in sorted(neighbors, key=lambda n: not n.reachable):
        if neighbor.mac is not None and neighbor.state not in _UNRESOLVED:
            texts.setdefault(neighbor.mac, []).append(neighbor.ip_address)
    for hint in hints.values():
        texts.setdefault(hint.mac, []).extend(hint.ipv6_addresses)
    result: dict[str, str] = {}
    for mac, candidates in texts.items():
        ips = [ip for text in candidates if (ip := _ipv6(text)) is not None]
        if ips:
            result[mac] = str(min(ips, key=lambda ip: ip.is_link_local))
    return result


def known_ips(
    hints: Mapping[str, HostHint],
    leases: Iterable[DhcpLease],
    neighbors: Iterable[Neighbor],
) -> dict[str, str]:
    """Best known address per MAC: neighbour table, then lease, then hint.

    An IPv6 address only for MACs without an IPv4 one, link-local last.
    """
    neighbors = tuple(neighbors)
    result = _known_ipv6(hints, neighbors)
    for hint in hints.values():
        ip = next((ip for ip in hint.ipv4_addresses if _ipv4(ip) is not None), None)
        if ip is not None:
            result[hint.mac] = ip
    for lease in leases:
        if lease.family == IPV4 and lease.mac is not None:
            result[lease.mac] = lease.ip_address
    # REACHABLE entries last, so they win over stale ones for the same MAC.
    for neighbor in sorted(neighbors, key=lambda n: n.reachable):
        if (
            neighbor.mac is not None
            and neighbor.state not in _UNRESOLVED
            and _ipv4(neighbor.ip_address) is not None
        ):
            result[neighbor.mac] = neighbor.ip_address
    return result


def hostnames(
    hints: Mapping[str, HostHint],
    leases: Iterable[DhcpLease | DnsmasqLease | OdhcpdLease],
) -> dict[str, str]:
    """Name per MAC: the lease hostname, else the host-hint name.

    Leases come first because they carry the name the client sent
    (``nas``); host hints add reverse DNS with the local domain
    (``nas.lan``) and names for hosts without a lease.
    """
    result = {hint.mac: hint.name for hint in hints.values() if hint.name}
    # DHCPv6 leases first, so that an IPv4 lease's name wins.
    for lease in sorted(leases, key=lambda le: isinstance(le, DhcpLease) and le.family == IPV4):
        if lease.mac is not None and lease.hostname:
            result[lease.mac] = lease.hostname
    return result


def scan_targets(
    lan: Iterable[LanInterface],
    candidates: Mapping[ipaddress.IPv4Address, set[str]],
    own_ips: frozenset[ipaddress.IPv4Address],
    skip_macs: frozenset[str],
) -> dict[str, tuple[str, ...]]:
    """Group candidate IPs by the LAN device whose subnet contains them.

    Skips the router's own addresses and IPs whose MACs are all in
    ``skip_macs`` (Wi-Fi clients already seen, the router's own MACs).
    """
    lan = tuple(lan)
    targets: dict[str, set[ipaddress.IPv4Address]] = {}
    for ip, macs in candidates.items():
        if ip in own_ips or (macs and macs <= skip_macs):
            continue
        for iface in lan:
            if iface.contains(ip):
                targets.setdefault(iface.device, set()).add(ip)
                break
    return {dev: tuple(str(ip) for ip in sorted(ips)) for dev, ips in targets.items()}


def _ipv6_neighbors(
    neighbors: Iterable[Neighbor], lan_devices: frozenset[str]
) -> list[tuple[str, ipaddress.IPv6Address, str, bool]]:
    """List resolved IPv6 neighbours on LAN devices: (MAC, IP, device, reachable).

    Link-local addresses come first: unlike privacy addresses they don't change.
    """
    result = [
        (n.mac, ip, n.device, n.reachable)
        for n in neighbors
        if n.mac is not None
        and n.device is not None
        and n.device in lan_devices
        and n.state not in _UNRESOLVED
        and (ip := _ipv6(n.ip_address)) is not None
    ]
    return sorted(result, key=lambda entry: (not entry[1].is_link_local, entry[1]))


def ping_targets(
    lan: Iterable[LanInterface],
    hints: Mapping[str, HostHint],
    neighbors: Iterable[Neighbor],
    skip_macs: frozenset[str],
) -> dict[str, tuple[str, ...]]:
    """IPv6 addresses to ping per LAN device, a few per MAC.

    Neighbour table entries name their device, which a link-local address
    needs; host hints add addresses the table has dropped. A MAC that is
    ``REACHABLE`` over IPv6 needs no ping.
    """
    lan = tuple(lan)
    table = _ipv6_neighbors(neighbors, frozenset(iface.device for iface in lan))
    skip = skip_macs | {mac for mac, _, _, reachable in table if reachable}
    # MAC → IP → device, in the order to try them.
    found: dict[str, dict[ipaddress.IPv6Address, str]] = {}
    for mac, ip, device, _ in table:
        found.setdefault(mac, {}).setdefault(ip, device)
    for hint in hints.values():
        for ip in filter(None, map(_ipv6, hint.ipv6_addresses)):
            known = next((iface.device for iface in lan if iface.contains(ip)), None)
            if known is not None:
                found.setdefault(hint.mac, {}).setdefault(ip, known)
    targets: dict[str, list[str]] = {}
    for mac in sorted(found.keys() - skip):
        for ip, device in list(found[mac].items())[:_MAX_PINGS_PER_MAC]:
            targets.setdefault(device, []).append(str(ip))
    return {device: tuple(ips) for device, ips in targets.items()}


def _scan_replies(
    scans: Mapping[str, Mapping[str, Mapping[str, str]]],
) -> Iterator[tuple[str, str, str, str]]:
    """Flatten source → LAN device → MAC → IP into (source, MAC, device, IP)."""
    for source, devices in scans.items():
        for device, replies in devices.items():
            for mac, ip in replies.items():
                yield source, mac, device, ip


def combine(
    *,
    wifi: Mapping[str, str],
    arp: Mapping[str, Mapping[str, str]],
    neighbors: Iterable[Neighbor],
    lan_devices: frozenset[str],
    own_macs: frozenset[str],
    ips: Mapping[str, str],
    names: Mapping[str, str] | None = None,
    ping: Mapping[str, Mapping[str, str]] | None = None,
) -> Mapping[str, PresentClient]:
    """Apply the presence rule to one call's observations.

    Present ⇔ authorized on a local AP (``wifi``: MAC → AP interface), or
    replied to this call's ARP scan (``arp``: LAN device → MAC → IP) or IPv6
    ping (``ping``, same shape), or
    ``REACHABLE`` in the neighbour table on a LAN device.
    """
    sources: dict[str, set[str]] = {}
    interface: dict[str, str] = {}
    address: dict[str, str] = {}

    def mark(mac: str, source: str, iface: str | None, ip: str | None) -> None:
        sources.setdefault(mac, set()).add(source)
        if iface is not None:
            interface.setdefault(mac, iface)
        # ``ips`` has the best IPv6 address; one from here must not hide an IPv4 one.
        if _ipv4(ip or "") is not None:
            address.setdefault(mac, ip or "")

    for mac, ap in wifi.items():
        mark(mac, SOURCE_WIFI, ap, None)
    for source, mac, device, ip in _scan_replies({SOURCE_ARP: arp, SOURCE_PING: ping or {}}):
        if mac not in own_macs:
            mark(mac, source, device, ip)
    for neighbor in neighbors:
        if (
            neighbor.reachable
            and neighbor.mac is not None
            and neighbor.mac not in own_macs
            and neighbor.device in lan_devices
        ):
            mark(neighbor.mac, SOURCE_NEIGHBOR, neighbor.device, neighbor.ip_address)

    return MappingProxyType(
        {
            mac: PresentClient(
                mac=mac,
                ip_address=address.get(mac) or ips.get(mac),
                sources=frozenset(srcs),
                interface=interface.get(mac),
                hostname=(names or {}).get(mac),
            )
            for mac, srcs in sorted(sources.items())
        }
    )

"""Checks that run against a real router and against recordings of one.

``tests/test_live.py`` runs every scenario against a live device (the QEMU
lab in ``real_test/``, or any router), and can record the HTTP exchanges of
each run. ``tests/test_lab_replay.py`` replays those recordings, so the same
checks run in CI without a router. The recordings live in
``tests/fixtures/openwrt-<version>-lab/<account>.json``.

A scenario receives a :class:`Lab`: a client logged in as one account, the
hosts the router is expected to see, and a login counter.
"""

import contextlib
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

import pytest

from aioubus import (
    CapabilityReason,
    HostapdClient,
    HostHint,
    Neighbor,
    PresenceInput,
    PresenceSource,
    UbusCallError,
    UbusClient,
    UbusNotFoundError,
    UbusPermissionError,
)
from aioubus.client import ARP_SCAN_COMMAND, ARP_SCAN_WRAPPER


@dataclass(frozen=True)
class Expect:
    """Hosts the router must see; an empty name means it knows no name."""

    lan: dict[str, str] = field(default_factory=dict)
    """DHCP clients on the LAN."""
    fixed: dict[str, str] = field(default_factory=dict)
    """Hosts with a fixed address (no lease)."""
    wifi: dict[str, str] = field(default_factory=dict)
    """Stations on the router's own AP."""
    ipv6: dict[str, str] = field(default_factory=dict)
    """LAN hosts with IPv6, dual stack or IPv6 only, by how they configure it:
    ``ll``, ``slaac``, ``temp``, ``dhcp-noname``, or ``dhcp:<name>`` (DHCPv6
    with that hostname). Hosts in neither ``lan`` nor ``fixed`` are IPv6 only."""
    arp_scan: bool = False
    """``arp-scan`` is installed."""
    stock_root: bool = False
    """Root has only the router's own ACL groups, not ``aioubus`` (no setup block
    or package installed): no ``file.read`` of the lease file and no ``hostapd.*
    get_clients``. In the lab root has every group, ``aioubus`` included."""

    def ipv6_mode(self, mac: str) -> tuple[str, str]:
        """``(mode, DHCPv6 name)`` of a host; the name is empty unless sent."""
        mode, _, name = self.ipv6.get(mac, "").partition(":")
        return mode, name

    @property
    def ipv6_only(self) -> set[str]:
        return self.ipv6.keys() - self.lan.keys() - self.fixed.keys()

    def names(self, mac: str, name: str) -> set[str]:
        """Names the router reports for a host whose IPv4 name is ``name``.

        A host that sends no IPv4 name but a DHCPv6 one is named by odhcpd's
        lease, which reaches the host hints too.
        """
        return {name or self.ipv6_mode(mac)[1]}


@dataclass
class Lab:
    client: UbusClient
    expect: Expect
    logins: Callable[[], int]


type Scenario = Callable[[Lab], Awaitable[None]]


def assert_hint_name(hint: HostHint, expected: set[str]) -> None:
    """Check a host-hint name against the expected names (empty: no name)."""
    # Hint names come from reverse DNS, so dnsmasq appends the local domain
    # ("nas.lan"); the lease file has the bare DHCP hostname.
    assert (hint.name or "").partition(".")[0] in expected, hint


def need(condition: object, what: str) -> None:
    if not condition:
        pytest.skip(reason=f"no {what} expected on this router")


# -- root ---------------------------------------------------------------------


async def read_everything(lab: Lab) -> None:
    live = lab.client
    info = await live.login()
    assert info.timeout > 0

    hints = await live.get_host_hints()
    assert hints
    assert all(mac == mac.lower() for mac in hints)

    await live.get_dhcp_leases()
    board = await live.get_system_board()
    assert board.release.distribution == "OpenWrt"
    await live.get_board_json()
    assert await live.get_network_devices()
    sections = await live.uci_get_config("dhcp")
    assert sections
    await live.list_hostapd_interfaces()
    assert "session" in await live.list_object_names()
    assert "luci-rpc" in await live.list_objects("luci-rpc")


async def uci_missing(lab: Lab) -> None:
    with pytest.raises(UbusNotFoundError):
        await lab.client.uci_get_section("dhcp", "doesnotexist")
    with pytest.raises(UbusNotFoundError):
        await lab.client.uci_get_option("dhcp", "lan", "doesnotexist")
    # uci ACLs are per config name, and no ACL names a config that does not exist.
    with pytest.raises(UbusPermissionError):
        await lab.client.uci_get_config("doesnotexist")


async def dnsmasq_or_odhcpd(lab: Lab) -> None:
    need(not lab.expect.stock_root, "lease file access for root (stock ACL)")
    try:
        await lab.client.get_dnsmasq_leases()
    except UbusNotFoundError:
        pytest.skip(reason="no dnsmasq lease file")
    with contextlib.suppress(UbusNotFoundError):  # odhcpd-ipv6only
        await lab.client.get_odhcpd_ipv4_leases()


async def wireless_or_not_found(lab: Lab) -> None:
    try:
        radios = await lab.client.get_wireless_devices()
    except UbusNotFoundError:
        return
    if not lab.expect.stock_root:  # hostapd get_clients needs the aioubus group
        for iface in await lab.client.list_hostapd_interfaces():
            await lab.client.get_hostapd_clients(iface)
    assert radios is not None


async def lan_hosts_visible(lab: Lab) -> None:
    expect = lab.expect.lan
    need(expect, "LAN DHCP clients")
    hints = await lab.client.get_host_hints()
    assert expect.keys() <= hints.keys()
    for mac, name in expect.items():
        assert hints[mac].ipv4_addresses, mac
        assert_hint_name(hints[mac], lab.expect.names(mac, name))

    if lab.expect.stock_root:  # the lease file needs the aioubus group
        return
    leases = {lease.mac: lease for lease in await lab.client.get_dnsmasq_leases()}
    assert expect.keys() <= leases.keys()
    for mac, name in expect.items():
        assert leases[mac].hostname == (name or None)


async def fixed_ip_hosts_visible(lab: Lab) -> None:
    # Known to the router only through its neighbour table, plus a name when
    # one is configured on the router; never through a lease.
    expect = lab.expect.fixed
    need(expect, "fixed-IP hosts")
    hints = await lab.client.get_host_hints()
    assert expect.keys() <= hints.keys()
    for mac, name in expect.items():
        assert hints[mac].ipv4_addresses, mac
        assert_hint_name(hints[mac], lab.expect.names(mac, name))

    if lab.expect.stock_root:  # no lease file: the DHCP leases from luci-rpc
        dhcp = await lab.client.get_dhcp_leases(family=4)
        leases = {lease.mac for lease in dhcp}
    else:
        leases = {lease.mac for lease in await lab.client.get_dnsmasq_leases()}
    assert not expect.keys() & leases


async def wifi_stations_associated(lab: Lab) -> None:
    need(lab.expect.wifi, "Wi-Fi stations")
    need(not lab.expect.stock_root, "hostapd get_clients for root (stock ACL)")
    interfaces = await lab.client.list_hostapd_interfaces()
    assert interfaces
    stations: dict[str, HostapdClient] = {}
    for iface in interfaces:
        result = await lab.client.get_hostapd_clients(iface)
        assert result.frequency  # the lab AP is on 2412 MHz; real ones on any channel
        stations.update(result.clients)
    assert lab.expect.wifi.keys() <= stations.keys()
    for mac in lab.expect.wifi:
        assert stations[mac].authorized
        assert stations[mac].associated

    assert await lab.client.get_wireless_devices()


async def wifi_and_neighbors(lab: Lab) -> None:
    authorized: set[str] = set()
    for iface in await lab.client.list_wifi_ap_interfaces():
        stations = await lab.client.get_iwinfo_assoclist(iface)
        assert all(s.mac == s.mac.lower() for s in stations)
        authorized |= {s.mac for s in stations if s.authorized}
    # A station is on one of the AP interfaces (2.4 or 5 GHz), not on each.
    assert lab.expect.wifi.keys() <= authorized
    neighbors = await lab.client.get_ipv4_neighbors()
    assert all(n.mac is None or n.mac == n.mac.lower() for n in neighbors)
    assert await lab.client.list_lan_interfaces()


async def presence(lab: Lab) -> None:
    expect = lab.expect
    result = await lab.client.get_presence()
    assert all(mac == client.mac for mac, client in result.clients.items())
    assert all(client.sources for client in result.clients.values())
    if expect.wifi:
        assert result.wifi_available
        for mac in expect.wifi:
            assert "wifi" in result.clients[mac].sources, mac
    if expect.arp_scan:
        assert result.arp_scan_available
        # Fixed-IP hosts have no lease: ARP and the neighbour table are all there is.
        for mac in expect.lan.keys() | expect.fixed.keys():
            assert {"arp", "neighbor"} & result.clients[mac].sources, mac


def is_link_local(address: str) -> bool:
    return address.lower().startswith("fe80:")


async def ipv6_hosts_known(lab: Lab) -> None:
    # Every IPv6 host pings the router, from its ULA (SLAAC, privacy or DHCPv6
    # address) or, without one, from its link-local address. The host hints
    # list the addresses of the router's neighbour table, link-local included.
    expect = lab.expect
    need(expect.ipv6, "IPv6 hosts")
    hints = await lab.client.get_host_hints()
    for mac in expect.ipv6:
        mode, _ = expect.ipv6_mode(mac)
        assert mac in hints, mac
        addresses = hints[mac].ipv6_addresses
        assert addresses, hints[mac]
        if mode == "ll":
            assert all(is_link_local(a) for a in addresses), hints[mac]
        else:
            assert any(not is_link_local(a) for a in addresses), hints[mac]
        if mac in expect.ipv6_only:
            assert not hints[mac].ipv4_addresses, hints[mac]
    # Dual-stack hosts keep their IPv4 address next to the IPv6 ones.
    for mac in expect.ipv6.keys() & (expect.lan.keys() | expect.fixed.keys()):
        assert hints[mac].ipv4_addresses, mac


async def dhcpv6_leases(lab: Lab) -> None:
    # odhcpd's leases carry the MAC from the client's DUID-LL, and the name
    # from its Client FQDN option. Hosts with SLAAC only have no lease.
    expect = lab.expect
    need(expect.ipv6, "IPv6 hosts")
    leases = await lab.client.get_dhcp_leases()
    v6 = {lease.mac: lease for lease in leases if lease.family == 6 and lease.mac}
    v4 = {lease.mac for lease in leases if lease.family == 4}
    for mac in expect.ipv6:
        mode, name = expect.ipv6_mode(mac)
        if mode.startswith("dhcp"):
            assert mac in v6, mac
            assert v6[mac].ipv6_addresses or v6[mac].ip_address, v6[mac]
            assert (v6[mac].hostname or "") == name, v6[mac]
        else:
            assert mac not in v6, v6[mac]
    assert not expect.ipv6_only & v4


async def ipv6_only_present(lab: Lab) -> None:
    # IPv6-only hosts have nothing to ARP-scan: they are present while the
    # IPv6 neighbour table has them as REACHABLE, so quiet ones may be missing.
    # Dual-stack hosts are ARP-scanned.
    expect = lab.expect
    need(expect.ipv6_only and expect.arp_scan, "IPv6-only hosts")

    async def reachable() -> set[str]:
        neighbors = await lab.client.get_ipv6_neighbors()
        return {n.mac for n in neighbors if n.mac in expect.ipv6_only and n.reachable}

    before = await reachable()
    result = await lab.client.get_presence()
    after = await reachable()
    assert before & after
    assert before & after <= result.clients.keys() & expect.ipv6_only <= before | after
    for mac in before & after:
        assert result.clients[mac].sources == {"neighbor"}, result.clients[mac]
        assert ":" in (result.clients[mac].ip_address or ""), result.clients[mac]
    for mac in expect.ipv6.keys() - expect.ipv6_only:
        assert {"arp", "neighbor"} & result.clients[mac].sources, mac


async def arp_scan(lab: Lab) -> None:
    need(lab.expect.arp_scan, "arp-scan")
    (lan, *_) = await lab.client.list_lan_interfaces()
    own = str(lan.addresses[0].ip)
    hints = await lab.client.get_host_hints()
    targets = [ip for hint in hints.values() for ip in hint.ipv4_addresses if ip != own]
    replies = await lab.client.arp_scan(lan.device, targets)
    assert lab.expect.lan.keys() | lab.expect.fixed.keys() <= replies.keys()
    with pytest.raises(UbusCallError):
        await lab.client.arp_scan("nosuchdev0", targets[:1] or [own])


# -- root on a stock router: no aioubus ACL group, no arp-scan ----------------


async def luci_parity(lab: Lab) -> None:
    # What Home Assistant's luci integration reported through luci-mod-rpc
    # (the REACHABLE IPv4 neighbours) needs neither the setup block nor any
    # package; Wi-Fi association comes on top.
    expect, client = lab.expect, lab.client
    need(expect.stock_root and not expect.arp_scan, "stock root without arp-scan")
    lan = {iface.device for iface in await client.list_lan_interfaces()}

    def reachable(neighbors: Iterable[Neighbor]) -> set[str]:
        return {n.mac for n in neighbors if n.mac and n.reachable and n.device in lan}

    async def tables() -> tuple[set[str], set[str]]:
        ipv4 = reachable(await client.get_ipv4_neighbors())
        return ipv4, reachable(await client.get_ipv6_neighbors())

    before, before6 = await tables()
    result = await client.get_presence()
    after, after6 = await tables()

    sources = result.status.sources
    assert sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.OK
    assert sources[PresenceSource.ARP].reason is CapabilityReason.NOT_INSTALLED
    assert sources[PresenceSource.ARP].package == "arp-scan"
    assert not result.arp_scan_available

    # Entries age between the calls, so the table is read on both sides.
    found = {mac for mac, c in result.clients.items() if "neighbor" in c.sources}
    # Everything luci reported is there; more only through the IPv6 table.
    assert before & after <= found <= before | after | before6 | after6
    if hosts := expect.lan.keys() | expect.fixed.keys():
        assert found & hosts
    if expect.wifi:
        # LuCI's own ACL grants iwinfo assoclist, not hostapd get_clients.
        assert sources[PresenceSource.WIFI].reason is CapabilityReason.OK
        assert expect.wifi.keys() <= {
            mac for mac, c in result.clients.items() if "wifi" in c.sources
        }
    assert lab.logins() == 1, lab.logins()


# -- the account from openwrt/setup.sh ----------------------------------------


async def restricted_acl(lab: Lab) -> None:
    client = lab.client
    assert await client.get_host_hints()
    await client.get_system_board()
    await client.get_dnsmasq_leases()
    with pytest.raises(UbusPermissionError):
        await client.file_read("/etc/shadow")
    with pytest.raises(UbusPermissionError):
        await client.call("luci", "setLocaltime", localtime=0)
    with pytest.raises(UbusPermissionError):
        await client.file_exec("/sbin/ip", ["-4", "neigh", "show", "dev", "br-lan"])
    # The wireless config holds the Wi-Fi keys.
    with pytest.raises(UbusPermissionError):
        await client.uci_get_config("wireless")


async def restricted_acl_arp_scan(lab: Lab) -> None:
    # arp-scan runs only through the wrapper: arp-scan itself would take any
    # argument, -W <file> included, which writes a file as root.
    need(lab.expect.arp_scan, "arp-scan")
    client = lab.client
    with pytest.raises(UbusPermissionError):
        await client.file_exec(ARP_SCAN_COMMAND, ["--version"])
    (lan, *_) = await client.list_lan_interfaces()
    own = str(lan.addresses[0].ip)
    refused = await client.file_exec(
        ARP_SCAN_WRAPPER, ["-I", lan.device, "-q", "-x", "--retry=1", "-W", "/tmp/x", own]
    )
    assert refused.code == 2, refused
    assert "invalid address" in refused.stderr
    assert refused.stdout == ""
    assert (await client.file_exec(ARP_SCAN_WRAPPER, ["--version"])).code == 0
    hints = await client.get_host_hints()
    targets = [ip for hint in hints.values() for ip in hint.ipv4_addresses if ip != own]
    replies = await client.arp_scan(lan.device, targets)
    assert lab.expect.lan.keys() | lab.expect.fixed.keys() <= replies.keys()


async def restricted_acl_presence(lab: Lab) -> None:
    # Everything get_presence() uses is in the documented ACL: no call is
    # rejected, so the only logins are the first one and check_capabilities().
    expect = lab.expect
    result = await lab.client.get_presence()
    caps = await lab.client.check_capabilities()
    assert lab.logins() == 2, lab.logins()
    assert result.arp_scan_available == expect.arp_scan
    ok = CapabilityReason.OK
    for status in (result.status, caps):
        assert all(s.reason is ok for s in status.inputs.values()), status
        if expect.wifi:
            assert status.sources[PresenceSource.WIFI].reason is ok
        if expect.arp_scan:
            assert status.sources[PresenceSource.ARP].reason is ok
            assert status.sources[PresenceSource.NEIGHBOR].reason is ok
    if expect.wifi:
        assert result.wifi_available
        assert expect.wifi.keys() <= {
            mac for mac, c in result.clients.items() if "wifi" in c.sources
        }
    if expect.arp_scan:
        for mac in expect.lan.keys() | expect.fixed.keys():
            assert {"arp", "neighbor"} & result.clients[mac].sources, mac
        # DHCP clients carry the name they sent; fixed-IP hosts named on the
        # router get the host hint's reverse-DNS name ("homeserver.lan").
        for mac, name in expect.lan.items():
            hostname = result.clients[mac].hostname or ""
            assert hostname.partition(".")[0] in expect.names(mac, name), result.clients[mac]
        for mac, name in expect.fixed.items():
            hostname = result.clients[mac].hostname or ""
            assert hostname.partition(".")[0] in expect.names(mac, name), result.clients[mac]


# -- the same account on a router without rpcd-mod-luci ------------------------


async def wifi_without_luci(lab: Lab) -> None:
    # rpcd-acl-aioubus can't depend on rpcd-mod-luci (another feed). Without
    # it the LAN devices are unknown: Wi-Fi clients only, with their names
    # from the lease file, and the statuses name the missing package.
    client, expect = lab.client, lab.expect
    assert "luci-rpc" not in await client.list_object_names()
    result = await client.get_presence()
    await client.get_presence()
    assert lab.logins() == 1, lab.logins()
    caps = await client.check_capabilities()
    luci_inputs = (
        PresenceInput.HOST_HINTS,
        PresenceInput.DHCP_LEASES,
        PresenceInput.NETWORK_DEVICES,
    )
    for status in (result.status, caps):
        for name in luci_inputs:
            assert status.inputs[name].reason is CapabilityReason.NOT_INSTALLED, status
            assert status.inputs[name].package == "rpcd-mod-luci", status
        for source in (PresenceSource.ARP, PresenceSource.NEIGHBOR):
            assert status.sources[source].reason is CapabilityReason.MISSING_DEPENDENCY, status
            assert status.sources[source].missing == {PresenceInput.NETWORK_DEVICES}, status
        if expect.wifi:
            assert status.sources[PresenceSource.WIFI].reason is CapabilityReason.OK, status
    assert all(c.sources == {"wifi"} for c in result.clients.values())
    assert expect.wifi.keys() <= result.clients.keys()
    leases = {lease.mac: lease.hostname for lease in await client.get_dnsmasq_leases()}
    for mac in expect.wifi:
        assert result.clients[mac].hostname == leases.get(mac), result.clients[mac]


# -- the ACL from Home Assistant's docs before aioubus 0.6 --------------------


async def legacy_acl(lab: Lab) -> None:
    client, expect = lab.client, lab.expect
    # `uci get dhcp` is denied: the lease file is read from its default path.
    leases = {lease.mac: lease for lease in await client.get_dnsmasq_leases()}
    for mac, name in expect.lan.items():
        assert mac in leases, mac
        assert (leases[mac].hostname or "") == name, leases[mac]
    # No luci-rpc, iwinfo or file exec: Wi-Fi through the hostapd fallback only.
    result = await client.get_presence()
    assert not result.arp_scan_available
    assert all(c.sources == {"wifi"} for c in result.clients.values())
    if expect.wifi:
        assert result.wifi_available
        assert expect.wifi.keys() <= result.clients.keys()
        assert result.status.sources[PresenceSource.WIFI].reason is CapabilityReason.OK
    # The ACL is checked locally: nothing denied is sent, nothing re-logs in.
    denied = CapabilityReason.ACL_DENIED
    assert result.status.sources[PresenceSource.ARP].reason is denied
    assert result.status.sources[PresenceSource.NEIGHBOR].reason is denied
    await client.get_presence()
    assert lab.logins() == 1, lab.logins()


SCENARIOS: dict[str, dict[str, Scenario]] = {
    "root": {
        f.__name__: f
        for f in (
            read_everything,
            uci_missing,
            dnsmasq_or_odhcpd,
            wireless_or_not_found,
            lan_hosts_visible,
            fixed_ip_hosts_visible,
            wifi_stations_associated,
            wifi_and_neighbors,
            presence,
            arp_scan,
            ipv6_hosts_known,
            dhcpv6_leases,
            ipv6_only_present,
        )
    },
    "stock": {f.__name__: f for f in (luci_parity,)},
    "acl": {
        f.__name__: f for f in (restricted_acl, restricted_acl_arp_scan, restricted_acl_presence)
    },
    "noluci": {f.__name__: f for f in (wifi_without_luci,)},
    "legacy": {f.__name__: f for f in (legacy_acl,)},
}
"""Scenarios per account: root, root on a stock router (no ``aioubus`` group, no
``arp-scan``), the ``openwrt/setup.sh`` or package account, the same one without
``rpcd-mod-luci``, the old-docs account."""

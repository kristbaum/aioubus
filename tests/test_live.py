"""Tests against a real OpenWrt device. Skipped unless configured.

    AIOUBUS_LIVE_URL=http://192.168.1.1/ubus \\
    AIOUBUS_LIVE_PASSWORD=... \\
    [AIOUBUS_LIVE_USERNAME=root] \\
    [AIOUBUS_LIVE_ACL_USER=hass AIOUBUS_LIVE_ACL_PASSWORD=...] \\
    [AIOUBUS_LIVE_LEGACY_USER=olddocs AIOUBUS_LIVE_LEGACY_PASSWORD=...] \\
    [AIOUBUS_LIVE_EXPECT_WIRED=mac=name,... AIOUBUS_LIVE_EXPECT_FIXED=mac=name,...] \\
    [AIOUBUS_LIVE_EXPECT_WIFI=mac=name,...] \\
    [AIOUBUS_LIVE_EXPECT_ARP_SCAN=1] \\
    pytest -m live

The ``EXPECT`` variables list hosts that must be visible on the router: DHCP
clients, hosts with a fixed address (no lease), and Wi-Fi stations. An empty
name (``mac=``) means the router must not know a name for that host. The
QEMU lab in ``real_test/`` sets them from its fake devices (``lab.sh test``).
``AIOUBUS_LIVE_EXPECT_ARP_SCAN`` asserts that ``arp-scan`` is installed and
that the expected hosts are present according to :meth:`get_presence`.

``AIOUBUS_LIVE_ACL_USER`` is an account created with ``openwrt/setup.sh``;
``AIOUBUS_LIVE_LEGACY_USER`` one with the ACL from Home Assistant's docs
before aioubus 0.6 (``hostapd.*``, ``uci get``, the dnsmasq lease file).

HTTPS URLs are tested with certificate verification disabled.
"""

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator

import aiohttp
import pytest
from yarl import URL

from aioubus import (
    CapabilityReason,
    HostapdClient,
    HostHint,
    PresenceSource,
    UbusCallError,
    UbusClient,
    UbusNotFoundError,
    UbusPermissionError,
)

LIVE_URL = os.environ.get("AIOUBUS_LIVE_URL")


def expected_hosts(var: str) -> dict[str, str]:
    """Parse ``mac=name,mac=name`` from an environment variable."""
    pairs = (item.partition("=") for item in os.environ.get(var, "").split(",") if item)
    return {mac.lower(): name for mac, _, name in pairs}


EXPECT_WIRED = expected_hosts("AIOUBUS_LIVE_EXPECT_WIRED")
EXPECT_FIXED = expected_hosts("AIOUBUS_LIVE_EXPECT_FIXED")
EXPECT_WIFI = expected_hosts("AIOUBUS_LIVE_EXPECT_WIFI")
EXPECT_ARP_SCAN = bool(os.environ.get("AIOUBUS_LIVE_EXPECT_ARP_SCAN"))

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not LIVE_URL, reason="AIOUBUS_LIVE_URL not set"),
]


def assert_hint_name(hint: HostHint, expected: str) -> None:
    """Check a host-hint name against an ``EXPECT`` entry (empty: no name)."""
    if not expected:
        assert hint.name is None, hint
        return
    # Hint names come from reverse DNS, so dnsmasq appends the local domain
    # ("nas.lan"); the lease file has the bare DHCP hostname.
    assert (hint.name or "").partition(".")[0] == expected, hint


def make_client(
    username: str,
    password: str,
    *,
    session_timeout: int | None = None,
    session: aiohttp.ClientSession | None = None,
) -> UbusClient:
    assert LIVE_URL is not None
    url = URL(LIVE_URL)
    assert url.host is not None
    assert url.scheme in {"http", "https"}, LIVE_URL
    return UbusClient(
        url.host,
        username,
        password,
        scheme="https" if url.scheme == "https" else "http",
        port=url.explicit_port,
        path=url.path,
        verify_ssl=False,
        session_timeout=session_timeout,
        session=session,
    )


class RequestLog:
    """Request bodies sent through an ``aiohttp`` session, to count logins."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        trace = aiohttp.TraceConfig()
        trace.on_request_chunk_sent.append(self._on_chunk)
        self.trace = trace

    async def _on_chunk(
        self,
        _session: aiohttp.ClientSession,
        _ctx: object,
        params: aiohttp.TraceRequestChunkSentParams,
    ) -> None:
        self.bodies.append(params.chunk)

    def logins(self) -> int:
        return sum(b'"session", "login"' in body for body in self.bodies)


@pytest.fixture
async def live() -> AsyncIterator[UbusClient]:
    client = make_client(
        os.environ.get("AIOUBUS_LIVE_USERNAME", "root"), os.environ["AIOUBUS_LIVE_PASSWORD"]
    )
    async with client:
        yield client


async def test_live_read_everything(live: UbusClient) -> None:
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


async def test_live_uci_missing(live: UbusClient) -> None:
    with pytest.raises(UbusNotFoundError):
        await live.uci_get_section("dhcp", "doesnotexist")
    with pytest.raises(UbusNotFoundError):
        await live.uci_get_option("dhcp", "lan", "doesnotexist")
    # uci ACLs are per config name, and no ACL names a config that does not exist.
    with pytest.raises(UbusPermissionError):
        await live.uci_get_config("doesnotexist")


async def test_live_dnsmasq_or_odhcpd(live: UbusClient) -> None:
    try:
        await live.get_dnsmasq_leases()
    except UbusNotFoundError:
        pytest.skip(reason="no dnsmasq lease file")
    with contextlib.suppress(UbusNotFoundError):  # odhcpd-ipv6only
        await live.get_odhcpd_ipv4_leases()


async def test_live_wireless_or_not_found(live: UbusClient) -> None:
    try:
        radios = await live.get_wireless_devices()
    except UbusNotFoundError:
        return
    for iface in await live.list_hostapd_interfaces():
        await live.get_hostapd_clients(iface)
    assert radios is not None


async def test_live_session_expiry_relogin() -> None:
    client = make_client(
        os.environ.get("AIOUBUS_LIVE_USERNAME", "root"),
        os.environ["AIOUBUS_LIVE_PASSWORD"],
        session_timeout=2,
    )
    async with client:
        await client.get_system_board()
        generation = client._token_generation
        # Let the session expire on the device, while defeating the client's
        # proactive renewal so the server-side rejection path is exercised.
        await asyncio.sleep(3)
        client._expires_at = float("inf")
        await client.get_system_board()
        assert client._token_generation == generation + 1


@pytest.mark.skipif(not EXPECT_WIRED, reason="AIOUBUS_LIVE_EXPECT_WIRED not set")
async def test_live_wired_hosts_visible(live: UbusClient) -> None:
    hints = await live.get_host_hints()
    assert EXPECT_WIRED.keys() <= hints.keys()
    for mac, name in EXPECT_WIRED.items():
        assert hints[mac].ipv4_addresses, mac
        assert_hint_name(hints[mac], name)

    leases = {lease.mac: lease for lease in await live.get_dnsmasq_leases()}
    assert EXPECT_WIRED.keys() <= leases.keys()
    for mac, name in EXPECT_WIRED.items():
        assert leases[mac].hostname == (name or None)


@pytest.mark.skipif(not EXPECT_FIXED, reason="AIOUBUS_LIVE_EXPECT_FIXED not set")
async def test_live_fixed_ip_hosts_visible(live: UbusClient) -> None:
    # Known to the router only through its neighbour table, plus a name when
    # one is configured on the router; never through a lease.
    hints = await live.get_host_hints()
    assert EXPECT_FIXED.keys() <= hints.keys()
    for mac, name in EXPECT_FIXED.items():
        assert hints[mac].ipv4_addresses, mac
        assert_hint_name(hints[mac], name)

    leases = {lease.mac for lease in await live.get_dnsmasq_leases()}
    assert not EXPECT_FIXED.keys() & leases


@pytest.mark.skipif(not EXPECT_WIFI, reason="AIOUBUS_LIVE_EXPECT_WIFI not set")
async def test_live_wifi_stations_associated(live: UbusClient) -> None:
    interfaces = await live.list_hostapd_interfaces()
    assert interfaces
    stations: dict[str, HostapdClient] = {}
    for iface in interfaces:
        result = await live.get_hostapd_clients(iface)
        assert result.frequency == 2412  # lab AP: 2.4 GHz, channel 1
        stations.update(result.clients)
    assert EXPECT_WIFI.keys() <= stations.keys()
    for mac in EXPECT_WIFI:
        assert stations[mac].authorized
        assert stations[mac].associated

    radios = await live.get_wireless_devices()
    assert radios


async def test_live_wifi_and_neighbors(live: UbusClient) -> None:
    for iface in await live.list_wifi_ap_interfaces():
        stations = await live.get_iwinfo_assoclist(iface)
        assert all(s.mac == s.mac.lower() for s in stations)
        if EXPECT_WIFI:
            assert EXPECT_WIFI.keys() <= {s.mac for s in stations if s.authorized}
    neighbors = await live.get_ipv4_neighbors()
    assert all(n.mac is None or n.mac == n.mac.lower() for n in neighbors)
    assert await live.list_lan_interfaces()


async def test_live_presence(live: UbusClient) -> None:
    result = await live.get_presence()
    assert all(mac == client.mac for mac, client in result.clients.items())
    assert all(client.sources for client in result.clients.values())
    if EXPECT_WIFI:
        assert result.wifi_available
        for mac in EXPECT_WIFI:
            assert "wifi" in result.clients[mac].sources, mac
    if EXPECT_ARP_SCAN:
        assert result.arp_scan_available
        # Fixed-IP hosts have no lease: ARP and the neighbour table are all there is.
        for mac in EXPECT_WIRED.keys() | EXPECT_FIXED.keys():
            assert {"arp", "neighbor"} & result.clients[mac].sources, mac


@pytest.mark.skipif(not EXPECT_ARP_SCAN, reason="AIOUBUS_LIVE_EXPECT_ARP_SCAN not set")
async def test_live_arp_scan(live: UbusClient) -> None:
    (lan, *_) = await live.list_lan_interfaces()
    own = str(lan.addresses[0].ip)
    hints = await live.get_host_hints()
    targets = [ip for hint in hints.values() for ip in hint.ipv4_addresses if ip != own]
    replies = await live.arp_scan(lan.device, targets)
    assert EXPECT_WIRED.keys() | EXPECT_FIXED.keys() <= replies.keys()
    with pytest.raises(UbusCallError):
        await live.arp_scan("nosuchdev0", targets[:1] or [own])


@pytest.mark.skipif(not os.environ.get("AIOUBUS_LIVE_ACL_USER"), reason="no ACL user")
async def test_live_restricted_acl() -> None:
    client = make_client(
        os.environ["AIOUBUS_LIVE_ACL_USER"], os.environ["AIOUBUS_LIVE_ACL_PASSWORD"]
    )
    async with client:
        assert await client.get_host_hints()
        await client.get_system_board()
        await client.get_dnsmasq_leases()
        with pytest.raises(UbusPermissionError):
            await client.file_read("/etc/shadow")
        with pytest.raises(UbusPermissionError):
            await client.call("luci", "setLocaltime", localtime=0)
        with pytest.raises(UbusPermissionError):
            await client.file_exec("/sbin/ip", ["-4", "neigh", "show", "dev", "br-lan"])


@pytest.mark.skipif(not os.environ.get("AIOUBUS_LIVE_ACL_USER"), reason="no ACL user")
async def test_live_restricted_acl_presence() -> None:
    # Everything get_presence() uses is in the documented ACL: no call is
    # rejected, so the only login is the first one.
    log = RequestLog()
    async with aiohttp.ClientSession(trace_configs=[log.trace]) as session:
        client = make_client(
            os.environ["AIOUBUS_LIVE_ACL_USER"],
            os.environ["AIOUBUS_LIVE_ACL_PASSWORD"],
            session=session,
        )
        presence = await client.get_presence()
        caps = await client.check_capabilities()
    assert log.logins() == 2, log.logins()  # check_capabilities() logs in afresh
    assert presence.arp_scan_available == EXPECT_ARP_SCAN
    for status in (presence.status, caps):
        assert all(s.reason is CapabilityReason.OK for s in status.inputs.values()), status
        if EXPECT_WIFI:
            assert status.sources[PresenceSource.WIFI].reason is CapabilityReason.OK
        if EXPECT_ARP_SCAN:
            assert status.sources[PresenceSource.ARP].reason is CapabilityReason.OK
            assert status.sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.OK
    if EXPECT_WIFI:
        assert presence.wifi_available
        assert EXPECT_WIFI.keys() <= {
            mac for mac, c in presence.clients.items() if "wifi" in c.sources
        }
    if EXPECT_ARP_SCAN:
        for mac in EXPECT_WIRED.keys() | EXPECT_FIXED.keys():
            assert {"arp", "neighbor"} & presence.clients[mac].sources, mac
        # DHCP clients carry the name they sent; fixed-IP hosts named on the
        # router get the host hint's reverse-DNS name ("homeserver.lan").
        for mac, name in EXPECT_WIRED.items():
            assert presence.clients[mac].hostname == (name or None), presence.clients[mac]
        for mac, name in EXPECT_FIXED.items():
            hostname = presence.clients[mac].hostname
            assert (hostname or "").partition(".")[0] == name, presence.clients[mac]


@pytest.mark.skipif(not os.environ.get("AIOUBUS_LIVE_LEGACY_USER"), reason="no legacy user")
async def test_live_legacy_acl() -> None:
    log = RequestLog()
    async with aiohttp.ClientSession(trace_configs=[log.trace]) as session:
        client = make_client(
            os.environ["AIOUBUS_LIVE_LEGACY_USER"],
            os.environ["AIOUBUS_LIVE_LEGACY_PASSWORD"],
            session=session,
        )
        # `uci get dhcp` is denied: the lease file is read from its default path.
        leases = {lease.mac: lease for lease in await client.get_dnsmasq_leases()}
        for mac, name in EXPECT_WIRED.items():
            assert mac in leases, mac
            assert (leases[mac].hostname or "") == name, leases[mac]
        # No luci-rpc, iwinfo or file exec: Wi-Fi through the hostapd fallback only.
        presence = await client.get_presence()
        assert not presence.arp_scan_available
        assert all(c.sources == {"wifi"} for c in presence.clients.values())
        if EXPECT_WIFI:
            assert presence.wifi_available
            assert EXPECT_WIFI.keys() <= presence.clients.keys()
            assert presence.status.sources[PresenceSource.WIFI].reason is CapabilityReason.OK
        # The ACL is checked locally: nothing denied is sent, nothing re-logs in.
        denied = CapabilityReason.ACL_DENIED
        assert presence.status.sources[PresenceSource.ARP].reason is denied
        assert presence.status.sources[PresenceSource.NEIGHBOR].reason is denied
        await client.get_presence()
    assert log.logins() == 1, log.logins()

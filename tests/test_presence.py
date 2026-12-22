"""get_presence(): sources, the presence rule and names."""

import json

import pytest
from conftest import body, derived, result, rpc_error
from router_fake import ANNA, NOHOST, PI, WIFI_MAC, Router

from aioubus import (
    Neighbor,
    PresentClient,
    UbusAuthenticationError,
    UbusClient,
    UbusConnectionError,
)
from aioubus import _presence as presence

# -- get_presence ---------------------------------------------------------


async def test_presence_all_sources(client: UbusClient, router: Router) -> None:
    result_ = await client.get_presence()

    assert result_.wifi_available
    assert result_.arp_scan_available
    assert dict(result_.clients) == {
        # Wi-Fi, authorized; the second (unauthorized) station is not present.
        WIFI_MAC: PresentClient(WIFI_MAC, None, frozenset({"wifi"}), "phy0-ap0"),
        # Kernel neighbour REACHABLE, no ARP reply.
        ANNA: PresentClient(
            ANNA, "192.168.77.132", frozenset({"neighbor"}), "br-lan", hostname="laptop-anna"
        ),
        # ARP replies. The lease without a hostname falls back to the hint's
        # reverse-DNS name; a lease hostname wins over the hint.
        NOHOST: PresentClient(
            NOHOST,
            "192.168.77.133",
            frozenset({"arp"}),
            "br-lan",
            hostname="aioubus-cli-nohost.aioubus-lan",
        ),
        PI: PresentClient(
            PI, "192.168.77.240", frozenset({"arp"}), "br-lan", hostname="raspberrypi"
        ),
    }
    # STALE (3a:2f:…), FAILED and the REACHABLE gateway on WAN eth1 are not present.

    (scan,) = router.args_for("file", "exec", "/usr/bin/arp-scan")
    assert scan["params"][:5] == ["-I", "br-lan", "-q", "-x", "--retry=2"]
    # Candidates from hints, leases and neighbours on br-lan; never the
    # router's own .1, nothing on eth0 (only the router's own address there).
    assert scan["params"][5:] == [
        "192.168.77.2",
        "192.168.77.3",
        "192.168.77.4",
        "192.168.77.132",
        "192.168.77.133",
        "192.168.77.240",
        "192.168.77.254",
    ]


async def test_presence_wifi_clients_are_not_probed(client: UbusClient, router: Router) -> None:
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = result(
        0, {"results": [{"mac": PI, "authorized": True}]}
    )

    clients = (await client.get_presence()).clients

    (scan,) = router.args_for("file", "exec", "/usr/bin/arp-scan")
    assert "192.168.77.240" not in scan["params"]
    assert "192.168.77.4" not in scan["params"]
    # Still present (Wi-Fi), with its IP from the lease; and the canned
    # arp-scan reply adds "arp".
    assert clients[PI].interface == "phy0-ap0"
    assert clients[PI].ip_address == "192.168.77.240"
    assert clients[PI].sources == {"wifi", "arp"}


async def test_presence_arp_scan_not_installed(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_not_installed")

    result_ = await client.get_presence()

    assert not result_.arp_scan_available
    assert result_.wifi_available
    assert set(result_.clients) == {WIFI_MAC, ANNA}


async def test_presence_arp_scan_denied(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_denied")
    assert not (await client.get_presence()).arp_scan_available


async def test_presence_arp_scan_fails_on_one_device(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_failed")

    result_ = await client.get_presence()

    # Installed and permitted, it just failed on this device.
    assert result_.arp_scan_available
    assert set(result_.clients) == {WIFI_MAC, ANNA}


async def test_presence_no_wireless(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getWirelessDevices"] = result(4)

    result_ = await client.get_presence()

    assert not result_.wifi_available
    assert result_.arp_scan_available
    assert set(result_.clients) == {ANNA, NOHOST, PI}


async def test_presence_iwinfo_denied_uses_hostapd(client: UbusClient, router: Router) -> None:
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = rpc_error(-32002, "Access denied")

    result_ = await client.get_presence()

    assert result_.wifi_available
    wifi = {mac for mac, c in result_.clients.items() if "wifi" in c.sources}
    # The five stations of the hwsim capture, all authorized.
    assert len(wifi) == 5
    assert "02:00:00:b2:00:03" in wifi


async def test_presence_without_luci_lists_hostapd(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getWirelessDevices"] = body("object_not_found")
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = result(4)
    assert (await client.get_presence()).wifi_available


async def test_presence_hostapd_wired_is_not_wifi(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getWirelessDevices"] = body("acl_denied_object")
    router.replies["list",] = derived("list_names_with_hostapd")
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = result(4)
    router.replies["hostapd.phy0-ap0", "get_clients"] = derived("hostapd_get_clients_wired")
    names = json.loads(router.replies["list",])["result"]
    for name in names:
        if name.startswith("hostapd."):
            router.replies["iwinfo", "assoclist", name.removeprefix("hostapd.")] = result(4)
            router.replies[name, "get_clients"] = derived("hostapd_get_clients_wired")

    result_ = await client.get_presence()

    assert not result_.wifi_available
    assert all("wifi" not in c.sources for c in result_.clients.values())


async def test_presence_iwinfo_and_hostapd_unreadable(client: UbusClient, router: Router) -> None:
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = derived("file_exec_denied")
    router.replies["hostapd.phy0-ap0", "get_clients"] = derived("file_exec_denied")
    assert not (await client.get_presence()).wifi_available


async def test_presence_neighbor_only(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getWirelessDevices"] = result(4)
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_not_installed")
    router.replies["luci-rpc", "getHostHints"] = result(4)
    router.replies["luci-rpc", "getDHCPLeases"] = result(0, {"dhcp_leases": [{"bogus": 1}]})
    # Neither hints nor leases: names come from the dnsmasq lease file.
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = body("file_read_leases")

    result_ = await client.get_presence()

    assert not result_.wifi_available
    assert not result_.arp_scan_available
    assert dict(result_.clients) == {
        ANNA: PresentClient(
            ANNA, "192.168.77.132", frozenset({"neighbor"}), "br-lan", hostname="laptop-anna"
        )
    }


async def test_presence_names_from_odhcpd(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getHostHints"] = result(6)
    router.replies["luci-rpc", "getDHCPLeases"] = result(6)
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = result(4)  # no dnsmasq
    router.replies["dhcp", "ipv4leases"] = body("dhcp_ipv4leases", "openwrt-25.12.5-odhcpd")

    clients = (await client.get_presence()).clients

    assert clients[ANNA].hostname == "laptop-anna"
    assert clients[PI].hostname == "raspberrypi"
    assert clients[NOHOST].hostname is None  # empty hostname in odhcpd
    assert clients[WIFI_MAC].hostname is None


async def test_presence_without_any_name_source(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getHostHints"] = result(6)
    router.replies["luci-rpc", "getDHCPLeases"] = result(6)
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = result(6)
    router.replies["dhcp", "ipv4leases"] = result(3)

    clients = (await client.get_presence()).clients

    assert clients
    assert all(c.hostname is None for c in clients.values())


async def test_presence_no_candidates_probes_arp_scan(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getHostHints"] = result(0, {})
    router.replies["luci-rpc", "getDHCPLeases"] = result(0, {})
    router.replies["file", "exec", "/sbin/ip"] = derived("file_exec_no_output")
    router.replies["file", "exec", "/usr/bin/arp-scan"] = result(
        0, {"code": 0, "stdout": "arp-scan 1.10.0\n"}
    )

    result_ = await client.get_presence()

    assert result_.arp_scan_available
    assert router.args_for("file", "exec", "/usr/bin/arp-scan") == [
        {"command": "/usr/bin/arp-scan", "params": ["--version"]}
    ]
    assert set(result_.clients) == {WIFI_MAC}

    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_not_installed")
    assert not (await client.get_presence()).arp_scan_available
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_denied")
    assert not (await client.get_presence()).arp_scan_available


async def test_presence_without_network_devices(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getNetworkDevices"] = derived("file_exec_denied")

    result_ = await client.get_presence()

    # No LAN devices known: nothing to scan, neighbours cannot be placed.
    assert set(result_.clients) == {WIFI_MAC}
    assert router.args_for("file", "exec", "/usr/bin/arp-scan")[0]["params"] == ["--version"]


async def test_presence_ignores_malformed_optional_source(
    client: UbusClient, router: Router, caplog: pytest.LogCaptureFixture
) -> None:
    router.replies["luci-rpc", "getHostHints"] = result(0, {"zz": {}})
    result_ = await client.get_presence()
    assert ANNA in result_.clients
    assert "ignoring malformed host hints" in caplog.text


async def test_presence_raises_auth_error(client: UbusClient, router: Router) -> None:
    router.replies["session", "login"] = body("login_wrong_password")
    with pytest.raises(UbusAuthenticationError):
        await client.get_presence()


async def test_presence_raises_connection_error(client: UbusClient, router: Router) -> None:
    await client.login()
    router.replies["file", "exec", "/sbin/ip"] = "not json"
    router.replies["luci-rpc", "getHostHints"] = result(7)
    with pytest.raises(UbusConnectionError):
        await client.get_presence()


async def test_presence_raises_connection_error_from_scan(
    client: UbusClient, router: Router
) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = result(7)
    with pytest.raises(UbusConnectionError):
        await client.get_presence()


async def test_presence_raises_connection_error_from_wifi(
    client: UbusClient, router: Router
) -> None:
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = result(7)
    with pytest.raises(UbusConnectionError):
        await client.get_presence()


def test_combine_ignores_own_macs() -> None:
    own = frozenset({"02:00:00:00:00:01"})
    clients = presence.combine(
        wifi={},
        arp={"br-lan": {"02:00:00:00:00:01": "10.0.0.1"}},
        neighbors=[Neighbor("10.0.0.1", "br-lan", "02:00:00:00:00:01", "REACHABLE")],
        lan_devices=frozenset({"br-lan"}),
        own_macs=own,
        ips={},
    )
    assert clients == {}

"""Wi-Fi station lists, file exec, arp-scan and LAN interfaces."""

import ipaddress
import json
from typing import Any

import pytest
from conftest import TOKEN_1, FakeUbus, body, derived, login_body, result
from router_fake import ANNA, ARP_SCAN, ARP_SCAN_BINARY, NOHOST, PI, WIFI_MAC, Router

from aioubus import (
    InterfaceAddress,
    LanInterface,
    Neighbor,
    NetworkDevice,
    UbusArpScanUnavailableError,
    UbusCallError,
    UbusClient,
    UbusNotFoundError,
    UbusObjectNotFoundError,
    UbusPermissionError,
    UbusResponseError,
    WifiStation,
    WirelessRadio,
    parse_arp_scan,
    parse_ip_neighbors,
)
from aioubus import _presence as presence
from aioubus.models import BoardJson, UciSection


def last_params(ubus: FakeUbus) -> list[object]:
    params: list[object] = ubus.requests[-1]["params"]
    return params


# -- iwinfo ---------------------------------------------------------------


async def test_iwinfo_assoclist(client: UbusClient, ubus: FakeUbus, router: Router) -> None:
    stations = await client.get_iwinfo_assoclist("phy0-ap0")

    assert last_params(ubus) == [TOKEN_1, "iwinfo", "assoclist", {"device": "phy0-ap0"}]
    assert len(stations) == 2
    station = stations[0]
    assert station == WifiStation(
        mac=WIFI_MAC,
        authorized=True,
        authenticated=True,
        inactive_ms=2980,
        connected_time=104,
        signal=-53,
        signal_avg=-52,
        noise=-95,
        rx_bytes=215403,
        tx_bytes=402117,
        rx_packets=1830,
        tx_packets=1204,
        rx_rate=144400,
        tx_rate=65000,
    )
    assert station.raw["thr"] == 0
    assert station.raw["mesh plink"] == ""
    assert "raw" not in repr(station)
    assert stations[1].authorized is False


async def test_iwinfo_assoclist_empty_and_minimal(client: UbusClient, router: Router) -> None:
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = derived("iwinfo_assoclist_empty")
    assert await client.get_iwinfo_assoclist("phy0-ap0") == ()

    router.replies["iwinfo", "assoclist", "phy0-ap0"] = result(
        0, {"results": [{"mac": "AA-BB-CC-DD-EE-FF"}]}
    )
    (station,) = await client.get_iwinfo_assoclist("phy0-ap0")
    assert station.mac == "aa:bb:cc:dd:ee:ff"
    assert station.authorized is False
    assert station.rx_bytes is None


async def test_iwinfo_assoclist_malformed(client: UbusClient, router: Router) -> None:
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = result(0, {"results": [{"mac": 1}]})
    with pytest.raises(UbusResponseError):
        await client.get_iwinfo_assoclist("phy0-ap0")


async def test_list_wifi_ap_interfaces(client: UbusClient, router: Router) -> None:
    # The hwsim capture has one AP, five stations and two disabled radios.
    assert await client.list_wifi_ap_interfaces() == ("phy0-ap0",)


async def test_list_wifi_ap_interfaces_without_wireless_grant(
    client: UbusClient, ubus: FakeUbus, router: Router
) -> None:
    # The documented ACL leaves getWirelessDevices out (it returns the Wi-Fi
    # keys): the hostapd objects stand in, and nothing denied is sent. Seen on
    # OpenWrt 25.12.6, where each call cost a re-login before.
    data = json.loads(login_body())
    data["result"][1]["acls"] = {"ubus": {"iwinfo": ["assoclist"], "hostapd.*": ["get_clients"]}}
    router.replies["session", "login"] = json.dumps(data)

    assert await client.list_wifi_ap_interfaces() == ("phy0-ap0",)
    assert await client.list_wifi_ap_interfaces() == ("phy0-ap0",)

    assert ("luci-rpc", "getWirelessDevices") not in {key[:2] for key, _ in router.calls}
    logins = [
        r for r in ubus.requests if r.get("params", [None, None])[1:3] == ["session", "login"]
    ]
    assert len(logins) == 1


async def test_list_wifi_ap_interfaces_no_wireless(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getWirelessDevices"] = result(4)
    assert await client.list_wifi_ap_interfaces() == ()


async def test_list_wifi_ap_interfaces_without_luci(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getWirelessDevices"] = body("object_not_found")
    with pytest.raises(UbusObjectNotFoundError):
        await client.list_wifi_ap_interfaces()


def test_ap_interfaces_filters() -> None:
    radios_payload = {
        "radio0": {
            "up": True,
            "interfaces": [
                {"ifname": "phy0-ap0", "config": {"mode": "ap"}},
                {"ifname": "phy0-ap1", "config": {"mode": "ap", "disabled": True}},
                {"config": {"mode": "ap"}},  # not up yet: no ifname
                {"ifname": "phy0-ap2", "iwinfo": {"mode": "Master"}},
                {"ifname": "phy0-mesh0", "config": {"mode": "mesh"}},
            ],
        },
        "radio1": {"up": False, "interfaces": [{"ifname": "phy1-ap0", "config": {"mode": "ap"}}]},
        "radio2": {"disabled": True, "interfaces": [{"ifname": "x", "config": {"mode": "ap"}}]},
    }
    radios = {name: WirelessRadio.from_json(name, data) for name, data in radios_payload.items()}
    assert presence.ap_interfaces(radios) == ("phy0-ap0", "phy0-ap2")


# -- file exec ------------------------------------------------------------


async def test_file_exec_without_output(client: UbusClient, ubus: FakeUbus, router: Router) -> None:
    router.replies["file", "exec", "/bin/true"] = derived("file_exec_no_output")
    out = await client.file_exec("/bin/true")
    assert last_params(ubus) == [TOKEN_1, "file", "exec", {"command": "/bin/true"}]
    assert (out.code, out.stdout, out.stderr) == (0, "", "")


async def test_ipv4_neighbors(client: UbusClient, ubus: FakeUbus, router: Router) -> None:
    neighbors = await client.get_ipv4_neighbors()

    assert last_params(ubus) == [
        TOKEN_1,
        "file",
        "exec",
        {"command": "/sbin/ip", "params": ["-4", "neigh", "show"]},
    ]
    assert neighbors[0] == Neighbor("192.168.77.132", "br-lan", ANNA, "REACHABLE")
    assert neighbors[0].reachable
    assert neighbors[1].state == "STALE"
    assert not neighbors[1].reachable
    assert neighbors[2] == Neighbor("192.168.77.50", "br-lan", None, "FAILED")
    assert neighbors[3].device == "eth1"


async def test_ipv4_neighbors_denied(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/sbin/ip"] = derived("file_exec_denied")
    with pytest.raises(UbusPermissionError):
        await client.get_ipv4_neighbors()


def test_parse_ip_neighbors_defensive() -> None:
    text = (
        "\n"
        "fe80::1 dev br-lan lladdr 00:11:22:33:44:55 REACHABLE\n"  # not IPv4
        "garbage\n"
        "10.0.0.9   dev  eth0.10  lladdr  AA:BB:CC:DD:EE:01  router  DELAY\n"
        "10.0.0.8 dev eth0.10 lladdr not-a-mac PERMANENT\n"
        "10.0.0.7\n"
        "10.0.0.6 dev eth0.10 lladdr 00:00:00:00:00:06 used 1/2/3 probes 0 stale-lowercase\n"
    )
    assert parse_ip_neighbors(text) == (
        Neighbor("10.0.0.9", "eth0.10", "aa:bb:cc:dd:ee:01", "DELAY"),
        Neighbor("10.0.0.8", "eth0.10", None, "PERMANENT"),
        Neighbor("10.0.0.7", None, None, None),
        Neighbor("10.0.0.6", "eth0.10", "00:00:00:00:00:06", None),
    )


# -- arp-scan -------------------------------------------------------------


async def test_arp_scan(client: UbusClient, ubus: FakeUbus, router: Router) -> None:
    replies = await client.arp_scan("br-lan", ["192.168.77.240", "192.168.77.133"])

    assert last_params(ubus)[3] == {
        "command": ARP_SCAN,
        "params": ["-I", "br-lan", "-q", "-x", "--retry=2", "192.168.77.240", "192.168.77.133"],
    }
    # The duplicate reply for .240 is ignored.
    assert replies == {PI: "192.168.77.240", NOHOST: "192.168.77.133"}


async def test_arp_scan_chunks_and_dedupes(client: UbusClient, router: Router) -> None:
    targets = [str(ip) for ip in ipaddress.IPv4Network("10.1.0.0/23").hosts()]  # 510
    await client.arp_scan("eth0.10", [*targets, targets[0]], retry=0)

    calls = router.args_for("file", "exec", ARP_SCAN)
    assert [len(c["params"]) - 5 for c in calls] == [256, 254]
    assert calls[0]["params"][:5] == ["-I", "eth0.10", "-q", "-x", "--retry=0"]


def exec_commands(router: Router) -> list[str]:
    return [key[2] for key, _ in router.calls if key[:2] == ("file", "exec")]


async def test_arp_scan_never_tries_the_binary_when_the_wrapper_runs(
    client: UbusClient, router: Router
) -> None:
    await client.arp_scan("br-lan", ["192.168.77.240"])
    await client.arp_scan("br-lan", ["192.168.77.240"])
    assert exec_commands(router) == [ARP_SCAN, ARP_SCAN]


@pytest.mark.parametrize("wrapper", ["file_exec_not_installed", "file_exec_denied"])
async def test_arp_scan_falls_back_to_the_binary(
    client: UbusClient, router: Router, wrapper: str
) -> None:
    # Older setups: no wrapper, or an ACL that grants only /usr/bin/arp-scan.
    router.replies["file", "exec", ARP_SCAN] = derived(wrapper)
    router.replies["file", "exec", ARP_SCAN_BINARY] = derived("file_exec_arp_scan")

    assert await client.arp_scan("br-lan", ["192.168.77.240"])
    await client.arp_scan("br-lan", ["192.168.77.240"])

    # The command that ran is kept: the second scan goes straight to it.
    assert exec_commands(router) == [ARP_SCAN, ARP_SCAN_BINARY, ARP_SCAN_BINARY]


async def test_arp_scan_tries_the_wrapper_again_after_login(
    client: UbusClient, router: Router
) -> None:
    router.replies["file", "exec", ARP_SCAN] = derived("file_exec_not_installed")
    router.replies["file", "exec", ARP_SCAN_BINARY] = derived("file_exec_arp_scan")
    await client.arp_scan("br-lan", ["192.168.77.240"])

    router.replies["file", "exec", ARP_SCAN] = derived("file_exec_arp_scan")
    await client.login()
    await client.arp_scan("br-lan", ["192.168.77.240"])

    assert exec_commands(router) == [ARP_SCAN, ARP_SCAN_BINARY, ARP_SCAN]


async def test_arp_scan_retries_when_the_kept_command_stops_working(
    client: UbusClient, router: Router
) -> None:
    router.replies["file", "exec", ARP_SCAN] = derived("file_exec_not_installed")
    router.replies["file", "exec", ARP_SCAN_BINARY] = derived("file_exec_arp_scan")
    await client.arp_scan("br-lan", ["192.168.77.240"])

    # The router was set up again: the wrapper exists, arp-scan is denied.
    router.replies["file", "exec", ARP_SCAN] = derived("file_exec_arp_scan")
    router.replies["file", "exec", ARP_SCAN_BINARY] = derived("file_exec_denied")
    assert await client.arp_scan("br-lan", ["192.168.77.240"])

    assert exec_commands(router) == [ARP_SCAN, ARP_SCAN_BINARY, ARP_SCAN_BINARY, ARP_SCAN]


async def test_arp_scan_wrapper_without_arp_scan(client: UbusClient, router: Router) -> None:
    # The wrapper is installed but arp-scan is not: not an ACL problem.
    router.replies["file", "exec", ARP_SCAN] = result(
        0, {"code": 127, "stderr": "aioubus-arp-scan: /usr/bin/arp-scan is not installed\n"}
    )
    with pytest.raises(UbusArpScanUnavailableError):
        await client.arp_scan("br-lan", ["192.168.77.240"])
    assert exec_commands(router) == [ARP_SCAN]


async def test_arp_scan_wrapper_missing_and_binary_denied(
    client: UbusClient, router: Router
) -> None:
    router.replies["file", "exec", ARP_SCAN] = derived("file_exec_not_installed")
    with pytest.raises(UbusPermissionError):
        await client.arp_scan("br-lan", ["192.168.77.240"])


async def test_arp_scan_no_targets(client: UbusClient, ubus: FakeUbus, router: Router) -> None:
    assert await client.arp_scan("br-lan", []) == {}
    assert ubus.requests == []


@pytest.mark.parametrize(
    ("interface", "targets", "retry"),
    [
        ("-I", ["10.0.0.1"], 2),
        ("br lan", ["10.0.0.1"], 2),
        ("a-very-long-interface", ["10.0.0.1"], 2),
        ("br-lan", ["10.0.0.1; reboot"], 2),
        ("br-lan", ["fe80::1"], 2),
        ("br-lan", ["--localnet"], 2),
        ("br-lan", ["10.0.0.1"], 11),
        ("br-lan", ["10.0.0.1"], -1),
    ],
)
async def test_arp_scan_rejects_bad_input(
    client: UbusClient,
    ubus: FakeUbus,
    router: Router,
    interface: str,
    targets: list[str],
    retry: int,
) -> None:
    with pytest.raises(ValueError, match=r"."):
        await client.arp_scan(interface, targets, retry=retry)
    assert ubus.requests == []


async def test_arp_scan_not_installed(client: UbusClient, router: Router) -> None:
    router.no_arp_scan()
    with pytest.raises(UbusArpScanUnavailableError) as exc:
        await client.arp_scan("br-lan", ["192.168.77.2"])
    assert isinstance(exc.value, UbusNotFoundError)
    assert exc.value.status == 4
    assert isinstance(exc.value.__cause__, UbusNotFoundError)


async def test_arp_scan_without_file_object(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", ARP_SCAN] = body("object_not_found")
    with pytest.raises(UbusObjectNotFoundError) as exc:
        await client.arp_scan("br-lan", ["192.168.77.2"])
    assert not isinstance(exc.value, UbusArpScanUnavailableError)


async def test_arp_scan_denied(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", ARP_SCAN] = derived("file_exec_denied")
    with pytest.raises(UbusPermissionError):
        await client.arp_scan("br-lan", ["192.168.77.2"])


async def test_arp_scan_exit_code(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", ARP_SCAN] = derived("file_exec_failed")
    with pytest.raises(UbusCallError, match=r"exited with code 1: pcap_open_live: br-nope"):
        await client.arp_scan("br-nope", ["192.168.77.2"])

    router.replies["file", "exec", ARP_SCAN] = result(0, {"code": 2})
    with pytest.raises(UbusCallError, match=r"code 2: no stderr"):
        await client.arp_scan("br-lan", ["192.168.77.2"])


async def test_arp_scan_malformed_exec_reply(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", ARP_SCAN] = result(0, {"stdout": ""})
    with pytest.raises(UbusResponseError):
        await client.arp_scan("br-lan", ["192.168.77.2"])


def test_parse_arp_scan_ignores_noise() -> None:
    text = (
        "Interface: br-lan, type: EN10MB\n"
        "10.0.0.2\tAA:BB:CC:DD:EE:02\tVendor Inc.\n"
        "10.0.0.3 aa:bb:cc:dd:ee:03\n"  # space, not tab
        "999.0.0.4\taa:bb:cc:dd:ee:04\n"
        "10.0.0.5\taa:bb:cc:dd:ee:02\n"  # same MAC, second IP
        "10.0.0.6\taa:bb:cc:dd:ee:066\n"
    )
    assert parse_arp_scan(text) == {"aa:bb:cc:dd:ee:02": "10.0.0.2"}


# -- LAN interfaces -------------------------------------------------------


async def test_list_lan_interfaces(client: UbusClient, router: Router) -> None:
    lan = await client.list_lan_interfaces()

    # eth1 is WAN and has no address, lo is loopback; the captured Docker
    # container also has its management network on eth0.
    assert [i.device for i in lan] == ["br-lan", "eth0"]
    assert lan[0].addresses == (ipaddress.IPv4Interface("192.168.77.1/24"),)


async def test_list_lan_interfaces_board_json_fallback(client: UbusClient, router: Router) -> None:
    router.replies["uci", "get", "network"] = body("acl_uci_get_denied_config")
    router.replies["uci", "get", "firewall"] = body("acl_uci_get_denied_config")
    router.replies["luci-rpc", "getNetworkDevices"] = result(
        0,
        {
            "br-lan": {
                "up": True,
                "ipaddrs": [{"address": "192.168.1.1", "netmask": "255.255.255.0"}],
            },
            "eth1": {
                "up": True,
                "ipaddrs": [{"address": "203.0.113.7", "netmask": "255.255.255.0"}],
            },
        },
    )

    lan = await client.list_lan_interfaces()

    # board.json: wan on eth1.
    assert [i.device for i in lan] == ["br-lan"]


async def test_list_lan_interfaces_no_wan_info(client: UbusClient, router: Router) -> None:
    denied = body("acl_uci_get_denied_config")
    router.replies["uci", "get", "network"] = denied
    router.replies["uci", "get", "firewall"] = denied
    router.replies["luci-rpc", "getBoardJSON"] = result(0, {"model": {}})

    assert [i.device for i in await client.list_lan_interfaces()] == ["br-lan", "eth0"]


def test_wan_detection_helpers() -> None:
    def section(name: str, **options: str | tuple[str, ...]) -> UciSection:
        return UciSection(name=name, type="interface", anonymous=False, index=0, options=options)

    interfaces = {
        "wan": section("wan", device="eth0.2", proto="pppoe"),
        "wwan": section("wwan", proto="dhcp"),
        "legacy": section("legacy", ifname="eth1 eth2"),
        "lan": section("lan", device="br-lan", proto="static"),
    }
    zones = {
        "z": UciSection(
            name="z",
            type="zone",
            anonymous=True,
            index=1,
            options={"name": "wan", "network": "wwan legacy"},
        ),
        "l": UciSection(
            name="l",
            type="zone",
            anonymous=True,
            index=0,
            options={"name": "lan", "network": ("lan",)},
        ),
        "n": UciSection(name="n", type="zone", anonymous=True, index=2, options={"name": "wan"}),
    }
    wan = presence.DEFAULT_WAN_INTERFACES | presence.wan_interfaces_from_zones(zones)
    assert presence.wan_devices_from_uci(interfaces, wan) == {
        "wan",
        "eth0.2",
        "pppoe-wan",
        "wwan",
        "dhcp-wwan",
        "legacy",
        "eth1",
        "eth2",
    }

    def board(raw: dict[str, Any]) -> BoardJson:
        return BoardJson(model_id=None, model_name=None, raw=raw)

    assert presence.wan_devices_from_board(board({})) == frozenset()
    assert presence.wan_devices_from_board(
        board({"network": {"wan": {"ifname": "eth0.2"}, "wan6": "bogus"}})
    ) == {"eth0.2"}


def test_lan_interfaces_skips_unusable_addresses() -> None:
    def device(name: str, *addresses: InterfaceAddress, up: bool = True) -> NetworkDevice:
        return NetworkDevice(
            name=name,
            mac=None,
            up=up,
            wireless=False,
            bridge=False,
            devtype=None,
            mtu=None,
            master=None,
            ports=(),
            ipv4_addresses=addresses,
            ipv6_addresses=(),
            carrier=None,
            speed=None,
            stats={},
            raw={},
        )

    devices = {
        "pppoe-wan": device("pppoe-wan", InterfaceAddress("198.51.100.2", "255.255.255.255")),
        "br-guest": device(
            "br-guest",
            InterfaceAddress("10.9.0.1", None),
            InterfaceAddress("bogus", "255.255.255.0"),
            InterfaceAddress("169.254.1.1", "255.255.0.0"),
            InterfaceAddress("10.8.0.1", "255.255.255.0"),
        ),
        "br-down": device("br-down", InterfaceAddress("10.7.0.1", "255.255.255.0"), up=False),
    }
    (guest,) = presence.lan_interfaces(devices, frozenset())
    assert guest == LanInterface("br-guest", (ipaddress.IPv4Interface("10.8.0.1/24"),))
    assert guest.contains(ipaddress.IPv4Address("10.8.0.77"))
    assert not guest.contains(ipaddress.IPv4Address("10.8.0.0"))
    assert not guest.contains(ipaddress.IPv4Address("10.8.0.255"))
    assert not guest.contains(ipaddress.IPv4Address("10.9.0.5"))

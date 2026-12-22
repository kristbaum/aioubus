"""iwinfo, file exec (arp-scan, neighbour table), LAN detection and get_presence()."""

import ipaddress
import json
from typing import Any

import pytest
from conftest import TOKEN_1, FakeUbus, body, derived, login_body, result, rpc_error

from aioubus import (
    CapabilityReason,
    InterfaceAddress,
    LanInterface,
    Neighbor,
    NetworkDevice,
    PresenceInput,
    PresenceSource,
    PresentClient,
    SourceStatus,
    UbusArpScanUnavailableError,
    UbusAuthenticationError,
    UbusCallError,
    UbusClient,
    UbusConnectionError,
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
from aioubus._acl import SessionAcl
from aioubus.models import BoardJson, UciSection

HWSIM = "openwrt-25.12.5-hwsim"
WIFI_MAC = "02:5a:3c:b2:00:02"
ANNA = "02:42:c0:a8:4d:11"
NOHOST = "02:42:c0:a8:4d:12"
PI = "b8:27:eb:12:ab:cd"

type Key = tuple[str, ...]


class Router:
    """Answers each request by object/procedure, so concurrent calls work."""

    def __init__(self) -> None:
        self.replies: dict[Key, str] = {
            ("session", "login"): login_body(),
            ("luci-rpc", "getWirelessDevices"): body("luci_getWirelessDevices", HWSIM),
            ("luci-rpc", "getNetworkDevices"): body("luci_getNetworkDevices"),
            ("luci-rpc", "getHostHints"): body("luci_getHostHints"),
            ("luci-rpc", "getDHCPLeases"): body("luci_getDHCPLeases_family4"),
            ("luci-rpc", "getBoardJSON"): body("luci_getBoardJSON"),
            ("uci", "get", "network"): derived("uci_get_network_interface"),
            ("uci", "get", "firewall"): derived("uci_get_firewall_zone"),
            ("iwinfo", "assoclist", "phy0-ap0"): derived("iwinfo_assoclist"),
            ("file", "exec", "/sbin/ip"): derived("file_exec_ip_neigh"),
            ("file", "exec", "/usr/bin/arp-scan"): derived("file_exec_arp_scan"),
            ("list",): body("list_all", HWSIM),
            ("hostapd.phy0-ap0", "get_clients"): body("hostapd_get_clients_phy0-ap0", HWSIM),
        }
        self.calls: list[tuple[Key, dict[str, Any]]] = []

    def __call__(self, request: Any) -> str:
        if request["method"] == "list":
            return self.replies[("list",)]
        _sid, obj, proc, args = request["params"]
        key: Key = (obj, proc)
        if obj == "uci":
            key = (obj, proc, args["config"])
        elif obj == "iwinfo":
            key = (obj, proc, args["device"])
        elif obj == "file":
            key = (obj, proc, args.get("command") or args["path"])
        self.calls.append((key, args))
        return self.replies[key]

    def args_for(self, *key: str) -> list[dict[str, Any]]:
        return [args for k, args in self.calls if k == key]


@pytest.fixture
def router(ubus: FakeUbus) -> Router:
    router = Router()
    ubus.route = router
    return router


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
        "command": "/usr/bin/arp-scan",
        "params": ["-I", "br-lan", "-q", "-x", "--retry=2", "192.168.77.240", "192.168.77.133"],
    }
    # The duplicate reply for .240 is ignored.
    assert replies == {PI: "192.168.77.240", NOHOST: "192.168.77.133"}


async def test_arp_scan_chunks_and_dedupes(client: UbusClient, router: Router) -> None:
    targets = [str(ip) for ip in ipaddress.IPv4Network("10.1.0.0/23").hosts()]  # 510
    await client.arp_scan("eth0.10", [*targets, targets[0]], retry=0)

    calls = router.args_for("file", "exec", "/usr/bin/arp-scan")
    assert [len(c["params"]) - 5 for c in calls] == [256, 254]
    assert calls[0]["params"][:5] == ["-I", "eth0.10", "-q", "-x", "--retry=0"]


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
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_not_installed")
    with pytest.raises(UbusArpScanUnavailableError) as exc:
        await client.arp_scan("br-lan", ["192.168.77.2"])
    assert isinstance(exc.value, UbusNotFoundError)
    assert exc.value.status == 4
    assert isinstance(exc.value.__cause__, UbusNotFoundError)


async def test_arp_scan_without_file_object(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = body("object_not_found")
    with pytest.raises(UbusObjectNotFoundError) as exc:
        await client.arp_scan("br-lan", ["192.168.77.2"])
    assert not isinstance(exc.value, UbusArpScanUnavailableError)


async def test_arp_scan_denied(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_denied")
    with pytest.raises(UbusPermissionError):
        await client.arp_scan("br-lan", ["192.168.77.2"])


async def test_arp_scan_exit_code(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_failed")
    with pytest.raises(UbusCallError, match=r"exited with code 1: pcap_open_live: br-nope"):
        await client.arp_scan("br-nope", ["192.168.77.2"])

    router.replies["file", "exec", "/usr/bin/arp-scan"] = result(0, {"code": 2})
    with pytest.raises(UbusCallError, match=r"code 2: no stderr"):
        await client.arp_scan("br-lan", ["192.168.77.2"])


async def test_arp_scan_malformed_exec_reply(client: UbusClient, router: Router) -> None:
    router.replies["file", "exec", "/usr/bin/arp-scan"] = result(0, {"stdout": ""})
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


# -- capabilities and ACL-aware skipping ------------------------------------

# The ACL from Home Assistant's docs before aioubus 0.6, as rpcd reports it.
OLD_DOCS_ACLS = {
    "access-group": {"hass": ["read"], "unauthenticated": ["read"]},
    "ubus": {
        "hostapd.*": ["get_clients"],
        "uci": ["get"],
        "dhcp": ["ipv4leases"],
        "file": ["read"],
        "session": ["access", "login"],
    },
    "file": {"/tmp/dhcp.leases": ["read"]},
}


def login_with_acls(acls: dict[str, Any]) -> str:
    data = json.loads(login_body())
    data["result"][1]["acls"] = acls
    return json.dumps(data)


def called(router: Router) -> set[Key]:
    return {key for key, _ in router.calls}


def test_session_acl_matching() -> None:
    acl = SessionAcl({"ubus": {"hostapd.*": ("get_clients",), "luci-rpc": ("get*",)}})
    assert acl.allows("hostapd.phy0-ap0", "get_clients")
    assert not acl.allows("hostapd.phy0-ap0", "del_client")
    assert acl.allows("luci-rpc", "getHostHints")
    assert not acl.allows("iwinfo", "assoclist")
    # Without a ubus scope there is nothing to go by: let the server decide.
    assert SessionAcl({}).allows("iwinfo", "assoclist")


async def test_presence_old_docs_acl_skips_denied_calls(
    client: UbusClient, ubus: FakeUbus, router: Router
) -> None:
    router.replies["session", "login"] = login_with_acls(OLD_DOCS_ACLS)
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = body("file_read_leases")

    result_ = await client.get_presence()

    # Nothing the ACL denies was sent, so there was no re-login.
    logins = [
        r for r in ubus.requests if r.get("params", [None, None])[1:3] == ["session", "login"]
    ]
    assert len(logins) == 1
    assert not {k for k in called(router) if k[0] in {"luci-rpc", "iwinfo"}}
    assert ("file", "exec", "/sbin/ip") not in called(router)
    assert ("file", "exec", "/usr/bin/arp-scan") not in called(router)
    # Wi-Fi through hostapd; the denied `uci get dhcp` is skipped too.
    assert result_.wifi_available
    assert result_.clients
    assert all(c.sources == {"wifi"} for c in result_.clients.values())
    status = result_.status
    assert status.sources == {
        PresenceSource.WIFI: SourceStatus(CapabilityReason.OK),
        PresenceSource.ARP: SourceStatus(CapabilityReason.ACL_DENIED),
        PresenceSource.NEIGHBOR: SourceStatus(CapabilityReason.ACL_DENIED),
    }
    assert status.inputs[PresenceInput.HOST_HINTS].reason is CapabilityReason.ACL_DENIED
    assert status.inputs[PresenceInput.NETWORK_DEVICES].reason is CapabilityReason.ACL_DENIED
    assert not status.sources[PresenceSource.ARP].usable


async def test_presence_status_all_ok(client: UbusClient, router: Router) -> None:
    status = (await client.get_presence()).status

    assert all(s.reason is CapabilityReason.OK for s in status.sources.values())
    assert set(status.sources) == set(PresenceSource)
    assert set(status.inputs) == set(PresenceInput)


async def test_presence_wifi_only(client: UbusClient, router: Router) -> None:
    result_ = await client.get_presence(sources=["wifi"])

    assert set(result_.status.sources) == {PresenceSource.WIFI}
    assert set(result_.status.inputs) == {PresenceInput.HOST_HINTS, PresenceInput.DHCP_LEASES}
    assert not {k for k in called(router) if k[0] == "file"}
    assert ("luci-rpc", "getNetworkDevices") not in called(router)
    assert set(result_.clients) == {WIFI_MAC}
    assert not result_.arp_scan_available


async def test_presence_lan_only(client: UbusClient, router: Router) -> None:
    result_ = await client.get_presence(sources={PresenceSource.ARP, PresenceSource.NEIGHBOR})

    assert ("luci-rpc", "getWirelessDevices") not in called(router)
    assert not result_.wifi_available
    assert WIFI_MAC not in result_.clients
    assert {ANNA, NOHOST, PI} <= set(result_.clients)


async def test_presence_rejects_empty_sources(client: UbusClient) -> None:
    with pytest.raises(ValueError, match="sources"):
        await client.get_presence(sources=())
    with pytest.raises(ValueError, match="bluetooth"):
        await client.get_presence(sources=["bluetooth"])


async def test_presence_status_reasons(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getWirelessDevices"] = result(4)
    router.replies["file", "exec", "/usr/bin/arp-scan"] = derived("file_exec_not_installed")
    router.replies["file", "exec", "/sbin/ip"] = derived("file_exec_denied")

    status = (await client.get_presence()).status

    assert status.sources[PresenceSource.WIFI].reason is CapabilityReason.NOT_APPLICABLE
    assert status.sources[PresenceSource.ARP] == SourceStatus(
        CapabilityReason.NOT_INSTALLED, package="arp-scan"
    )
    assert status.sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.ACL_DENIED


async def test_presence_status_missing_network_devices(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getNetworkDevices"] = result(4)

    result_ = await client.get_presence()

    missing = frozenset({PresenceInput.NETWORK_DEVICES})
    expected = SourceStatus(CapabilityReason.MISSING_DEPENDENCY, missing=missing)
    assert result_.status.sources[PresenceSource.ARP] == expected
    assert result_.status.sources[PresenceSource.NEIGHBOR] == expected
    assert result_.status.inputs[PresenceInput.NETWORK_DEVICES] == SourceStatus(
        CapabilityReason.NOT_INSTALLED, package="rpcd-mod-luci"
    )
    assert result_.arp_scan_available  # arp-scan itself ran (--version)


async def test_presence_status_no_targets(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getHostHints"] = result(6)
    router.replies["luci-rpc", "getDHCPLeases"] = result(0, {})
    router.replies["file", "exec", "/sbin/ip"] = derived("file_exec_no_output")
    router.replies["file", "exec", "/usr/bin/arp-scan"] = result(
        0, {"code": 0, "stdout": "arp-scan 1.10.0\n"}
    )
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = result(4)
    router.replies["dhcp", "ipv4leases"] = result(3)

    status = (await client.get_presence()).status

    assert status.sources[PresenceSource.ARP] == SourceStatus(
        CapabilityReason.NO_TARGETS, missing=frozenset({PresenceInput.HOST_HINTS})
    )
    assert status.sources[PresenceSource.ARP].usable


async def test_presence_status_wifi_denied(client: UbusClient, router: Router) -> None:
    acls = json.loads(login_body())["result"][1]["acls"]
    del acls["ubus"]["iwinfo"]
    del acls["ubus"]["hostapd.*"]
    router.replies["session", "login"] = login_with_acls(acls)

    result_ = await client.get_presence()

    assert result_.status.sources[PresenceSource.WIFI].reason is CapabilityReason.ACL_DENIED
    assert not result_.wifi_available
    assert not {k for k in called(router) if k[0] in {"iwinfo", "hostapd.phy0-ap0"}}


async def test_presence_status_malformed_wifi(client: UbusClient, router: Router) -> None:
    router.replies["iwinfo", "assoclist", "phy0-ap0"] = result(0, {"results": "nope"})
    router.replies["hostapd.phy0-ap0", "get_clients"] = result(6)

    status = (await client.get_presence()).status

    assert status.sources[PresenceSource.WIFI].reason is CapabilityReason.ERROR


async def test_presence_refreshes_acl_after_denials(
    client: UbusClient, ubus: FakeUbus, router: Router
) -> None:
    router.replies["session", "login"] = login_with_acls(OLD_DOCS_ACLS)
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = body("file_read_leases")

    def logins() -> int:
        return sum(
            r.get("params", [None, None])[1:3] == ["session", "login"] for r in ubus.requests
        )

    await client.get_presence()
    await client.get_presence()
    assert logins() == 1  # skipping is free

    client._login_at -= 601  # pretend the login is old
    await client.get_presence()
    assert logins() == 2  # one re-login to pick up a changed ACL


async def test_check_capabilities(client: UbusClient, ubus: FakeUbus, router: Router) -> None:
    acls = json.loads(login_body())["result"][1]["acls"]
    del acls["ubus"]["luci-rpc"]
    router.replies["session", "login"] = login_with_acls(acls)
    listing = json.loads(body("list_all", HWSIM))
    listing["result"].remove("luci-rpc")
    router.replies["list",] = json.dumps(listing)
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = body("file_read_leases")

    caps = await client.check_capabilities()

    # luci-rpc is denied *and* absent from `list`: install it, not an ACL problem.
    luci = SourceStatus(CapabilityReason.NOT_INSTALLED, package="rpcd-mod-luci")
    assert caps.inputs[PresenceInput.HOST_HINTS] == luci
    assert caps.inputs[PresenceInput.NETWORK_DEVICES] == luci
    assert caps.sources[PresenceSource.WIFI].reason is CapabilityReason.OK  # via hostapd
    missing = frozenset({PresenceInput.NETWORK_DEVICES})
    assert caps.sources[PresenceSource.ARP] == SourceStatus(
        CapabilityReason.MISSING_DEPENDENCY, missing=missing
    )
    # No scan, only a probe; and a fresh login first.
    assert router.args_for("file", "exec", "/usr/bin/arp-scan") == [
        {"command": "/usr/bin/arp-scan", "params": ["--version"]}
    ]
    assert ubus.requests[0]["params"][1:3] == ["session", "login"]


async def test_check_capabilities_denied_but_installed(client: UbusClient, router: Router) -> None:
    router.replies["session", "login"] = login_with_acls(OLD_DOCS_ACLS)
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = body("file_read_leases")

    caps = await client.check_capabilities()

    assert caps.inputs[PresenceInput.HOST_HINTS].reason is CapabilityReason.ACL_DENIED
    assert caps.sources[PresenceSource.ARP].reason is CapabilityReason.ACL_DENIED

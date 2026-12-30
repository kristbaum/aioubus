"""IPv6-only clients and networks: neighbour table and LAN detection."""

import ipaddress
import json
from typing import Any

from conftest import FakeUbus, derived, result
from router_fake import ANNA, NOHOST, Router

from aioubus import (
    CapabilityReason,
    HostHint,
    LanInterface,
    Neighbor,
    PresenceSource,
    PresentClient,
    SourceStatus,
    UbusClient,
)
from aioubus import _presence as presence

PHONE = "02:00:00:00:06:01"
TABLET = "02:00:00:00:06:02"
ROUTER_V6 = "fd00:aa::1"
IP6 = ("file", "exec", "/sbin/ip", "-6")


def executed(stdout: str = "", code: int = 0, stderr: str = "") -> str:
    return result(0, {"code": code, "stdout": stdout, "stderr": stderr})


def add_ipv6(router: Router, *, ipv4: bool = True) -> None:
    """Give the fake router's LAN (and its uplink) IPv6; optionally drop IPv4."""
    data = json.loads(router.replies["luci-rpc", "getNetworkDevices"])
    devices: dict[str, Any] = data["result"][1]
    mask = "ffff:ffff:ffff:ffff::"
    for name, address in (("br-lan", ROUTER_V6), ("eth1", "2001:db8::2")):
        devices[name]["ip6addrs"] = [
            {"address": address, "netmask": mask},
            {"address": "fe80::1", "netmask": mask},
        ]
    if not ipv4:
        for device in devices.values():
            device["ipaddrs"] = []
    router.replies["luci-rpc", "getNetworkDevices"] = json.dumps(data)


async def test_ipv6_only_client(client: UbusClient, router: Router) -> None:
    add_ipv6(router)
    router.replies[IP6] = executed(
        f"fd00:aa::61 dev br-lan lladdr {PHONE} REACHABLE\n"
        f"fd00:aa::10 dev br-lan lladdr {ANNA} REACHABLE\n"
        f"fd00:aa::62 dev br-lan lladdr {TABLET} STALE\n"
        "2001:db8::1 dev eth1 lladdr 02:00:00:00:06:ff router REACHABLE\n"  # the ISP
    )

    result_ = await client.get_presence()

    assert TABLET not in result_.clients  # idle
    assert "02:00:00:00:06:ff" not in result_.clients
    assert result_.clients[PHONE].sources == {"neighbor"}
    assert result_.clients[PHONE].ip_address == "fd00:aa::61"
    # A dual-stack client keeps its IPv4 address.
    assert result_.clients[ANNA].ip_address == "192.168.77.132"


async def test_lan_without_ipv4(client: UbusClient, router: Router) -> None:
    add_ipv6(router, ipv4=False)
    router.replies["luci-rpc", "getHostHints"] = result(0, {PHONE: {"ip6addrs": ["fd00:aa::61"]}})
    router.replies["luci-rpc", "getDHCPLeases"] = result(
        0,
        {
            "dhcp_leases": [],
            "dhcp6_leases": [
                {"ip6addr": "fd00:aa::61", "macaddr": PHONE, "hostname": "phone", "expires": 60}
            ],
        },
    )
    router.replies["file", "exec", "/sbin/ip"] = derived("file_exec_no_output")
    router.replies[IP6] = executed(f"fd00:aa::61 dev br-lan lladdr {PHONE} REACHABLE\n")

    result_ = await client.get_presence(sources=["arp", "neighbor"])

    assert dict(result_.clients) == {
        PHONE: PresentClient(PHONE, "fd00:aa::61", frozenset({"neighbor"}), "br-lan", "phone")
    }
    # No IPv4 address to scan is no fault, and `neighbor` works.
    assert result_.status.sources[PresenceSource.ARP] == SourceStatus(CapabilityReason.NO_TARGETS)
    assert result_.status.sources[PresenceSource.NEIGHBOR].usable
    (lan,) = await client.list_lan_interfaces()
    assert lan == LanInterface("br-lan", (), (ipaddress.IPv6Interface(f"{ROUTER_V6}/64"),))


async def test_ipv6_only_device_needs_known_wan(client: UbusClient, router: Router) -> None:
    # Without WAN detection the uplink would pass as a LAN, and the ISP's
    # router as a client.
    add_ipv6(router, ipv4=False)
    router.replies["uci", "get", "network"] = result(6)
    router.replies["luci-rpc", "getBoardJSON"] = result(6)
    router.replies[IP6] = executed(f"2001:db8::1 dev eth1 lladdr {TABLET} REACHABLE\n")

    assert TABLET not in (await client.get_presence()).clients


async def test_setup_from_before_ipv6(client: UbusClient, ubus: FakeUbus, router: Router) -> None:
    # An older ACL lacks the IPv6 command: IPv4 works as before, no re-login.
    add_ipv6(router)
    router.replies[IP6] = result(6)

    result_ = await client.get_presence()

    assert result_.status.sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.OK
    assert result_.clients[ANNA].sources == {"neighbor"}
    assert sum(r["params"][1:3] == ["session", "login"] for r in ubus.requests) == 1


async def test_ipv4_neighbors_denied_ipv6_allowed(client: UbusClient, router: Router) -> None:
    add_ipv6(router)
    router.replies["file", "exec", "/sbin/ip"] = result(6)
    router.replies[IP6] = executed(f"fd00:aa::61 dev br-lan lladdr {PHONE} REACHABLE\n")

    result_ = await client.get_presence()

    assert result_.status.sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.ACL_DENIED
    assert PHONE in result_.clients


async def test_arp_only_reads_no_ipv6(client: UbusClient, router: Router) -> None:
    await client.get_presence(sources=["arp"])
    assert not router.args_for(*IP6)


def test_known_ips_prefers_reachable_global_addresses() -> None:
    neighbors = [
        Neighbor("fe80::1", "br-lan", PHONE, "REACHABLE"),
        Neighbor("fd00:aa::1", "br-lan", PHONE, "STALE"),
        Neighbor("fd00:aa::2", "br-lan", PHONE, "REACHABLE"),
        Neighbor("fe80::2", "br-lan", TABLET, "STALE"),
        Neighbor("fd00:aa::3", "br-lan", NOHOST, "REACHABLE"),
    ]
    hints = {NOHOST: HostHint(NOHOST, ("192.168.77.133",), ("bogus",), None)}
    assert presence.known_ips(hints, (), neighbors) == {
        PHONE: "fd00:aa::2",
        TABLET: "fe80::2",
        NOHOST: "192.168.77.133",
    }

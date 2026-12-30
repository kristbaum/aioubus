"""IPv6-only clients and networks: neighbour table, ping, LAN detection."""

import ipaddress
import json
from typing import Any

import pytest
from conftest import derived, result
from router_fake import ANNA, NOHOST, PING, Router

from aioubus import (
    CapabilityReason,
    HostHint,
    LanInterface,
    Neighbor,
    PresenceInput,
    PresenceSource,
    PresentClient,
    SourceStatus,
    UbusCallError,
    UbusClient,
    UbusNotFoundError,
    UbusPermissionError,
    parse_ping_scan,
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


async def test_ipv6_only_client_is_pinged(client: UbusClient, router: Router) -> None:
    add_ipv6(router)
    router.replies[IP6] = executed(
        f"fd00:aa::61 dev br-lan lladdr {PHONE} STALE\n"
        f"fe80::61 dev br-lan lladdr {PHONE} STALE\n"
        f"fd00:aa::99 dev br-lan lladdr {NOHOST} STALE\n"  # has IPv4: ARP-scanned
        "2001:db8::1 dev eth1 lladdr 02:00:00:00:06:ff router REACHABLE\n"  # the ISP
        "fd00:aa::77 dev br-lan  FAILED\n"
    )
    router.replies["file", "exec", PING] = executed(
        f"reply fe80::61\nfe80::61 dev br-lan lladdr {PHONE} DELAY\n"
    )

    result_ = await client.get_presence()

    (ping,) = router.args_for("file", "exec", PING)
    assert ping["params"] == ["-I", "br-lan", "fe80::61", "fd00:aa::61"]
    assert result_.clients[PHONE] == PresentClient(
        PHONE, "fd00:aa::61", frozenset({"ping"}), "br-lan"
    )
    assert "02:00:00:00:06:ff" not in result_.clients
    assert result_.status.sources[PresenceSource.PING].reason is CapabilityReason.OK


async def test_reachable_over_ipv6_needs_no_ping(client: UbusClient, router: Router) -> None:
    add_ipv6(router)
    router.replies[IP6] = executed(
        f"fd00:aa::61 dev br-lan lladdr {PHONE} REACHABLE\n"
        f"fd00:aa::10 dev br-lan lladdr {ANNA} REACHABLE\n"
    )

    result_ = await client.get_presence()

    assert router.args_for("file", "exec", PING) == []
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
    router.replies["file", "exec", PING] = executed(
        f"reply fd00:aa::61\nfd00:aa::61 dev br-lan lladdr {PHONE} DELAY\n"
    )

    result_ = await client.get_presence(sources=["arp", "neighbor", "ping"])

    assert dict(result_.clients) == {
        PHONE: PresentClient(PHONE, "fd00:aa::61", frozenset({"ping"}), "br-lan", "phone")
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


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (result(4), CapabilityReason.NOT_INSTALLED),
        (result(6), CapabilityReason.ACL_DENIED),
        (executed(code=2, stderr="refused"), CapabilityReason.ERROR),
    ],
)
async def test_setup_from_before_ipv6(
    client: UbusClient, router: Router, reply: str, reason: CapabilityReason
) -> None:
    # Older setups lack the wrapper and the ACL entries: IPv4 works as before.
    add_ipv6(router)
    router.replies["luci-rpc", "getHostHints"] = result(0, {PHONE: {"ip6addrs": ["fd00:aa::61"]}})
    router.replies[IP6] = result(6)
    router.replies["file", "exec", PING] = reply

    result_ = await client.get_presence()

    assert result_.status.sources[PresenceSource.PING] == SourceStatus(reason)
    assert result_.status.sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.OK
    assert result_.clients[ANNA].sources == {"neighbor"}
    assert PHONE not in result_.clients
    assert (await client.check_capabilities()).sources[PresenceSource.PING].reason is reason
    assert router.args_for("file", "exec", PING)[-1]["params"] == ["--check"]


async def test_ipv4_neighbors_denied_ipv6_allowed(client: UbusClient, router: Router) -> None:
    add_ipv6(router)
    router.replies["file", "exec", "/sbin/ip"] = result(6)
    router.replies[IP6] = executed(f"fd00:aa::61 dev br-lan lladdr {PHONE} REACHABLE\n")

    result_ = await client.get_presence()

    assert result_.status.sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.ACL_DENIED
    assert PHONE in result_.clients


async def test_ping_without_network_devices(client: UbusClient, router: Router) -> None:
    router.replies["luci-rpc", "getNetworkDevices"] = result(4)

    status = (await client.check_capabilities()).sources[PresenceSource.PING]

    assert status == SourceStatus(
        CapabilityReason.MISSING_DEPENDENCY, missing=frozenset({PresenceInput.NETWORK_DEVICES})
    )


async def test_arp_only_reads_no_ipv6(client: UbusClient, router: Router) -> None:
    await client.get_presence(sources=["arp"])
    assert not router.args_for(*IP6)
    assert not router.args_for("file", "exec", PING)


async def test_ping_scan_chunks_and_errors(client: UbusClient, router: Router) -> None:
    targets = [f"fd00:aa::{i:x}" for i in range(1, 101)]
    assert await client.ping_scan("br-lan", [*targets, targets[0]]) == {}
    calls = router.args_for("file", "exec", PING)
    assert [len(c["params"]) - 2 for c in calls] == [64, 36]

    for interface, target in (
        ("-x", "fe80::1"),
        ("br-lan", "192.168.1.1"),
        ("br-lan", "fe80::1%br-lan"),
        ("br-lan", "::ffff:192.168.1.1"),
    ):
        with pytest.raises(ValueError, match=r"invalid|IPv6|Expected|Address|At least"):
            await client.ping_scan(interface, [target])
    errors: tuple[tuple[str, type[Exception]], ...] = (
        (result(4), UbusNotFoundError),
        (result(6), UbusPermissionError),
        (executed(code=2, stderr="refused"), UbusCallError),
    )
    for reply, error in errors:
        router.replies["file", "exec", PING] = reply
        with pytest.raises(error):
            await client.ping_scan("br-lan", ["fe80::1"])


def test_parse_ping_scan() -> None:
    text = (
        "reply fd00:aa::1\nreply bogus\nreply fd00:aa::4\n"
        f"fd00:aa::1 dev br-lan lladdr {PHONE} DELAY\n"
        f"fe80::1 dev br-lan lladdr {PHONE} REACHABLE\n"  # same MAC, first one wins
        # Drops pings, but answered the router's neighbour solicitation.
        f"fd00:aa::2 dev br-lan lladdr {TABLET} REACHABLE\n"
        "fd00:aa::3 dev br-lan lladdr 02:00:00:00:06:03 DELAY\n"  # silent
        "fd00:aa::4 dev br-lan  FAILED\n"  # no MAC
        "fd00:aa::5 dev br-lan lladdr 02:00:00:00:06:05 REACHABLE\n"  # not asked for
    )
    targets = {"fd00:aa::1", "fe80::1", "fd00:aa::2", "fd00:aa::3", "fd00:aa::4"}
    assert parse_ping_scan(text, targets) == {PHONE: "fd00:aa::1", TABLET: "fd00:aa::2"}


def test_ping_targets_limits_addresses_per_mac() -> None:
    lan = (LanInterface("br-lan", (), (ipaddress.IPv6Interface("fd00:aa::1/64"),)),)
    neighbors = [Neighbor(f"fd00:aa::{i}", "br-lan", PHONE, "STALE") for i in range(10, 16)]
    neighbors.append(Neighbor("fe80::1", "br-lan", PHONE, "STALE"))
    neighbors.append(Neighbor("fe80::2", "eth1", TABLET, "STALE"))
    hints = {TABLET: HostHint(TABLET, (), ("fe80::2", "bogus", "2001:db8::9"), None)}
    assert presence.ping_targets(lan, hints, neighbors, frozenset()) == {
        "br-lan": ("fe80::1", "fd00:aa::10", "fd00:aa::11", "fd00:aa::12")
    }
    assert presence.ping_targets(lan, hints, neighbors, frozenset({PHONE})) == {}

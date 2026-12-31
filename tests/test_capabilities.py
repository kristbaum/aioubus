"""ACL-aware skipping, Presence.status and check_capabilities()."""

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeUbus, body, derived, login_body, result
from router_fake import ANNA, ARP_SCAN, HWSIM, NOHOST, PI, WIFI_MAC, Key, Router

from aioubus import (
    CapabilityReason,
    PresenceInput,
    PresenceSource,
    SourceStatus,
    UbusClient,
)
from aioubus._acl import SessionAcl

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


ROOT = Path(__file__).resolve().parent.parent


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
    # A reported ACL without a ubus scope grants nothing ("acls": {} from rpcd).
    assert not SessionAcl({}).allows("iwinfo", "assoclist")
    # No ACL in the login reply at all: nothing to go by, let the server decide.
    assert SessionAcl({}, reported=False).allows("iwinfo", "assoclist")


async def test_presence_without_any_grant_sends_nothing_denied(
    client: UbusClient, ubus: FakeUbus, router: Router
) -> None:
    # A login whose ACL groups don't exist (rpcd-acl-aioubus removed, login
    # kept) gets "acls": {}. Nothing is granted, so nothing may be sent: each
    # rejected call (-32002) would cost a re-login.
    router.replies["session", "login"] = login_with_acls({})

    for _ in range(2):
        result_ = await client.get_presence()

    logins = [
        r for r in ubus.requests if r.get("params", [None, None])[1:3] == ["session", "login"]
    ]
    assert len(logins) == 1
    assert not result_.clients
    assert all(s.reason is CapabilityReason.ACL_DENIED for s in result_.status.sources.values()), (
        result_.status
    )


async def test_login_without_acls_lets_the_server_decide(
    client: UbusClient, ubus: FakeUbus, router: Router
) -> None:
    data = json.loads(login_body())
    del data["result"][1]["acls"]
    router.replies["session", "login"] = json.dumps(data)

    status = (await client.get_presence()).status

    assert status.sources[PresenceSource.NEIGHBOR].reason is CapabilityReason.OK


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
    assert ("file", "exec", ARP_SCAN) not in called(router)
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
    router.no_arp_scan()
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
    router.replies["file", "exec", ARP_SCAN] = result(0, {"code": 0, "stdout": "arp-scan 1.10.0\n"})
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


async def test_presence_with_the_documented_acl(
    client: UbusClient, ubus: FakeUbus, router: Router
) -> None:
    # openwrt/setup.sh's ACL leaves out getWirelessDevices (it returns the
    # Wi-Fi keys): the AP interfaces come from the hostapd objects instead.
    acl = json.loads((ROOT / "openwrt/rpcd-acl-aioubus/files/aioubus.json").read_text())
    granted = acl["aioubus"]["read"]
    # rpcd reports the uci scope as {config: [permissions]}.
    granted["uci"] = {config: ["read"] for config in granted["uci"]}
    router.replies["session", "login"] = login_with_acls(granted)

    result_ = await client.get_presence()

    assert ("luci-rpc", "getWirelessDevices") not in called(router)
    assert ("iwinfo", "assoclist", "phy0-ap0") in called(router)
    assert result_.wifi_available
    assert WIFI_MAC in result_.clients
    status = result_.status
    assert all(s.reason is CapabilityReason.OK for s in status.sources.values()), status
    # Nothing counted as denied: no periodic re-login to refresh the ACL.
    client._login_at -= 601
    await client.get_presence()
    logins = [r for r in ubus.requests if r.get("params", [None])[1:3] == ["session", "login"]]
    assert len(logins) == 1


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
    assert router.args_for("file", "exec", ARP_SCAN) == [
        {"command": ARP_SCAN, "params": ["--version"]}
    ]
    assert ubus.requests[0]["params"][1:3] == ["session", "login"]


async def test_check_capabilities_denied_but_installed(client: UbusClient, router: Router) -> None:
    router.replies["session", "login"] = login_with_acls(OLD_DOCS_ACLS)
    router.replies["uci", "get", "dhcp"] = result(6)
    router.replies["file", "read", "/tmp/dhcp.leases"] = body("file_read_leases")

    caps = await client.check_capabilities()

    assert caps.inputs[PresenceInput.HOST_HINTS].reason is CapabilityReason.ACL_DENIED
    assert caps.sources[PresenceSource.ARP].reason is CapabilityReason.ACL_DENIED


async def test_acl_lost_during_a_session_costs_one_relogin(
    client: UbusClient, ubus: FakeUbus, router: Router
) -> None:
    # The ACL group disappears while the client is logged in (`apk del
    # rpcd-acl-aioubus`): every call is rejected from then on, but the first
    # re-login already reports that nothing is granted any more.
    assert (await client.get_presence()).clients
    granted = ubus.route
    assert granted is not None

    def revoked(request: Any) -> str:
        if request["method"] == "list" or request["params"][1:3] == ["session", "login"]:
            return granted(request)
        return json.dumps(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "Access denied"}}
        )

    ubus.route = revoked
    router.replies["session", "login"] = login_with_acls({})
    ubus.requests.clear()

    def logins() -> int:
        return sum(
            r.get("params", [None, None])[1:3] == ["session", "login"] for r in ubus.requests
        )

    presence = await client.get_presence()
    assert logins() == 1
    assert not presence.clients
    assert all(s.reason is CapabilityReason.ACL_DENIED for s in presence.status.sources.values()), (
        presence.status
    )

    await client.get_presence()
    assert logins() == 1

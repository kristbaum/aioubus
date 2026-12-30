"""Tests against a real OpenWrt device. Skipped unless configured.

    AIOUBUS_LIVE_URL=http://192.168.1.1/ubus \\
    AIOUBUS_LIVE_PASSWORD=... \\
    [AIOUBUS_LIVE_USERNAME=root] \\
    [AIOUBUS_LIVE_STOCK_PASSWORD=... [AIOUBUS_LIVE_STOCK_USERNAME=root]] \\
    [AIOUBUS_LIVE_ACL_USER=hass AIOUBUS_LIVE_ACL_PASSWORD=...] \\
    [AIOUBUS_LIVE_NO_LUCI_USER=hass AIOUBUS_LIVE_NO_LUCI_PASSWORD=...] \\
    [AIOUBUS_LIVE_LEGACY_USER=olddocs AIOUBUS_LIVE_LEGACY_PASSWORD=...] \\
    [AIOUBUS_LIVE_EXPECT_LAN=mac=name,... AIOUBUS_LIVE_EXPECT_FIXED=mac=name,...] \\
    [AIOUBUS_LIVE_EXPECT_WIFI=mac=name,...] [AIOUBUS_LIVE_EXPECT_IPV6=mac=mode,...] \\
    [AIOUBUS_LIVE_EXPECT_ARP_SCAN=1] [AIOUBUS_LIVE_STOCK_ROOT=1] \\
    [AIOUBUS_LIVE_RECORD=tests/fixtures/openwrt-<version>-lab] \\
    pytest -m live

The checks themselves are in ``lab_scenarios.py``. The ``EXPECT`` variables
list hosts that must be visible on the router: DHCP clients, hosts with a
fixed address (no lease), and Wi-Fi stations. An empty name (``mac=``) means
the router must not know a name for that host. ``AIOUBUS_LIVE_EXPECT_IPV6``
lists LAN hosts with IPv6 by mode (``ll``, ``slaac``, ``temp``, ``dhcp-noname``,
``dhcp:<name>``, see ``Expect.ipv6``); those not listed as DHCP or fixed-IP
hosts are IPv6 only. ``AIOUBUS_LIVE_EXPECT_ARP_SCAN``
asserts that ``arp-scan`` is installed. ``AIOUBUS_LIVE_STOCK_ROOT`` says root
has only the router's own ACL groups (no setup block or package installed),
so root scenarios skip what needs the ``aioubus`` group. The QEMU lab in ``real_test/`` sets
them from its fake devices (``lab.sh test``).

``AIOUBUS_LIVE_STOCK_PASSWORD`` runs the ``stock`` scenarios: root on a router
without the setup block or package and without ``arp-scan``. Set
``AIOUBUS_LIVE_STOCK_ROOT`` too, and not ``AIOUBUS_LIVE_EXPECT_ARP_SCAN``.
``lab.sh test`` hides those files on the lab router for this part.

``AIOUBUS_LIVE_NO_LUCI_USER`` runs the ``noluci`` scenarios: the same account
as ``AIOUBUS_LIVE_ACL_USER``, on a router without ``rpcd-mod-luci``.
``lab.sh test`` hides the module on the lab router for this part.

``AIOUBUS_LIVE_ACL_USER`` is an account created with ``openwrt/setup.sh`` or
the ``rpcd-acl-aioubus`` package;
``AIOUBUS_LIVE_LEGACY_USER`` one with the ACL from Home Assistant's docs
before aioubus 0.6 (``hostapd.*``, ``uci get``, the dnsmasq lease file).

With ``AIOUBUS_LIVE_RECORD`` set, the exchanges of every scenario are written
to ``<dir>/<account>.json`` for ``test_lab_replay.py`` (``lab.sh record``).

HTTPS URLs are tested with certificate verification disabled.
"""

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from lab_recording import Recorder, save
from lab_scenarios import SCENARIOS, Expect, Lab
from yarl import URL

from aioubus import UbusClient

LIVE_URL = os.environ.get("AIOUBUS_LIVE_URL")
RECORD = os.environ.get("AIOUBUS_LIVE_RECORD")


def expected_hosts(var: str) -> dict[str, str]:
    """Parse ``mac=name,mac=name`` from an environment variable."""
    pairs = (item.partition("=") for item in os.environ.get(var, "").split(",") if item)
    return {mac.lower(): name for mac, _, name in pairs}


EXPECT = Expect(
    lan=expected_hosts("AIOUBUS_LIVE_EXPECT_LAN"),
    fixed=expected_hosts("AIOUBUS_LIVE_EXPECT_FIXED"),
    wifi=expected_hosts("AIOUBUS_LIVE_EXPECT_WIFI"),
    ipv6=expected_hosts("AIOUBUS_LIVE_EXPECT_IPV6"),
    arp_scan=bool(os.environ.get("AIOUBUS_LIVE_EXPECT_ARP_SCAN")),
    stock_root=bool(os.environ.get("AIOUBUS_LIVE_STOCK_ROOT")),
)

ACCOUNTS = {
    "root": ("AIOUBUS_LIVE_USERNAME", "AIOUBUS_LIVE_PASSWORD"),
    "stock": ("AIOUBUS_LIVE_STOCK_USERNAME", "AIOUBUS_LIVE_STOCK_PASSWORD"),
    "acl": ("AIOUBUS_LIVE_ACL_USER", "AIOUBUS_LIVE_ACL_PASSWORD"),
    "noluci": ("AIOUBUS_LIVE_NO_LUCI_USER", "AIOUBUS_LIVE_NO_LUCI_PASSWORD"),
    "legacy": ("AIOUBUS_LIVE_LEGACY_USER", "AIOUBUS_LIVE_LEGACY_PASSWORD"),
}

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not LIVE_URL, reason="AIOUBUS_LIVE_URL not set"),
]


def credentials(account: str) -> tuple[str, str]:
    user_var, password_var = ACCOUNTS[account]
    user = os.environ.get(user_var, "root" if account in {"root", "stock"} else "")
    password = os.environ.get(password_var, "")
    if not (user and password):
        pytest.skip(reason=f"{password_var} not set")
    return user, password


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


@pytest.fixture(scope="module")
def recordings() -> Iterator[dict[str, dict[str, list[dict[str, Any]]]]]:
    """Recorded exchanges per account and scenario, written at the end."""
    store: dict[str, dict[str, list[dict[str, Any]]]] = {}
    yield store
    if not RECORD:
        return
    version = os.environ.get("AIOUBUS_LIVE_SOURCE", "a live OpenWrt device")
    for account, scenarios in store.items():
        user, _ = credentials(account)
        save(Path(RECORD) / f"{account}.json", f"recorded from {version}", user, EXPECT, scenarios)


@pytest.mark.parametrize(
    ("account", "name"),
    [(account, name) for account, scenarios in SCENARIOS.items() for name in scenarios],
)
async def test_live(account: str, name: str, recordings: dict[str, Any]) -> None:
    user, password = credentials(account)
    recorder = Recorder()
    try:
        async with (
            aiohttp.ClientSession(trace_configs=[recorder.trace]) as session,
            make_client(user, password, session=session) as client,
        ):
            await SCENARIOS[account][name](Lab(client, EXPECT, recorder.logins))
    finally:
        if RECORD:
            recordings.setdefault(account, {})[name] = recorder.exchanges([password])


async def test_live_session_expiry_relogin() -> None:
    # Live only: it waits for the router to expire the session.
    user, password = credentials("root")
    async with make_client(user, password, session_timeout=2) as client:
        await client.get_system_board()
        generation = client._token_generation
        # Let the session expire on the device, while defeating the client's
        # proactive renewal so the server-side rejection path is exercised.
        await asyncio.sleep(3)
        client._expires_at = float("inf")
        await client.get_system_board()
        assert client._token_generation == generation + 1

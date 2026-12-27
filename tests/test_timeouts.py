"""High-level calls are bounded end to end by ``call_timeout``.

The per-request timeout still bounds single HTTP requests; on top of that,
the composite calls (``get_presence`` and friends) run under one deadline
that starts before their first request, login included.
"""

import time
from collections.abc import Awaitable, Callable

import pytest
from conftest import PASSWORD, TOKEN_1, TOKEN_2, USERNAME, FakeUbus, body, login_body
from router_fake import Router

from aioubus import UbusClient, UbusTimeoutError

# Every routed or queued response takes at least SLOW seconds (a sleep is a
# lower bound, so slow machines only overrun earlier, never later). A fresh
# client needs a login plus at least one more request, so any two of them
# exceed a 0.4s deadline while no single request does.
SLOW = 0.25


def timed(
    ubus: FakeUbus, *, timeout: float = 10.0, call_timeout: float | None = 60.0
) -> UbusClient:
    """A client with its own timeouts, talking to the test server."""
    return UbusClient(
        "127.0.0.1",
        USERNAME,
        PASSWORD,
        scheme=ubus.scheme,
        port=ubus.port,
        verify_ssl=False,
        timeout=timeout,
        call_timeout=call_timeout,
    )


async def test_get_presence_deadline_fires_while_requests_are_in_flight(
    ubus: FakeUbus, router: Router
) -> None:
    # The login takes SLOW; the parallel discovery calls are still running
    # when the deadline passes. A bare CancelledError or ExceptionGroup
    # leaking out of the TaskGroup in _observe.py would fail this test.
    ubus.route_delay = SLOW
    async with timed(ubus, call_timeout=0.4) as client:
        with pytest.raises(UbusTimeoutError, match=r"get_presence: timed out after 0.4s"):
            await client.get_presence()
        # The cancelled run costs nothing afterwards: the session survives
        # and the next call completes within the same deadline.
        assert await client.get_board_json() is not None


async def test_get_presence_deadline_covers_the_whole_run(ubus: FakeUbus, router: Router) -> None:
    # No single request is slow, but login, the parallel phase and the ARP
    # scan add up: at least 4 x SLOW > 0.9s, so the run overruns anyway.
    ubus.route_delay = SLOW
    async with timed(ubus, call_timeout=0.9) as client:
        with pytest.raises(UbusTimeoutError, match=r"get_presence: timed out"):
            await client.get_presence()


@pytest.mark.parametrize(
    ("name", "invoke"),
    [
        ("check_capabilities", lambda c: c.check_capabilities()),
        ("arp_scan", lambda c: c.arp_scan("br-lan", ["192.168.77.2"])),
        ("get_dnsmasq_leases", lambda c: c.get_dnsmasq_leases("/tmp/dhcp.leases")),
        ("list_lan_interfaces", lambda c: c.list_lan_interfaces()),
        ("list_wifi_ap_interfaces", lambda c: c.list_wifi_ap_interfaces()),
    ],
)
async def test_composite_calls_are_bounded(
    ubus: FakeUbus, name: str, invoke: Callable[[UbusClient], Awaitable[object]]
) -> None:
    # Every response takes SLOW seconds; login plus the first real request
    # already overruns the 0.4s deadline, while the response bodies never
    # matter: the call is cancelled while its second request is in flight.
    ubus.respond(login_body(), delay=SLOW, repeat=True)
    async with timed(ubus, call_timeout=0.4) as client:
        with pytest.raises(UbusTimeoutError, match=name):
            await invoke(client)


async def test_single_slow_request_still_times_out(ubus: FakeUbus) -> None:
    # The per-request path is unchanged: one request overrunning the
    # timeout raises from the transport, naming the call and the URL.
    ubus.respond(login_body(), delay=0.5, repeat=True)
    async with timed(ubus, timeout=0.1) as client:
        with pytest.raises(UbusTimeoutError, match=r"timed out talking to"):
            await client.login()


async def test_low_level_call_is_not_bounded_end_to_end(ubus: FakeUbus) -> None:
    # call() retries through a re-login: four requests of SLOW seconds each
    # add up past call_timeout, but call() is one logical request bounded by
    # the per-request timeout only, so it succeeds.
    ubus.respond(login_body(TOKEN_1), delay=SLOW)
    ubus.respond(body("call_expired_session"), delay=SLOW)
    ubus.respond(login_body(TOKEN_2), delay=SLOW)
    ubus.respond(body("system_board"), delay=SLOW)
    async with timed(ubus, call_timeout=0.9) as client:
        assert await client.call("system", "board") is not None


@pytest.mark.parametrize("call_timeout", [60.0, None])
async def test_composite_call_may_exceed_the_request_timeout(
    ubus: FakeUbus, router: Router, call_timeout: float | None
) -> None:
    # The requests add up to at least 4 x SLOW, past the per-request timeout,
    # but each one stays within it: only call_timeout limits the whole call.
    ubus.route_delay = SLOW
    async with timed(ubus, timeout=0.9, call_timeout=call_timeout) as client:
        start = time.monotonic()
        presence = await client.get_presence()
        assert time.monotonic() - start > 0.9
        assert presence.wifi_available


@pytest.mark.parametrize("call_timeout", [0, -1.0])
def test_call_timeout_must_be_positive(call_timeout: float) -> None:
    with pytest.raises(ValueError, match="call_timeout must be positive or None"):
        UbusClient("192.168.1.1", USERNAME, PASSWORD, call_timeout=call_timeout)

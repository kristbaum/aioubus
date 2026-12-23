"""URL building, HTTPS verification, session ownership and secret hygiene."""

import asyncio
import logging
import ssl
from typing import Any

import aiohttp
import pytest
import trustme
from aiohttp import web
from conftest import (
    PASSWORD,
    TOKEN_1,
    TOKEN_2,
    USERNAME,
    FakeUbus,
    body,
    login_body,
    start_server,
)

from aioubus import UbusClient, UbusError, UbusHttpError, UbusSSLError


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, "http://192.168.1.1/ubus"),
        ({"scheme": "https"}, "https://192.168.1.1/ubus"),
        ({"scheme": "https", "port": 8443}, "https://192.168.1.1:8443/ubus"),
        ({"port": 8080, "path": "rpc"}, "http://192.168.1.1:8080/rpc"),
        ({"scheme": "http", "port": 80}, "http://192.168.1.1/ubus"),
    ],
)
async def test_url(kwargs: dict[str, Any], expected: str) -> None:
    async with UbusClient("192.168.1.1", "u", "p", **kwargs) as client:
        assert client.url == expected


async def test_url_ipv6_host() -> None:
    async with UbusClient("fd00::1", "u", "p", scheme="https") as client:
        assert client.url == "https://[fd00::1]/ubus"


@pytest.mark.parametrize("kwargs", [{"scheme": "ftp"}, {"timeout": 0}, {"timeout": -1}])
def test_invalid_arguments(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"scheme|timeout"):
        UbusClient("h", "u", "p", **kwargs)


async def test_https_self_signed_rejected_when_verifying(server_ssl: ssl.SSLContext) -> None:
    fake = FakeUbus("https")
    runner = await start_server(fake, server_ssl)
    try:
        async with UbusClient("127.0.0.1", "u", "p", scheme="https", port=fake.port) as client:
            with pytest.raises(UbusSSLError):
                await client.login()
        assert fake.requests == []
    finally:
        await runner.cleanup()


async def test_https_trusted_via_ssl_context(ca: trustme.CA, server_ssl: ssl.SSLContext) -> None:
    fake = FakeUbus("https")
    fake.respond(login_body())
    runner = await start_server(fake, server_ssl)
    ctx = ssl.create_default_context()
    ca.configure_trust(ctx)
    try:
        async with UbusClient(
            "127.0.0.1", "u", "p", scheme="https", port=fake.port, ssl_context=ctx
        ) as client:
            await client.login()
            assert client.logged_in
    finally:
        await runner.cleanup()


async def test_https_verify_disabled(server_ssl: ssl.SSLContext) -> None:
    fake = FakeUbus("https")
    fake.respond(login_body())
    runner = await start_server(fake, server_ssl)
    try:
        async with UbusClient(
            "127.0.0.1", "u", "p", scheme="https", port=fake.port, verify_ssl=False
        ) as client:
            await client.login()
    finally:
        await runner.cleanup()


async def test_injected_session_is_used_and_not_closed(ubus: FakeUbus) -> None:
    ubus.respond(login_body())
    async with aiohttp.ClientSession() as session:
        async with UbusClient(
            "127.0.0.1",
            "u",
            "p",
            session=session,
            scheme=ubus.scheme,
            port=ubus.port,
            verify_ssl=False,
        ) as client:
            await client.login()
        assert not session.closed
        # The shared session stays usable after the client is closed.
        ubus.respond(login_body())
        await client.login()


async def test_owned_session_is_closed(ubus: FakeUbus) -> None:
    ubus.respond(login_body())
    client = UbusClient(
        "127.0.0.1",
        "u",
        "p",
        scheme=ubus.scheme,
        port=ubus.port,
        verify_ssl=False,
    )
    await client.login()
    session = client._session
    assert session is not None
    await client.close()
    assert session.closed
    assert not client.logged_in
    with pytest.raises(UbusError):
        await client.login()


async def test_close_without_requests() -> None:
    client = UbusClient("h", "u", "p")
    await client.close()
    await client.close()


async def test_request_is_json(client: UbusClient, ubus: FakeUbus) -> None:
    ubus.respond(login_body())
    await client.login()
    assert ubus.headers[0]["Content-Type"] == "application/json"


async def test_request_ids_increment(client: UbusClient, ubus: FakeUbus) -> None:
    ubus.respond(login_body())
    ubus.respond(body("system_board"))
    await client.get_system_board()
    assert [r["id"] for r in ubus.requests] == [1, 2]


async def test_no_secrets_in_logs_reprs_or_errors(
    client: UbusClient, ubus: FakeUbus, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    ubus.respond(login_body(TOKEN_1))
    ubus.respond(body("system_board"))
    ubus.respond(body("call_expired_session"))
    ubus.respond(login_body(TOKEN_2))
    ubus.respond(body("acl_denied_object"))
    ubus.respond(body("login_wrong_password"))

    info = await client.login()
    await client.get_system_board()
    with pytest.raises(UbusError) as excinfo:
        await client.call("luci", "setLocaltime", localtime=0)

    texts = [
        caplog.text,
        repr(client),
        str(client),
        repr(info),
        str(excinfo.value),
        repr(excinfo.value),
    ]
    for text in texts:
        assert PASSWORD not in text
        assert TOKEN_1 not in text
        assert TOKEN_2 not in text
    assert USERNAME in repr(client)
    assert "session.login" in caplog.text


async def start_redirector(location: str, status: int = 307) -> tuple[web.AppRunner, int]:
    """An HTTP server that answers every POST with a redirect to ``location``."""
    seen: list[bytes] = []

    async def handle(request: web.Request) -> web.Response:
        seen.append(await request.read())
        return web.Response(
            status=status, headers={"Location": location.format(**request.match_info)}
        )

    app = web.Application()
    app.router.add_post("/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server = site._server
    assert isinstance(server, asyncio.Server)
    return runner, server.sockets[0].getsockname()[1]


async def test_redirect_to_https_on_same_host_is_followed(server_ssl: ssl.SSLContext) -> None:
    # uhttpd with redirect_https: HTTP answers 307 to the same URL over HTTPS.
    fake = FakeUbus("https")
    fake.respond(login_body())
    fake.respond(body("system_board"))
    runner = await start_server(fake, server_ssl)
    redirector, port = await start_redirector(f"https://127.0.0.1:{fake.port}/ubus")
    try:
        async with UbusClient("127.0.0.1", "u", "p", port=port, verify_ssl=False) as client:
            await client.get_system_board()
            assert client.url == f"https://127.0.0.1:{fake.port}/ubus"
        assert len(fake.requests) == 2  # login re-sent over HTTPS, then the call directly
    finally:
        await redirector.cleanup()
        await runner.cleanup()


async def test_redirect_to_https_with_verification_names_the_redirect(
    server_ssl: ssl.SSLContext,
) -> None:
    fake = FakeUbus("https")
    runner = await start_server(fake, server_ssl)
    redirector, port = await start_redirector(f"https://127.0.0.1:{fake.port}/ubus")
    try:
        async with UbusClient("127.0.0.1", "u", "p", port=port) as client:
            with pytest.raises(
                UbusSSLError, match=r"redirects http://127\.0\.0\.1:\d+/ubus to HTTPS"
            ):
                await client.login()
        assert fake.requests == []
    finally:
        await redirector.cleanup()
        await runner.cleanup()


@pytest.mark.parametrize(
    "location",
    [
        "https://198.51.100.7/ubus",  # another host
        "http://127.0.0.1:1/ubus",  # not HTTPS
        "https://127.0.0.1:1/other",  # another path
        "https://127.0.0.1:1/ubus?x=1",
        "",
    ],
)
async def test_other_redirects_are_not_followed(location: str) -> None:
    redirector, port = await start_redirector(location, status=302)
    try:
        async with UbusClient("127.0.0.1", "u", "p", port=port) as client:
            with pytest.raises(UbusHttpError, match="not followed") as err:
                await client.login()
            assert err.value.http_status == 302
            assert client.url == f"http://127.0.0.1:{port}/ubus"
    finally:
        await redirector.cleanup()


async def test_malformed_redirect_is_not_followed() -> None:
    redirector, port = await start_redirector("https://127.0.0.1:{tail}/ubus")
    try:
        async with UbusClient("127.0.0.1", "u", "p", port=port) as client:
            with pytest.raises(UbusHttpError, match="not followed"):
                await client.login()
    finally:
        await redirector.cleanup()


async def test_https_redirecting_again_is_not_followed(server_ssl: ssl.SSLContext) -> None:
    # Only HTTP -> HTTPS is followed, so a redirect chain ends after one step.
    async def bounce(request: web.Request) -> web.Response:
        return web.Response(status=307, headers={"Location": "https://127.0.0.1:1/ubus"})

    app = web.Application()
    app.router.add_post("/ubus", bounce)
    tls = web.AppRunner(app)
    await tls.setup()
    site = web.TCPSite(tls, "127.0.0.1", 0, ssl_context=server_ssl)
    await site.start()
    server = site._server
    assert isinstance(server, asyncio.Server)
    https_port = server.sockets[0].getsockname()[1]
    http, http_port = await start_redirector(f"https://127.0.0.1:{https_port}/ubus")
    try:
        async with UbusClient("127.0.0.1", "u", "p", port=http_port, verify_ssl=False) as client:
            with pytest.raises(UbusHttpError, match="not followed"):
                await client.login()
            assert client.url == f"https://127.0.0.1:{https_port}/ubus"
    finally:
        await http.cleanup()
        await tls.cleanup()

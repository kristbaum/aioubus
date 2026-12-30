"""Async client for OpenWrt's ubus HTTP/JSON-RPC endpoint."""

import asyncio
import base64
import binascii
import ipaddress
import itertools
import json
import logging
import re
import ssl
import time
from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any, Literal, Self

import aiohttp
from yarl import URL

from . import _presence
from ._acl import SessionAcl
from ._observe import Observation, Probe, optional
from ._parse import JsonObject, as_list, as_object
from .const import (
    DEFAULT_CALL_TIMEOUT,
    DEFAULT_PATH,
    DEFAULT_TIMEOUT,
    DNSMASQ_LEASEFILE,
    HOSTAPD_PREFIX,
    NULL_SESSION_ID,
    PING_WRAPPER,
    JsonRpcError,
    UbusStatus,
)
from .exceptions import (
    UbusArpScanUnavailableError,
    UbusAuthenticationError,
    UbusCallError,
    UbusConnectionError,
    UbusError,
    UbusHttpError,
    UbusNotFoundError,
    UbusObjectNotFoundError,
    UbusPermissionError,
    UbusResponseError,
    UbusSSLError,
    UbusTimeoutError,
    error_for_rpc_code,
    error_for_status,
)
from .models import (
    IPV6,
    BoardJson,
    Capabilities,
    DhcpLease,
    DnsmasqLease,
    ExecResult,
    HostapdClients,
    HostHint,
    LanInterface,
    Neighbor,
    NetworkDevice,
    OdhcpdLease,
    Presence,
    PresenceSource,
    SessionInfo,
    SystemBoard,
    UciSection,
    UciValue,
    WifiStation,
    WirelessRadio,
    parse_arp_scan,
    parse_dhcp_leases,
    parse_dnsmasq_leases,
    parse_host_hints,
    parse_ip_neighbors,
    parse_iwinfo_assoclist,
    parse_odhcpd_leases,
    parse_ping_scan,
    parse_uci_config,
    parse_uci_section,
    parse_uci_value,
)

_LOGGER = logging.getLogger(__name__)

_REDIRECTS = frozenset({301, 302, 303, 307, 308})

# JSON-RPC errors uhttpd/nginx return when the session is unknown or lacks
# access. An expired or reboot-invalidated session looks exactly like this.
_SESSION_REJECTED = frozenset({JsonRpcError.ACCESS_DENIED, JsonRpcError.SESSION_NOT_FOUND})

# Renew proactively this many seconds before the session would expire.
_EXPIRY_MARGIN = 5.0

# get_presence() re-logins at most this often to pick up a changed ACL while
# it is skipping calls the current session's ACL denies.
_ACL_REFRESH = 600.0

ARP_SCAN_COMMAND = "/usr/bin/arp-scan"
# Runs arp-scan with only the arguments arp_scan() sends (openwrt/setup.sh and
# rpcd-acl-aioubus install it). An ACL entry for arp-scan itself would allow
# any arguments, -W <file> included, which writes files as root.
ARP_SCAN_WRAPPER = "/usr/libexec/aioubus-arp-scan"
# Tried in this order; the first that runs is used until the next login.
_ARP_SCAN_COMMANDS = (ARP_SCAN_WRAPPER, ARP_SCAN_COMMAND)
# The wrapper's exit code when /usr/bin/arp-scan is missing.
_WRAPPER_NO_ARP_SCAN = 127
IP_COMMAND = "/sbin/ip"
# The exact argument list: rpcd matches `file exec` ACL entries that carry
# arguments against the whole command line, and root's LuCI ACL has this one.
_IP_NEIGH_PARAMS = ("-4", "neigh", "show")
_IP6_NEIGH_PARAMS = ("-6", "neigh", "show")
# PING_WRAPPER refuses more addresses than this.
_PING_CHUNK = 64
_ARP_SCAN_CHUNK = 256
_MAX_ARP_SCAN_RETRY = 10
_STDERR_EXCERPT = 200
# Linux interface names: at most 15 bytes, no '/' or whitespace. A leading
# '-' would be parsed as an option, so it is rejected too.
_IFNAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@-]{0,14}")


def _stderr_excerpt(stderr: str) -> str:
    line = stderr.strip().partition("\n")[0]
    return line[:_STDERR_EXCERPT] or "no stderr"


def _checked_stdout(command: str, result: ExecResult) -> str:
    """``result``'s stdout; :class:`UbusCallError` if ``command`` failed."""
    if result.code != 0:
        raise UbusCallError(
            f"{command} exited with code {result.code}: {_stderr_excerpt(result.stderr)}"
        )
    return result.stdout


class _SessionRejectedError(Exception):
    """Internal: the web server rejected the session (-32002/-32001)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _parse_envelope(body: bytes, context: str) -> JsonObject:
    """Decode a JSON-RPC response; raise for ``error`` objects."""
    try:
        decoded = json.loads(body)
    except ValueError as err:
        raise UbusResponseError(f"{context}: response is not valid JSON") from err
    envelope = as_object(decoded, f"{context}: response")
    error = envelope.get("error")
    if error is not None:
        err_obj = as_object(error, f"{context}: error")
        code = err_obj.get("code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise UbusResponseError(f"{context}: error object without integer code")
        message = err_obj.get("message")
        message = message if isinstance(message, str) else "error"
        if code in _SESSION_REJECTED:
            raise _SessionRejectedError(code, message)
        raise error_for_rpc_code(code, message, context)
    if "result" not in envelope:
        raise UbusResponseError(f"{context}: response has neither result nor error")
    return envelope


class UbusClient:
    """Client for the ubus JSON-RPC endpoint served by uhttpd or nginx.

    Pass an existing :class:`aiohttp.ClientSession` as ``session`` to share
    it; otherwise the client creates one and closes it in :meth:`close`.

    Login happens lazily on the first call, or explicitly via :meth:`login`.
    If the device rejects the session (expiry, reboot), the client logs in
    once more and retries; see :meth:`call`.
    """

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        session: aiohttp.ClientSession | None = None,
        scheme: Literal["http", "https"] = "http",
        port: int | None = None,
        path: str = DEFAULT_PATH,
        verify_ssl: bool = True,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        call_timeout: float | None = DEFAULT_CALL_TIMEOUT,
        session_timeout: int | None = None,
    ) -> None:
        """Create a client.

        :param host: Hostname or IP address (IPv6 without brackets).
        :param scheme: ``"http"`` or ``"https"``.
        :param port: TCP port; defaults to the scheme's default.
        :param path: Endpoint path, ``/ubus`` unless uhttpd's ``-u`` differs.
        :param verify_ssl: Verify the server certificate for HTTPS.
        :param ssl_context: Custom context (e.g. to trust a self-signed
            certificate); takes precedence over ``verify_ssl``.
        :param timeout: Per-request timeout in seconds.
        :param call_timeout: End-to-end deadline in seconds of the composite
            calls (``get_presence``,
            ``check_capabilities``, ``arp_scan``, ``get_dnsmasq_leases``,
            ``list_lan_interfaces``, ``list_wifi_ap_interfaces``): they run
            several requests each, login included, and raise
            :class:`UbusTimeoutError` once it has passed. ``None``
            disables the deadline.
        :param session_timeout: Requested rpcd session timeout in seconds;
            rpcd's default (300) when ``None``.
        """
        if scheme not in ("http", "https"):
            raise ValueError(f"unsupported scheme: {scheme!r}")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if call_timeout is not None and call_timeout <= 0:
            raise ValueError("call_timeout must be positive or None")
        if not path.startswith("/"):
            path = f"/{path}"
        self._url = URL.build(scheme=scheme, host=host, port=port, path=path)
        self._redirected_from: str | None = None
        self._username = username
        self._password = password
        self._session = session
        self._owns_session = session is None
        self._ssl: ssl.SSLContext | bool = ssl_context if ssl_context is not None else verify_ssl
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._call_timeout = call_timeout
        self._session_timeout = session_timeout
        self._ids = itertools.count(1)
        self._login_lock = asyncio.Lock()
        self._token: str | None = None
        self._token_generation = 0
        self._acl: SessionAcl | None = None
        self._login_at = 0.0
        self._acl_denied_seen = False
        self._arp_scan_command: str | None = None
        self._idle_timeout = 0.0
        self._expires_at = 0.0
        self._closed = False

    def __repr__(self) -> str:
        return f"{type(self).__name__}(url={str(self._url)!r}, username={self._username!r})"

    @property
    def url(self) -> str:
        """The endpoint URL; HTTPS after the router redirected HTTP to it."""
        return str(self._url)

    @property
    def logged_in(self) -> bool:
        """Whether the client holds a session it believes to be valid."""
        return self._token is not None and time.monotonic() < self._expires_at

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Forget the session and close the HTTP session if we created it."""
        self._token = None
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None
        self._closed = True

    # -- transport --------------------------------------------------------

    def _http(self) -> aiohttp.ClientSession:
        if self._closed and self._owns_session:
            raise UbusConnectionError("client is closed")
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _post(self, method: str, params: list[Any] | None, context: str) -> JsonObject:
        """Send one JSON-RPC request and return the decoded envelope."""
        request: JsonObject = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params is not None:
            request["params"] = params
        _LOGGER.debug("ubus request: %s", context)
        try:
            body = await self._send(request, context)
        except TimeoutError as err:
            raise UbusTimeoutError(f"{context}: timed out talking to {self._url}") from err
        except aiohttp.ClientSSLError as err:
            hint = ""
            if self._redirected_from is not None:
                hint = (
                    f" (the router redirects {self._redirected_from} to HTTPS; use HTTPS,"
                    " and turn off certificate verification for a self-signed certificate)"
                )
            raise UbusSSLError(f"{context}: TLS error talking to {self._url}{hint}: {err}") from err
        except aiohttp.ClientError as err:
            raise UbusConnectionError(f"{context}: cannot reach {self._url}: {err}") from err
        return _parse_envelope(body, context)

    async def _send(self, request: JsonObject, context: str) -> bytes:
        """POST one request; follow only a redirect to HTTPS on the same host.

        Redirects are not followed blindly: that would re-send the login,
        password included, to whatever URL the server names. OpenWrt's
        uhttpd with ``redirect_https`` answers HTTP with ``307`` to the same
        URL over HTTPS; the client adopts that URL for every later request.
        """
        while True:  # at most once more: after HTTP -> HTTPS nothing else is followed
            async with self._http().post(
                self._url,
                json=request,
                ssl=self._ssl,
                timeout=self._timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in _REDIRECTS:
                    location = resp.headers.get("Location", "")
                    try:
                        target: URL | None = self._url.join(URL(location))
                    except ValueError:
                        target = None
                    if target is None or not self._may_follow(target):
                        raise UbusHttpError(
                            f"{context}: {self._url} redirects to {target or location!r},"
                            " not followed; connect to that URL directly",
                            http_status=resp.status,
                        )
                    _LOGGER.info("%s redirects to %s; using HTTPS from now on", self._url, target)
                    self._redirected_from = str(self._url)
                    self._url = target
                    continue
                if resp.status >= 300:  # noqa: PLR2004
                    raise UbusHttpError(
                        f"{context}: HTTP {resp.status} from {self._url}",
                        http_status=resp.status,
                    )
                return await resp.read()

    def _may_follow(self, target: URL) -> bool:
        current = self._url
        return (
            current.scheme == "http"
            and target.scheme == "https"
            and target.host == current.host
            and target.path == current.path
            and not target.query_string
        )

    async def _call_with_sid(
        self, sid: str, obj: str, procedure: str, args: Mapping[str, object]
    ) -> JsonObject | None:
        context = f"{obj}.{procedure}"
        envelope = await self._post("call", [sid, obj, procedure, dict(args)], context)
        result = as_list(envelope["result"], f"{context}: result")
        if not result:
            raise UbusResponseError(f"{context}: empty result array")
        status = result[0]
        if isinstance(status, bool) or not isinstance(status, int):
            raise UbusResponseError(f"{context}: non-integer status")
        if status != UbusStatus.OK:
            raise error_for_status(status, context)
        if len(result) < 2:  # noqa: PLR2004
            return None
        return as_object(result[1], f"{context}: payload")

    @asynccontextmanager
    async def _deadline(self, what: str) -> AsyncGenerator[None]:
        """Bound one high-level call end to end; :class:`UbusTimeoutError` on overrun.

        The deadline starts before the first request, so it covers login and
        every request of the call, not only each one individually.
        """
        try:
            async with asyncio.timeout(self._call_timeout):
                yield
        except TimeoutError as err:
            raise UbusTimeoutError(f"{what}: timed out after {self._call_timeout:g}s") from err

    # -- session ----------------------------------------------------------

    async def login(self) -> SessionInfo:
        """Log in and store the new session, replacing any existing one.

        Raises :class:`UbusAuthenticationError` if the credentials are
        rejected or rpcd's ACL does not allow login.
        """
        async with self._login_lock:
            return await self._login_locked()

    async def renew_session(self) -> SessionInfo:
        """Obtain a fresh session (alias of :meth:`login`)."""
        return await self.login()

    async def _login_locked(self) -> SessionInfo:
        args: JsonObject = {"username": self._username, "password": self._password}
        if self._session_timeout is not None:
            args["timeout"] = self._session_timeout
        try:
            payload = await self._call_with_sid(NULL_SESSION_ID, "session", "login", args)
        except _SessionRejectedError as err:
            raise UbusAuthenticationError(
                "login is not permitted for unauthenticated sessions "
                "(check rpcd's 'unauthenticated' ACL)",
                rpc_code=err.code,
            ) from None
        except UbusPermissionError as err:
            raise UbusAuthenticationError(
                "login rejected: invalid username or password", status=err.status
            ) from None
        if payload is None:
            raise UbusResponseError("session.login: missing payload")
        token = payload.get("ubus_rpc_session")
        if not isinstance(token, str) or not token:
            raise UbusResponseError("session.login: missing ubus_rpc_session")
        info = SessionInfo.from_json(payload)
        self._token = token
        self._token_generation += 1
        self._acl = SessionAcl(info.acls, reported="acls" in payload)
        self._login_at = time.monotonic()
        self._acl_denied_seen = False
        self._arp_scan_command = None
        self._idle_timeout = float(info.timeout)
        self._expires_at = time.monotonic() + info.expires
        _LOGGER.debug("ubus login succeeded, session timeout %ss", info.timeout)
        return info

    def _current_token(self) -> tuple[str, int]:
        if self._token is None:
            raise UbusAuthenticationError("no session")
        return self._token, self._token_generation

    def _session_lapsed(self) -> bool:
        margin = min(_EXPIRY_MARGIN, self._idle_timeout / 4)
        return time.monotonic() >= self._expires_at - margin

    async def _ensure_token(self) -> tuple[str, int]:
        """Return a usable token and its generation, logging in if needed."""
        async with self._login_lock:
            if self._token is None or self._session_lapsed():
                await self._login_locked()
            return self._current_token()

    async def _relogin_after_reject(self, generation: int) -> tuple[str, int]:
        """Re-login unless another task already did since ``generation``."""
        async with self._login_lock:
            if self._token is None or self._token_generation == generation:
                _LOGGER.debug("ubus session rejected; logging in again")
                await self._login_locked()
            return self._current_token()

    def _touch(self, generation: int) -> None:
        # A successful authorized call resets rpcd's idle timer.
        if generation == self._token_generation:
            self._expires_at = time.monotonic() + self._idle_timeout

    # -- generic API ------------------------------------------------------

    async def call(
        self,
        obj: str,
        procedure: str,
        args: Mapping[str, object] | None = None,
        /,
        **kwargs: object,
    ) -> JsonObject | None:
        """Call ``obj.procedure`` and return its raw payload.

        Arguments may be given as a mapping, as keywords, or both (keywords
        win). Returns ``None`` when the procedure returns no data.

        If the web server rejects the session (JSON-RPC ``-32002``/``-32001``,
        which is how an expired or reboot-invalidated session presents), the
        client logs in once and retries once. If the retry is rejected too,
        :class:`UbusPermissionError` is raised; if the re-login fails,
        :class:`UbusAuthenticationError`. A ubus ``PERMISSION_DENIED`` status
        returned by the procedure itself is not retried: the web server has
        already validated the session at that point.
        """
        merged: dict[str, object] = {**(args or {}), **kwargs}
        token, generation = await self._ensure_token()
        try:
            payload = await self._call_with_sid(token, obj, procedure, merged)
        except _SessionRejectedError:
            token, generation = await self._relogin_after_reject(generation)
            try:
                payload = await self._call_with_sid(token, obj, procedure, merged)
            except _SessionRejectedError as err:
                raise UbusPermissionError(
                    f"{obj}.{procedure}: access denied for user {self._username!r}",
                    rpc_code=err.code,
                ) from None
        self._touch(generation)
        return payload

    async def list_objects(self, *patterns: str) -> dict[str, dict[str, dict[str, str]]]:
        """List objects matching ``patterns`` with their method signatures.

        Patterns support a trailing ``*`` wildcard, e.g. ``"hostapd.*"``.
        The result maps object name -> method name -> argument name -> type.
        Listing does not require a session.

        Only uhttpd returns object names with signatures. nginx-mod-ubus
        returns an array of nameless signature tables, which raises
        :class:`UbusResponseError`; use :meth:`list_object_names` there.
        """
        if not patterns:
            patterns = ("*",)
        envelope = await self._post("list", list(patterns), "list")
        result = envelope["result"]
        if isinstance(result, list):
            if not result:
                return {}
            raise UbusResponseError(
                "list: server returned signatures without object names "
                "(nginx-mod-ubus); use list_object_names()"
            )
        objects = as_object(result, "list: result")
        listing: dict[str, dict[str, dict[str, str]]] = {}
        for name, methods in objects.items():
            methods_obj = as_object(methods, f"list: {name}")
            listing[name] = {}
            for method, signature in methods_obj.items():
                sig = as_object(signature, f"list: {name}.{method}")
                if not all(isinstance(t, str) for t in sig.values()):
                    raise UbusResponseError(f"list: {name}.{method}: non-string type")
                listing[name][method] = dict(sig)
        return listing

    async def list_object_names(self) -> tuple[str, ...]:
        """Return the names of all ubus objects. Does not require a session."""
        envelope = await self._post("list", None, "list")
        result = envelope["result"]
        # nginx-mod-ubus wraps the name array in a one-element array.
        if isinstance(result, list) and len(result) == 1 and isinstance(result[0], list):
            result = result[0]
        names = as_list(result, "list: result")
        if not all(isinstance(name, str) for name in names):
            raise UbusResponseError("list: expected array of object names")
        return tuple(names)

    # -- luci-rpc (rpcd-mod-luci) -------------------------------------------

    async def get_host_hints(self) -> dict[str, HostHint]:
        """``luci-rpc getHostHints``: all known hosts keyed by MAC.

        Requires ``rpcd-mod-luci``.
        """
        return parse_host_hints(await self.call("luci-rpc", "getHostHints"))

    async def get_dhcp_leases(self, family: Literal[0, 4, 6] = 0) -> tuple[DhcpLease, ...]:
        """``luci-rpc getDHCPLeases``; ``family`` 0 returns IPv4 and IPv6.

        Requires ``rpcd-mod-luci``.
        """
        args = {"family": family} if family else {}
        return parse_dhcp_leases(await self.call("luci-rpc", "getDHCPLeases", args))

    async def get_wireless_devices(self) -> dict[str, WirelessRadio]:
        """``luci-rpc getWirelessDevices``: radios keyed by name.

        Raises :class:`UbusNotFoundError` on devices without wireless.
        Requires ``rpcd-mod-luci``.
        """
        payload = await self.call("luci-rpc", "getWirelessDevices") or {}
        return {name: WirelessRadio.from_json(name, data) for name, data in payload.items()}

    async def get_network_devices(self) -> dict[str, NetworkDevice]:
        """``luci-rpc getNetworkDevices``: kernel network devices by name.

        Requires ``rpcd-mod-luci``.
        """
        payload = await self.call("luci-rpc", "getNetworkDevices") or {}
        return {name: NetworkDevice.from_json(name, data) for name, data in payload.items()}

    async def get_board_json(self) -> BoardJson:
        """``luci-rpc getBoardJSON``: contents of ``/etc/board.json``.

        Requires ``rpcd-mod-luci``.
        """
        return BoardJson.from_json(await self.call("luci-rpc", "getBoardJSON"))

    # -- procd / rpcd / odhcpd -------------------------------------------

    async def get_system_board(self) -> SystemBoard:
        """``system board``: model, hostname and firmware release."""
        return SystemBoard.from_json(await self.call("system", "board"))

    async def list_hostapd_interfaces(self) -> tuple[str, ...]:
        """Interfaces that have a ``hostapd.<iface>`` object, e.g. ``phy0-ap0``.

        Includes wired 802.1X authenticator objects, which hostapd also
        registers as ``hostapd.<iface>``. Does not require a session.
        """
        names = await self.list_object_names()
        return tuple(
            sorted(
                name.removeprefix(HOSTAPD_PREFIX)
                for name in names
                if name.startswith(HOSTAPD_PREFIX)
            )
        )

    async def get_hostapd_clients(self, interface: str) -> HostapdClients:
        """``hostapd.<iface> get_clients`` for one interface.

        ``interface`` may be given with or without the ``hostapd.`` prefix.
        """
        interface = interface.removeprefix(HOSTAPD_PREFIX)
        payload = await self.call(f"{HOSTAPD_PREFIX}{interface}", "get_clients")
        return HostapdClients.from_json(interface, payload)

    async def uci_get_config(
        self, config: str, *, section_type: str | None = None
    ) -> dict[str, UciSection]:
        """``uci get`` for a whole config, optionally filtered by section type."""
        args: JsonObject = {"config": config}
        if section_type is not None:
            args["type"] = section_type
        return parse_uci_config(await self.call("uci", "get", args), f"uci.get({config})")

    async def uci_get_section(self, config: str, section: str) -> UciSection:
        """``uci get`` for one section."""
        payload = await self.call("uci", "get", {"config": config, "section": section})
        return parse_uci_section(payload, f"uci.get({config}.{section})")

    async def uci_get_option(self, config: str, section: str, option: str) -> UciValue:
        """``uci get`` for one option: ``str``, or ``tuple[str, ...]`` for lists."""
        payload = await self.call(
            "uci", "get", {"config": config, "section": section, "option": option}
        )
        return parse_uci_value(payload, f"uci.get({config}.{section}.{option})")

    async def file_read(self, path: str) -> str:
        """``file read``: a text file's contents. Requires ``rpcd-mod-file``."""
        payload = await self.call("file", "read", {"path": path})
        data = (payload or {}).get("data")
        if not isinstance(data, str):
            raise UbusResponseError("file.read: missing 'data'")
        return data

    async def file_read_bytes(self, path: str) -> bytes:
        """``file read`` with base64 transfer, for binary files."""
        payload = await self.call("file", "read", {"path": path, "base64": True})
        data = (payload or {}).get("data")
        if not isinstance(data, str):
            raise UbusResponseError("file.read: missing 'data'")
        try:
            return base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError) as err:
            raise UbusResponseError("file.read: invalid base64 data") from err

    async def get_dnsmasq_leases(self, path: str | None = None) -> tuple[DnsmasqLease, ...]:
        """Read and parse dnsmasq's lease file.

        Without ``path``, the ``leasefile`` option of the first ``dnsmasq``
        section in ``/etc/config/dhcp`` is used, falling back to dnsmasq's
        OpenWrt default ``/tmp/dhcp.leases``. That default is also used if the
        ACL does not grant ``uci`` read access to ``dhcp``, as with the ACL
        from older Home Assistant docs.
        """
        async with self._deadline("get_dnsmasq_leases"):
            if path is None:
                try:
                    sections = await self.uci_get_config("dhcp", section_type="dnsmasq")
                except UbusPermissionError:
                    sections = {}
                leasefile = (
                    next(iter(sections.values())).options.get("leasefile") if sections else None
                )
                path = leasefile if isinstance(leasefile, str) else DNSMASQ_LEASEFILE
            return parse_dnsmasq_leases(await self.file_read(path))

    async def get_odhcpd_ipv4_leases(self) -> tuple[OdhcpdLease, ...]:
        """Return odhcpd's ``dhcp ipv4leases``.

        Requires the full ``odhcpd`` package (not ``odhcpd-ipv6only``) and
        odhcpd serving DHCPv4; otherwise :class:`UbusNotFoundError`.
        """
        return parse_odhcpd_leases(await self.call("dhcp", "ipv4leases"))

    # -- iwinfo / file exec / presence --------------------------------------

    async def get_iwinfo_assoclist(self, device: str) -> tuple[WifiStation, ...]:
        """``iwinfo assoclist`` for one wireless interface, e.g. ``phy0-ap0``.

        Requires rpcd's ``iwinfo`` plugin (``rpcd-mod-iwinfo``, installed
        with LuCI). Root's default ACL allows it; ``hostapd get_clients``
        is not allowed for root without a custom ACL.
        """
        payload = await self.call("iwinfo", "assoclist", {"device": device})
        return parse_iwinfo_assoclist(payload, device)

    async def list_wifi_ap_interfaces(self) -> tuple[str, ...]:
        """AP interfaces (``ifname``) of enabled radios that are up.

        Based on ``luci-rpc getWirelessDevices``. Returns ``()`` on a device
        without wireless. Raises :class:`UbusObjectNotFoundError` if
        ``rpcd-mod-luci`` is missing. If the session's ACL doesn't grant
        ``getWirelessDevices`` (the documented ACL leaves it out: it returns
        the Wi-Fi keys), returns the interfaces of the ``hostapd.*`` objects
        instead, without sending the denied call.
        """
        async with self._deadline("list_wifi_ap_interfaces"):
            await self._ensure_token()
            if self._acl is not None and not self._acl.allows("luci-rpc", "getWirelessDevices"):
                return await self.list_hostapd_interfaces()
            try:
                radios = await self.get_wireless_devices()
            except UbusObjectNotFoundError:
                raise
            except UbusNotFoundError:
                return ()
            return _presence.ap_interfaces(radios)

    async def file_exec(self, command: str, params: Sequence[str] = ()) -> ExecResult:
        """``file exec``: run ``command`` with ``params`` on the device.

        Requires ``rpcd-mod-file`` and a ``file`` ACL entry with ``exec`` for
        the command. An entry without arguments allows any arguments; one
        with arguments must match the whole command line. A command that is
        not installed raises :class:`UbusNotFoundError`, one the ACL does not
        allow :class:`UbusPermissionError`. A non-zero exit code is returned,
        not raised.
        """
        args: JsonObject = {"command": command}
        if params:
            args["params"] = list(params)
        payload = await self.call("file", "exec", args)
        return ExecResult.from_json(payload, f"file.exec({command})")

    async def _exec_checked(self, command: str, params: Sequence[str]) -> str:
        """Run ``command``; return stdout, raise :class:`UbusCallError` on failure."""
        return _checked_stdout(command, await self.file_exec(command, params))

    async def _exec_arp_scan(self, params: Sequence[str]) -> tuple[str, ExecResult]:
        """Run arp-scan through the wrapper or directly; return the command used too.

        rpcd looks a command up before it checks the ACL, so a missing
        wrapper is status 4 whatever the ACL says: a missing or denied
        command means trying the next one. The command that ran last time
        is tried first. If none runs, the last one's error is raised.
        """
        commands = dict.fromkeys((self._arp_scan_command or ARP_SCAN_WRAPPER, *_ARP_SCAN_COMMANDS))
        failure: UbusError | None = None
        for command in commands:
            try:
                result = await self.file_exec(command, params)
            except UbusPermissionError as err:
                failure = err
                continue
            except UbusNotFoundError as err:
                # Status 4 means the command is missing; -32000 (no `file`
                # object) and METHOD_NOT_FOUND are other UbusNotFoundErrors.
                if err.status != UbusStatus.NOT_FOUND:
                    raise
                failure = err
                continue
            if command == ARP_SCAN_WRAPPER and result.code == _WRAPPER_NO_ARP_SCAN:
                raise UbusArpScanUnavailableError(
                    f"{ARP_SCAN_COMMAND} is not installed (apk add arp-scan)"
                )
            self._arp_scan_command = command
            return command, result
        self._arp_scan_command = None
        if isinstance(failure, UbusNotFoundError):
            raise UbusArpScanUnavailableError(
                f"{ARP_SCAN_COMMAND} is not installed (apk add arp-scan)", status=failure.status
            ) from failure
        raise failure or UbusPermissionError(f"{ARP_SCAN_COMMAND} not allowed")

    async def get_ipv4_neighbors(self) -> tuple[Neighbor, ...]:
        """Read the kernel's IPv4 neighbour table (``/sbin/ip -4 neigh show``).

        Root's default ACL allows exactly this command line. busybox ``ip``
        on OpenWrt has no JSON output, so the text is parsed.
        """
        return parse_ip_neighbors(await self._exec_checked(IP_COMMAND, _IP_NEIGH_PARAMS))

    async def get_ipv6_neighbors(self) -> tuple[Neighbor, ...]:
        """Read the kernel's IPv6 neighbour table (``/sbin/ip -6 neigh show``).

        Root's default ACL allows this command line too.
        """
        return parse_ip_neighbors(await self._exec_checked(IP_COMMAND, _IP6_NEIGH_PARAMS), IPV6)

    async def ping_scan(self, interface: str, targets: Sequence[str]) -> dict[str, str]:
        """Ping IPv6 ``targets`` on ``interface``; return ``{mac: ip}`` of replies.

        Runs the wrapper ``/usr/libexec/aioubus-ping6`` (``openwrt/setup.sh``,
        ``rpcd-acl-aioubus``) through ``file exec``, at most 64 targets per
        call. It needs no extra package. Link-local addresses are given
        without a scope; ``interface`` is their scope. A client that drops
        pings can still be found if it answers the router's neighbour
        solicitation meanwhile.

        Raises :class:`ValueError` for an invalid interface name or target;
        :class:`UbusNotFoundError` if the wrapper is not installed;
        :class:`UbusPermissionError` if the ACL does not allow it;
        :class:`UbusCallError` if it exits with an error.
        """
        async with self._deadline("ping_scan"):
            if not _IFNAME_RE.fullmatch(interface):
                raise ValueError(f"invalid interface name: {interface!r}")
            addresses = [ipaddress.IPv6Address(target) for target in targets]
            if any(ip.scope_id is not None or ip.ipv4_mapped is not None for ip in addresses):
                raise ValueError("targets must be plain IPv6 addresses without a scope")
            ips = list(dict.fromkeys(str(ip) for ip in addresses))
            replies: dict[str, str] = {}
            for start in range(0, len(ips), _PING_CHUNK):
                chunk = ips[start : start + _PING_CHUNK]
                stdout = await self._exec_checked(PING_WRAPPER, ["-I", interface, *chunk])
                for mac, ip in parse_ping_scan(stdout, frozenset(chunk)).items():
                    replies.setdefault(mac, ip)
            return replies

    async def arp_scan(
        self, interface: str, targets: Sequence[str], *, retry: int = 2
    ) -> dict[str, str]:
        """ARP-probe ``targets`` on ``interface``; return ``{mac: ip}`` of replies.

        Runs ``arp-scan -I <interface> -q -x --retry=<retry> <ip>…`` through
        ``file exec``, at most 256 targets per call: through the wrapper
        ``/usr/libexec/aioubus-arp-scan`` (``openwrt/setup.sh``,
        ``rpcd-acl-aioubus``) if the ACL allows it, otherwise
        ``/usr/bin/arp-scan`` itself. Requires the ``arp-scan`` package
        (``apk add arp-scan``) and a ``file`` ACL entry with ``exec`` for
        one of the two.

        Raises :class:`ValueError` for an invalid interface name, target or
        ``retry``; :class:`UbusArpScanUnavailableError` if arp-scan is not
        installed; :class:`UbusPermissionError` if the ACL does not allow it;
        :class:`UbusCallError` if arp-scan exits with an error.
        """
        async with self._deadline("arp_scan"):
            if not _IFNAME_RE.fullmatch(interface):
                raise ValueError(f"invalid interface name: {interface!r}")
            if not 0 <= retry <= _MAX_ARP_SCAN_RETRY:
                raise ValueError(f"retry must be between 0 and {_MAX_ARP_SCAN_RETRY}")
            ips = list(dict.fromkeys(str(ipaddress.IPv4Address(target)) for target in targets))
            replies: dict[str, str] = {}
            for start in range(0, len(ips), _ARP_SCAN_CHUNK):
                chunk = ips[start : start + _ARP_SCAN_CHUNK]
                params = ["-I", interface, "-q", "-x", f"--retry={retry}", *chunk]
                stdout = _checked_stdout(*await self._exec_arp_scan(params))
                for mac, ip in parse_arp_scan(stdout).items():
                    replies.setdefault(mac, ip)
            return replies

    async def list_lan_interfaces(self) -> tuple[LanInterface, ...]:
        """Router devices on the LAN side: up, with a subnet, not WAN.

        WAN devices are the UCI ``network`` interfaces ``wan``, ``wan6`` and
        those in the firewall zone ``wan``; ``board.json`` is the fallback.
        Bridges and VLAN devices (``br-lan``, ``eth0.10``) are included.
        A device with IPv6 subnets only is included if the WAN devices could
        be read. Requires ``rpcd-mod-luci`` (``getNetworkDevices``).
        """
        async with self._deadline("list_lan_interfaces"):
            devices = await self.get_network_devices()
            wan_devices, wan_status = await Observation(self, Probe(self._acl)).wan()
            return _presence.lan_interfaces(devices, wan_devices, wan_known=wan_status.usable)

    async def _observe(
        self,
        sources: frozenset[PresenceSource],
        *,
        scan: bool,
        objects: frozenset[str] | None = None,
    ) -> Presence:
        await self._ensure_token()
        if self._acl_denied_seen and time.monotonic() - self._login_at > _ACL_REFRESH:
            # Calls the ACL denies are skipped, so nothing else would ever
            # re-login; do it now and then to pick up a changed ACL.
            await self.renew_session()
        run = Observation(self, Probe(self._acl, objects))
        presence = await run.presence(sources, scan=scan)
        if run.probe.denied_any:
            self._acl_denied_seen = True
        return presence

    async def get_presence(
        self, *, sources: Iterable[PresenceSource | str] = tuple(PresenceSource)
    ) -> Presence:
        """Which clients the router sees as present right now.

        A client is present if, during this call, it is associated and
        authorized on a local AP interface (``iwinfo assoclist``, or
        ``hostapd get_clients`` where iwinfo is unavailable), **or** it
        replied to an ARP scan (``arp-scan``) or an IPv6 ping, **or** the
        kernel's IPv4 or IPv6 neighbour table has it as ``REACHABLE`` on a LAN
        device. Nothing is carried over from earlier calls.

        ARP targets are the IPv4 addresses that host hints, DHCPv4 leases
        and the neighbour table know on a LAN subnet, minus the router's own
        addresses and clients already seen on Wi-Fi. Whole subnets are never
        scanned. Clients that are not ARP-scanned, because no IPv4 address is
        known for them, are pinged at the IPv6 addresses that host hints and
        the neighbour table know.

        ``sources`` limits the work to what the caller tracks: with only
        ``"wifi"``, no LAN devices, neighbour table or ARP scan are read.

        Names (:attr:`PresentClient.hostname`) come from the DHCP leases and
        host hints fetched anyway; without ``luci-rpc`` (an ACL that does not
        grant it), from the dnsmasq lease file or odhcpd instead.

        Calls the session's ACL does not grant are skipped, not attempted:
        uhttpd would answer them like an expired session and cost a
        re-login each. :attr:`Presence.status` says why each source did or
        did not contribute. Missing optional sources are not errors; only
        authentication and connection errors are raised.

        The whole call, login included, is bounded by the client's
        ``call_timeout``: :class:`UbusTimeoutError` once it has passed.
        """
        wanted = frozenset(PresenceSource(source) for source in sources)
        if not wanted:
            raise ValueError("sources must not be empty")
        async with self._deadline("get_presence"):
            return await self._observe(wanted, scan=True)

    async def check_capabilities(self) -> Capabilities:
        """Which presence sources work with this router and account, and why not.

        Logs in again first, so the result reflects the router's current ACL.
        Then reads what :meth:`get_presence` would read, but runs
        ``arp-scan --version`` instead of a scan, and uses ``list`` (which
        rpcd answers regardless of the ACL) to report a missing package as
        :attr:`CapabilityReason.NOT_INSTALLED` rather than ``acl_denied``.

        The whole call is bounded by the client's ``call_timeout``, like
        :meth:`get_presence`.
        """
        async with self._deadline("check_capabilities"):
            await self.login()
            names = await optional("object list", self.list_object_names())
            presence = await self._observe(
                frozenset(PresenceSource),
                scan=False,
                objects=frozenset(names) if names is not None else None,
            )
            return presence.status


__all__ = ["UbusClient", "UbusError"]

# Migrating Home Assistant's `ubus` integration from `openwrt-ubus-rpc`

This maps each `openwrt-ubus-rpc` call in
`homeassistant/components/ubus/` to its `aioubus` replacement. It targets
the config-entry version of the integration from
[home-assistant/core#175799](https://github.com/home-assistant/core/pull/175799)
(`coordinator.py`, `config_flow.py`, `device_tracker.py` with
`ScannerEntity`). `device_tracker.py` needs no changes: it only reads
`coordinator.data`.

Everything becomes `async`, so the `hass.async_add_executor_job` calls go
away and the coordinator's `_update` becomes `_async_update_data` itself.

## Summary

| `openwrt-ubus-rpc` (sync) | `aioubus` (async) | Returns |
|---|---|---|
| `Ubus(f"http://{host}/ubus", user, pw)` | `UbusClient(host, user, pw, session=async_get_clientsession(hass))` | — |
| `ubus.connect()` | `await client.login()` | `SessionInfo`; raises instead of returning `None` |
| `ubus.session_id is None` check, `PermissionError` retry in `_update` | delete it | handled by the library |
| `ubus.get_hostapd()` | `await client.list_hostapd_interfaces()` | `tuple[str, ...]` of interface names |
| `ubus.get_hostapd_clients(name)` | `await client.get_hostapd_clients(name)` | `HostapdClients` |
| `ubus.get_uci_config("dhcp", "dnsmasq")` + `ubus.file_read(path)` + parsing | `await client.get_dnsmasq_leases()` | `tuple[DnsmasqLease, ...]` |
| `ubus.get_dhcp_method("ipv4leases")` + MAC reformatting | `await client.get_odhcpd_ipv4_leases()` | `tuple[OdhcpdLease, ...]` |
| *(new, optional)* | `await client.get_host_hints()` | `dict[str, HostHint]`: names and IPs of all known hosts; **not** presence |
| *(new, ≥ 0.5.0)* | `await client.get_presence()` | `Presence`: wired and Wi-Fi clients present during this call |

## Behaviour changes

- **Errors are raised, not returned as `None`.** `openwrt-ubus-rpc` returns
  `None`, raises `PermissionError`/`ConnectionError`, or raises `TypeError`
  when the HTTP request fails. `aioubus` raises a subclass of `UbusError`
  instead. The `TypeError` workarounds go away. Map the errors like this:

  | `aioubus` exception | `config_flow.py` | `coordinator.py` |
  |---|---|---|
  | `UbusAuthenticationError` (wrong credentials) | `invalid_auth` | `UpdateFailed` for now; `ConfigEntryAuthFailed` once the reauth flow exists (PR 4) |
  | `UbusConnectionError` (unreachable, timeout, TLS, HTTP error) | `cannot_connect` | `UpdateFailed` |
  | any other `UbusError` | `cannot_connect` | `UpdateFailed` |

  Don't raise `ConfigEntryAuthFailed` before the integration has
  `async_step_reauth`. Home Assistant starts a reauth flow when it sees that
  exception, and the flow fails without that step.
- **Session expiry is handled inside the library.** On an expired or
  reboot-invalidated session the client logs in once and retries once. The
  `session_id is None` check, `_login()` and the double `_read_clients()`
  attempt in `_update` go away. A `UbusPermissionError` that does reach the
  integration is a real ACL problem.
- **MAC addresses are lowercase with colons** (`aa:bb:cc:dd:ee:ff`)
  everywhere, including odhcpd's unseparated form. hostapd keys were
  already lowercase, so the MACs in `coordinator.data`, and with them the
  entity unique IDs, do not change. The `.upper()` calls in `_name_for`,
  `_dnsmasq_mac2name` and `_odhcpd_mac2name` and the colon insertion go
  away. Use `.lower()` (or `homeassistant.helpers.device_registry.format_mac`)
  on any MAC that does not come from `aioubus` before looking it up.
- **The URL is built from parts.** `http://{host}/ubus` becomes
  `UbusClient(host, ...)`. HTTPS, which the integration does not offer yet,
  is `scheme="https"` plus `verify_ssl` or `ssl_context`.
- **Return values are typed models**, not raw dicts. Field names are shown
  below.

## `config_flow.py`

`validate_connection` becomes a coroutine and no longer runs in an
executor:

```python
# before
def validate_connection(data: dict[str, Any]) -> None:
    ubus = Ubus(f"http://{data[CONF_HOST]}/ubus", data[CONF_USERNAME], data[CONF_PASSWORD])
    try:
        session_id = ubus.connect()
    except PermissionError as err:
        raise InvalidAuth from err
    except (ConnectionError, TypeError) as err:
        raise CannotConnect from err
    if session_id is None:
        raise InvalidAuth


# after
from aioubus import UbusAuthenticationError, UbusClient, UbusError
from homeassistant.helpers.aiohttp_client import async_get_clientsession


async def validate_connection(hass: HomeAssistant, data: dict[str, Any]) -> None:
    client = UbusClient(
        data[CONF_HOST],
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        session=async_get_clientsession(hass),
    )
    try:
        await client.login()
    except UbusAuthenticationError as err:
        raise InvalidAuth from err
    except UbusError as err:
        raise CannotConnect from err
```

In `async_step_user` and `async_step_import`, replace
`await self.hass.async_add_executor_job(validate_connection, data)` with
`await validate_connection(self.hass, data)`.

The client uses Home Assistant's shared `aiohttp` session, so it needs no
`close()`.

## `coordinator.py`

### `__init__`

```python
# before
self.ubus = Ubus(
    f"http://{self.host}/ubus",
    config_entry.data[CONF_USERNAME],
    config_entry.data[CONF_PASSWORD],
)
self._hostapd: list[str] = []
self._leasefile: str | None = None

# after
self.client = UbusClient(
    self.host,
    config_entry.data[CONF_USERNAME],
    config_entry.data[CONF_PASSWORD],
    session=async_get_clientsession(hass),
)
self._hostapd: tuple[str, ...] = ()
```

`_leasefile` goes away: `get_dnsmasq_leases()` resolves the lease file from
UCI itself.

### `_async_update_data`, `_update`, `_login`

All three collapse into one method. Login and the retry after a rejected
session happen inside the client:

```python
from aioubus import UbusAuthenticationError, UbusError


async def _async_update_data(self) -> dict[str, str | None]:
    try:
        return await self._read_clients()
    except UbusAuthenticationError as err:
        # Becomes ConfigEntryAuthFailed once the reauth flow exists (PR 4).
        raise UpdateFailed(f"Invalid credentials for ubus at {self.host}") from err
    except UbusError as err:
        raise UpdateFailed(f"Error querying ubus at {self.host}") from err
```

### `_read_clients`, `_fetch_hostapd_clients`, `_name_for`

```python
# before
for interface in self._hostapd:
    if result := self.ubus.get_hostapd_clients(interface):
        clients.update(result["clients"])
...
return {mac: self._name_for(mac) for mac, client in clients.items() if client["authorized"]}

# after
from aioubus import HostapdClient, UbusObjectNotFoundError


async def _read_clients(self) -> dict[str, str | None]:
    clients = await self._fetch_hostapd_clients()
    if self._mac2name is None:
        self._mac2name = await self._generate_mac2name()
    names = self._mac2name or {}
    return {mac: names.get(mac) for mac, station in clients.items() if station.authorized}


async def _fetch_hostapd_clients(self) -> dict[str, HostapdClient]:
    if not self._hostapd:
        if not (interfaces := await self.client.list_hostapd_interfaces()):
            raise UpdateFailed(f"No hostapd data from ubus at {self.host}")
        self._hostapd = interfaces
    clients: dict[str, HostapdClient] = {}
    for interface in self._hostapd:
        try:
            result = await self.client.get_hostapd_clients(interface)
        except UbusObjectNotFoundError:
            # The interface went away (radio restart); rediscover next time.
            self._hostapd = ()
            continue
        clients.update(result.clients)
    return clients
```

`_name_for` is no longer needed: keys are already lowercase, so
`names.get(mac)` works directly. The old code skipped an interface whose
`get_hostapd_clients` returned `None`. `aioubus` raises
`UbusObjectNotFoundError` instead, so catch it and drop the cached
interface list.

`HostapdClient` also has `associated`, `signal` (dBm), byte, packet and rate
counters, and the untouched entry in `raw`. Filtering on `authorized` stays
in the integration.

### `_generate_mac2name`, `_dnsmasq_mac2name`, `_odhcpd_mac2name`

The lease-file lookup, the line parsing and the odhcpd MAC reformatting
move into the library. The "return `None` to retry on the next update"
behaviour maps to `UbusNotFoundError`, which covers a missing lease file and
a missing `dhcp` object (no full `odhcpd`). A missing `dnsmasq` UCI section
is not an error; the default lease file is used instead:

```python
from aioubus import UbusNotFoundError


async def _generate_mac2name(self) -> dict[str, str] | None:
    """Build the MAC-to-hostname map. Returns None to retry if unavailable."""
    try:
        if self.dhcp_software == "dnsmasq":
            leases = await self.client.get_dnsmasq_leases()
        elif self.dhcp_software == "odhcpd":
            leases = await self.client.get_odhcpd_ipv4_leases()
        else:
            return {}
    except UbusNotFoundError:
        return None
    return {lease.mac: lease.hostname for lease in leases if lease.mac and lease.hostname}
```

Other errors (connection, permission) propagate to `_async_update_data` and
become `UpdateFailed`, as `ConnectionError` did before.

- `get_dnsmasq_leases()` reads the `leasefile` option of the first `dnsmasq`
  section in `/etc/config/dhcp`, falling back to `/tmp/dhcp.leases`. Pass
  `path=` to skip the UCI lookup. dnsmasq's `*` (no hostname) becomes
  `None`, so a host without a name no longer maps to the string `"*"`.
- `OdhcpdLease` also has `interface`, `ip_address`, `valid` and `flags`. An
  empty hostname from odhcpd becomes `None`.
- `uci_get_config()`, `uci_get_section()`, `uci_get_option()` and
  `file_read()` remain available if the integration needs the raw values.

## Optional: `get_host_hints` as a name source

On devices with LuCI, `get_host_hints()` returns a name and IP addresses for
every host the router knows about, including wired ones:

```python
hints = await self.client.get_host_hints()
names = {mac: hint.name for mac, hint in hints.items() if hint.name}
```

It can replace or supplement the DHCP lease lookup in `_generate_mac2name`,
but it does not replace the hostapd scan. Host hints merge the neighbour
table, DHCP leases, `/etc/ethers`, static leases and the router's own
interfaces, so they include stale entries and never say whether a host is
online. Keep using `get_hostapd_clients()` to decide `is_connected`.

## Later: `get_presence()` for wired and Wi-Fi clients (aioubus ≥ 0.5.0)

`get_presence()` replaces the hostapd scan and works on routers without
radios. It combines, per call, `iwinfo assoclist` (with `hostapd get_clients`
as fallback), an `arp-scan` of the known LAN addresses and the kernel's
`REACHABLE` neighbours. The library keeps no state between calls, so the
integration needs none either: no `consider_home`, no last-seen tracking.

```python
async def _read_clients(self) -> dict[str, str | None]:
    presence = await self.client.get_presence()
    if not presence.arp_scan_available:
        ...  # e.g. a repair issue: "apk add arp-scan" (Wi-Fi + neighbours still work)
    names = self._mac2name or {}
    return {mac: names.get(mac) for mac in presence.clients}
```

- `get_presence()` raises only `UbusAuthenticationError` and
  `UbusConnectionError`; map them as above. A router without radios is not
  an error (`wifi_available` is `False`), so the `UpdateFailed` for "no
  hostapd data" goes away.
- Each `PresentClient` has `ip_address`, `sources` (`wifi`, `arp`,
  `neighbor`) and `interface`, if the entity should expose them.
- As root, `get_presence()` needs only `apk add arp-scan`. A dedicated
  account needs the `iwinfo` and `file exec` entries of the README's ACL.

## Requirements and ACL

`get_host_hints()` and the other `luci-rpc` calls need `rpcd-mod-luci`, and
`get_dnsmasq_leases()` needs `rpcd-mod-file`; both are installed with LuCI.
`get_odhcpd_ipv4_leases()` needs the full `odhcpd` package. To run the
integration without root, see the README section *Minimal ACL for a
non-root account*. Root's default ACL on OpenWrt 25.12 does **not** allow
`hostapd.* get_clients` or reading `/tmp/dhcp.leases`; see the README section
*ACLs: root and a non-root account*.

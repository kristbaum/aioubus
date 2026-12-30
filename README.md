# aioubus

Async Python client for OpenWrt's **ubus HTTP/JSON-RPC API** — the `/ubus`
endpoint served by `uhttpd-mod-ubus` (or `nginx-mod-ubus`) that LuCI itself
uses. Built for use as the dependency of a Home Assistant integration:
native `asyncio`, an injectable `aiohttp.ClientSession`, typed models, a real
exception hierarchy, and no Home Assistant imports.

```bash
pip install aioubus
```

Requires Python 3.14+ (what Home Assistant currently supports), `aiohttp`
and `yarl`.

## Why

- **`luci-mod-rpc` is gone.** OpenWrt removed it from LuCI master in
  [`3476cb26b0b`](https://github.com/openwrt/luci/commit/3476cb26b0b)
  (2026-08-07). It survives in the `openwrt-22.03`…`openwrt-25.12` branches
  only, so anything built on it (e.g. `openwrt-luci-rpc`) has about one
  release left. Its `get_all_connected_devices(only_reachable=True)`, which
  Home Assistant's `luci` integration uses, lists the `REACHABLE` entries of
  the router's IPv4 neighbour table. The equivalent here is
  `get_presence(sources={PresenceSource.NEIGHBOR})`, except that WAN
  neighbours (the ISP's router) are left out. For root on a router with LuCI
  it needs no extra package or ACL. The default, all sources, adds Wi-Fi
  association and, with `arp-scan` installed, idle clients that still answer
  ARP.
- **The existing ubus library is synchronous.**
- **What this adds:** presence detection for every client on the LAN
  (wired, Wi-Fi on the router, Wi-Fi on bridged access points) from fresh
  router observations (`get_presence()`), `luci-rpc getHostHints`
  for names, HTTPS with certificate verification, native async, and
  automatic recovery from expired sessions.

## Quick start

```python
import asyncio

from aioubus import UbusClient


async def main() -> None:
    async with UbusClient("192.168.1.1", "root", "password") as client:
        board = await client.get_system_board()
        print(board.model, board.release.version)
        for mac, host in (await client.get_host_hints()).items():
            print(mac, host.name, host.ipv4_addresses)


asyncio.run(main())
```

Every example below is a snippet for the asyncio REPL (`python -m asyncio`,
which allows top-level `await`), run after this setup:

```python
from aioubus import UbusClient

client = UbusClient("192.168.1.1", "root", "password")
```

## Supported OpenWrt versions

aioubus follows OpenWrt's
[security support policy](https://forum.openwrt.org/t/openwrt-changes-to-the-security-support-policy/256452)
(2026-12-19): one stable series at a time, supported until the next major
release is published. Supported today: **OpenWrt 25.12** and `main`.
Development and the QEMU lab use 25.12.7.

24.10 is end of life (September 2026) and no longer supported. Its captured
bodies stay in `tests/fixtures/openwrt-24.10.8*` as parser regression tests,
and the code does not reject older releases, but nothing is verified there
any more.

## What the device needs

| Feature | ubus object | OpenWrt package | Installed by default with LuCI |
|---|---|---|---|
| HTTP endpoint `/ubus` | — | `uhttpd-mod-ubus` (or `nginx-mod-ubus`) | yes |
| Login, sessions | `session` | `rpcd` | yes |
| `get_host_hints`, `get_dhcp_leases`, `get_network_devices`, `get_wireless_devices`, `get_board_json` | `luci-rpc` | `rpcd-mod-luci` | yes (dependency of `luci-base`) |
| `file_read`, `get_dnsmasq_leases` | `file` | `rpcd-mod-file` | yes (dependency of `luci-base`) |
| `uci_get_*` | `uci` | `rpcd` | yes |
| `get_system_board` | `system` | `procd` | always |
| `get_hostapd_clients`, `list_hostapd_interfaces` | `hostapd.<iface>` | `hostapd`/`wpad` (ubus support is built in) | on devices with Wi-Fi |
| `get_iwinfo_assoclist` | `iwinfo` | `rpcd-mod-iwinfo` | yes (dependency of `luci-base`) |
| `file_exec`, `get_ipv4_neighbors`, `get_ipv6_neighbors` | `file` | `rpcd-mod-file` (`/sbin/ip` is busybox) | yes |
| `arp_scan` | `file` | `rpcd-mod-file` + **`arp-scan`** (`apk add arp-scan`, official feed, about 216 KiB with `libpcap1`); for a non-root account also the wrapper `/usr/libexec/aioubus-arp-scan` from [`openwrt/setup.sh`](openwrt/setup.sh) | no |
| `ping_scan` | `file` | `rpcd-mod-file` + the wrapper `/usr/libexec/aioubus-ping6` from [`openwrt/setup.sh`](openwrt/setup.sh), root included | no |
| `get_presence` | all of the above | LuCI plus `arp-scan` for clients that are not on the router's own Wi-Fi | `arp-scan` no |
| `get_odhcpd_ipv4_leases` | `dhcp` | full `odhcpd` (**not** `odhcpd-ipv6only`, the default on 25.12) serving DHCPv4 | no |

Note that the procedures from `rpcd-mod-luci` live on the **`luci-rpc`**
object. The separate `luci` object belongs to LuCI's ucode backend and does
not have them.

A missing object raises `UbusObjectNotFoundError`; a missing procedure raises
`UbusMethodNotFoundError`. Both are subclasses of `UbusNotFoundError`.

## Connecting

```python
import aiohttp, ssl
from aioubus import UbusClient

# HTTPS with uhttpd's default self-signed certificate:
https_client = UbusClient("192.168.1.1", "root", "password", scheme="https", verify_ssl=False)

# HTTPS trusting a specific certificate:
ctx = ssl.create_default_context(cafile="/path/to/uhttpd.crt")
pinned_client = UbusClient("router.lan", "root", "password", scheme="https", ssl_context=ctx)

# Custom port, endpoint path, timeouts and session lifetime:
tuned_client = UbusClient(
    "192.168.1.1",
    "root",
    "password",
    port=8080,
    path="/ubus",
    timeout=10.0,
    call_timeout=60.0,
    session_timeout=600,
)

# Share an existing aiohttp session (it will not be closed by the client):
session = aiohttp.ClientSession()
shared_client = UbusClient("192.168.1.1", "root", "password", session=session)
```

| Argument | Default | Meaning |
|---|---|---|
| `scheme` | `"http"` | `"http"` or `"https"` |
| `port` | scheme default | TCP port |
| `path` | `"/ubus"` | endpoint path (uhttpd's `-u` option) |
| `verify_ssl` | `True` | verify the server certificate for HTTPS |
| `ssl_context` | `None` | custom `ssl.SSLContext`; overrides `verify_ssl` |
| `timeout` | `10.0` | total timeout per HTTP request, in seconds |
| `call_timeout` | `60.0` | end-to-end deadline in seconds of the composite calls (`get_presence`, `check_capabilities`, `arp_scan`, `get_dnsmasq_leases`, `list_lan_interfaces`, `list_wifi_ap_interfaces`), which run several requests each, login included; `None` disables it |
| `session_timeout` | `None` (rpcd default, 300 s) | idle timeout requested at login |
| `session` | `None` | an `aiohttp.ClientSession` to use; created and owned by the client otherwise |

The client is an async context manager. `close()` closes the HTTP session only
if the client created it.

```python
async with UbusClient("192.168.1.1", "root", "password") as scoped:
    print((await scoped.get_system_board()).model)
# Without `async with`, call `await scoped.close()` when done.
```

`client.url` is the endpoint URL, and `client.logged_in` tells whether the
client holds a session that it believes to be valid.

Redirects: routers with LuCI usually answer HTTP with a redirect to HTTPS
(uhttpd's `redirect_https`). The client follows that one redirect, from
`http://` to `https://` on the same host and path, and uses HTTPS from then
on (`client.url` changes). `verify_ssl` still applies, so with OpenWrt's
self-signed certificate this works only with `verify_ssl=False`; otherwise
`UbusSSLError` says that the router redirected to HTTPS. Any other redirect
(another host or path, or back to HTTP) is not followed, so the login is
never re-sent to a URL you didn't configure: `UbusHttpError` names the
target.

## Sessions and expiry

You do not need to log in explicitly: the first call does it.

```python
info = await client.login()  # SessionInfo(timeout=300, expires=299, acls={...})
info.acls["ubus"]["luci-rpc"]  # ('getHostHints', 'getDHCPLeases', ...)
info = await client.renew_session()  # force a fresh session
```

`login()` raises `UbusAuthenticationError` for wrong credentials. The session
token is never exposed, logged or included in error messages, and neither is
the password.

rpcd sessions expire after `timeout` seconds without use (300 s by default;
every authorized call restarts the timer) and are lost when rpcd restarts or
the router reboots. The client handles this as follows:

1. It tracks the expected expiry locally and logs in again before a call if
   the session has lapsed.
2. If the web server still rejects the session — JSON-RPC error `-32002`
   *Access denied* (or `-32001` *Session not found*) — it logs in **once**
   and retries the call **once**. Concurrent calls that are rejected at the
   same time share that one re-login.
3. If the retry is rejected again, the session is valid but lacks access:
   `UbusPermissionError` is raised. If the re-login fails, the error from
   the login is raised (e.g. `UbusAuthenticationError`).

An expired session is indistinguishable from an ACL denial at the HTTP layer
(both are `-32002`), which is why the one retry is needed. A ubus
`PERMISSION_DENIED` *status* (6) returned by a procedure is not retried: uhttpd
has already validated the session before the procedure runs, so status 6
comes from the procedure's own ACL check (e.g. `file.read` of a path outside
the ACL, or `uci get` of a config no ACL names, including one that does not
exist).

## API

All MAC addresses returned by the library are normalized to **lowercase,
colon-separated** form (`aa:bb:cc:dd:ee:ff`), regardless of how the
procedure reports them (`getHostHints` uses uppercase, odhcpd uses
`aabbccddeeff`). `aioubus.normalize_mac()` applies the same normalization.

### `get_host_hints()` — all known hosts

`luci-rpc getHostHints`. Merges the kernel neighbour table (ARP/NDP), DHCP
leases, `/etc/ethers`, static leases from UCI, the router's own interfaces,
and reverse DNS. Requires `rpcd-mod-luci`.

```python
hints = await client.get_host_hints()  # dict[str, HostHint], keyed by MAC
for mac, host in hints.items():
    print(mac, host.name, host.ipv4_addresses, host.ipv6_addresses)
```

`HostHint` has `mac`, `ipv4_addresses`, `ipv6_addresses` and `name` (`None`
if no source supplied a hostname). The hints say nothing about whether a host
is wired or wireless, or online right now: a static lease for a device that
is switched off appears with empty address lists, and the router's own
interfaces are included. Use them for names only, never for presence; see
`get_presence()`.

### `get_presence()` — who is present right now

Asks the router, during this one call, which clients it can see. A client is
**present** if any of these holds:

- it is associated and `authorized` on one of the router's own AP interfaces
  (`iwinfo assoclist`; `hostapd get_clients` where iwinfo is denied or
  missing). The AP interfaces come from `luci-rpc getWirelessDevices` if
  the ACL grants it, otherwise from the `hostapd.*` objects in ubus `list`,
- it replied to this call's ARP scan (`arp-scan`),
- it has no known IPv4 address on the LAN and replied to this call's IPv6
  ping, or
- the kernel's IPv4 or IPv6 neighbour table has it as `REACHABLE` on a LAN
  device.

```python
presence = await client.get_presence()
for mac, present in presence.clients.items():
    print(mac, present.hostname, present.ip_address, sorted(present.sources), present.interface)
print(presence.wifi_available, presence.arp_scan_available)
```

`Presence`: `clients` (`PresentClient` keyed by MAC), `wifi_available` (at
least one AP interface could be read) and `arp_scan_available` (`arp-scan`
is installed and the ACL allows it). `PresentClient`: `mac`, `ip_address`
(IPv4 if known, else IPv6), `sources` (a subset of
`{"wifi", "arp", "neighbor", "ping"}`) and `interface` (the AP interface for Wi-Fi clients, the LAN device otherwise)
and `hostname`: the name from the DHCP lease (as the client sent it, `nas`),
else from host hints (static leases, `/etc/hosts`, reverse DNS:
`homeserver.lan`), else `None`. Both sources are fetched for the scan
anyway, so names cost no extra request. Without `luci-rpc` (an ACL that does
not grant it), names come from the dnsmasq lease file or odhcpd instead.

The ARP targets are the IPv4 addresses that host hints, DHCPv4 leases and
the neighbour table associate with a MAC, grouped by the LAN subnet that
contains them. The router's own addresses and clients already seen on Wi-Fi
are left out, and whole subnets are never scanned. LAN devices are those
that are up, have a subnet and are not WAN (`list_lan_interfaces()`).

#### Which clients are seen, and limitations

| Setup | What `get_presence()` on the router reports |
|---|---|
| One OpenWrt router with Wi-Fi | Its Wi-Fi clients (`wifi`) and every other LAN client (`arp`, `neighbor`) |
| One OpenWrt router, wired clients only (Wi-Fi off or absent) | Every LAN client (`arp`, `neighbor`); `wifi_available` is `False`, which is not an error |
| OpenWrt router plus access points bridged into its LAN (dumb APs, any brand) | Every client, whichever AP it is on, as `arp`/`neighbor`. Roaming between APs changes nothing |
| Several routers, each with its own subnet and NAT | Only the clients on this router's own LAN. Clients behind another router are invisible: their MACs never reach this LAN. Not supported |

- Only addresses that host hints, DHCPv4 leases or the neighbour table know
  are scanned. A device with a static IP that the router has never seen
  stays invisible until it sends traffic to or through the router.
- Clients without IPv4, and LANs without it, are found over IPv6: up to four
  addresses per client from the IPv6 neighbour table and host hints are
  pinged. This needs the ACL and the wrapper from the current
  [`openwrt/setup.sh`](openwrt/setup.sh); with an older setup, `ping` is
  `acl_denied` or `not_installed` and the IPv4 sources work as before. A
  client that ignores pings may be missed in single polls. A silent client
  with only a link-local address can't be found once the router has dropped
  it from the neighbour table.
- A LAN device with only IPv6 subnets counts only if the WAN devices could be
  read, and one with only a link-local address never does.
- Guest networks and VLANs count when they are on the LAN side: up, with an
  IPv4 subnet, not WAN.
- Phones in power save answer ARP late or not at all. In the field test
  under *Presence and grace periods*, ARP alone missed 3 of 33 polls while
  the phone was home; ARP **or** `REACHABLE` missed none. Idle iOS and
  Android phones behind a bridged AP, with and without `proxy_arp` on the
  AP, have not been measured over longer periods.

Nothing is remembered between calls; see *Presence and grace periods*
below. Missing optional sources are not errors: without radios
`wifi_available` is `False`; without `arp-scan`, `arp_scan_available` is
`False` and Wi-Fi and neighbour results are still returned. Only
authentication and connection errors (`UbusAuthenticationError`,
`UbusConnectionError`) are raised.

On a router running LuCI, `get_presence()` makes about ten requests: the
discovery calls run concurrently, then one `iwinfo assoclist` per AP and
one `arp-scan` per LAN device (up to 256 targets each; a scan of 74 targets
took 1.6 s on an ath79 router). With the default ACL, root needs only
`apk add arp-scan`. For other accounts, see the ACL section.

#### Choosing sources, and checking what works

```python
from aioubus import CapabilityReason, PresenceSource

# Only Wi-Fi, e.g. one config entry per AP: no LAN devices, neighbour
# table or ARP scan are read.
presence = await client.get_presence(sources={PresenceSource.WIFI})

wifi = presence.status.sources[PresenceSource.WIFI]
if not wifi.usable:
    print(wifi.reason, wifi.package, sorted(wifi.missing))

caps = await client.check_capabilities()  # e.g. once, in a setup flow
for source, status in caps.sources.items():
    print(source, status.reason)
```

`sources` takes `PresenceSource` members or their strings (`"wifi"`,
`"arp"`, `"neighbor"`, `"ping"`); the default is all four. An empty set, or an
unknown name, raises `ValueError`.

`get_presence()` checks every call against the ACL that rpcd returned at
login and skips the calls it does not grant, instead of sending them: a
denied procedure would cost a re-login each (see the ACL section). With the
ACL from the old Home Assistant docs a poll is 6 requests and no re-login,
instead of 24 requests with 4 re-logins. After calls were skipped,
the client logs in again at most every 10 minutes, so an ACL that was
widened on the router is picked up without a restart.

`Presence.status` (a `Capabilities`) says what each part did in this call:
`sources` has one `SourceStatus` per requested source, `inputs` one per
piece of data those sources needed:

| Input | What it is | Needed by |
|---|---|---|
| `host_hints` | `luci-rpc getHostHints` | ARP targets, names |
| `dhcp_leases` | `luci-rpc getDHCPLeases` | ARP targets, names. Without it, names come from the dnsmasq lease file or odhcpd, which this status does not cover |
| `network_devices` | `luci-rpc getNetworkDevices` | `arp` and `neighbor` (the LAN devices and the router's own addresses) |
| `wan_config` | UCI `network`/`firewall` or `board.json` | `arp` and `neighbor` (which devices are WAN) |

`SourceStatus.reason` is a `CapabilityReason`:

| Reason | Meaning |
|---|---|
| `ok` | Worked |
| `not_applicable` | Nothing to read, e.g. `wifi` on a router without an enabled AP interface, or `ping` when every known client has IPv4 or was just reachable. Not an error |
| `acl_denied` | The account's ACL does not grant a call this needs; see the ACL section |
| `not_installed` | A package is missing; `package` names it (`arp-scan`, `rpcd-mod-iwinfo`, `rpcd-mod-luci`, `rpcd-mod-file`) |
| `missing_dependency` | Works itself, but an input it needs does not; `missing` lists the inputs |
| `no_targets` | `arp` only: `arp-scan` works, but no address was known to scan |
| `error` | The router answered with another error or a malformed payload |

`usable` is true for `ok` and `no_targets`.

`check_capabilities()` returns the same `Capabilities` for all sources
without scanning: it logs in again (so the router's current ACL counts),
runs `arp-scan --version` instead of a scan, and asks `list` which ubus
objects exist. rpcd answers `list` regardless of the ACL, so a call that the
ACL does not grant and whose object is missing is reported as
`not_installed` with its package, not as `acl_denied`. In `get_presence()`
that distinction is not made, to keep the poll at one round of requests.

### `get_iwinfo_assoclist(device)` and `list_wifi_ap_interfaces()`

`iwinfo assoclist` for one wireless interface. Unlike `hostapd get_clients`,
root's default ACL allows it, and it reports per-station inactivity.
`list_wifi_ap_interfaces()` returns the AP interfaces of enabled radios that
are up (from `getWirelessDevices`), or `()` on a device without wireless.
With the documented ACL, which leaves `getWirelessDevices` out because it
returns the Wi-Fi keys, it returns the interfaces of the `hostapd.*` objects
instead, without sending the denied call.

```python
for iface in await client.list_wifi_ap_interfaces():  # e.g. ('phy0-ap0',)
    for station in await client.get_iwinfo_assoclist(iface):
        print(station.mac, station.authorized, station.inactive_ms, station.signal)
```

`WifiStation`: `mac`, `authorized`, `authenticated`, `inactive_ms`,
`connected_time` (s), `signal`, `signal_avg`, `noise` (dBm),
`rx_bytes`/`tx_bytes`, `rx_packets`/`tx_packets`, `rx_rate`/`tx_rate`
(kbit/s), and the untouched entry in `raw` (`thr`, MCS, `mesh *`, …).

### `arp_scan(interface, targets, *, retry=2)`

Runs `arp-scan -I <interface> -q -x --retry=<retry> <ip>…` through
`file exec` and returns `{mac: ip}` for the hosts that replied. Targets must
be IPv4 literals and the interface a valid device name (`ValueError`
otherwise); they are sent in chunks of 256.

It runs the wrapper `/usr/libexec/aioubus-arp-scan` that
[`openwrt/setup.sh`](openwrt/setup.sh) and `rpcd-acl-aioubus` install, which
accepts only these arguments. If the wrapper is missing or the ACL does not
grant it, `/usr/bin/arp-scan` itself is run, as root's LuCI ACL allows. The
command that worked is used until the next login.

```python
replies = await client.arp_scan("br-lan", ["192.168.1.20", "192.168.1.21"])
```

Needs `apk add arp-scan`. If it is not installed,
`UbusArpScanUnavailableError` (a `UbusNotFoundError`) is raised; if the ACL
allows neither command, `UbusPermissionError`; if arp-scan exits with an error,
`UbusCallError` with the first line of its stderr.

### `ping_scan(interface, targets)`

Pings IPv6 addresses in parallel through the wrapper
`/usr/libexec/aioubus-ping6` and returns `{mac: ip}` for the clients that
answered, in up to 3 s per 64 addresses. The MACs come from the IPv6
neighbour table, read right after. Link-local targets are given without a
scope (`fe80::1`, not `fe80::1%br-lan`). A missing wrapper raises
`UbusNotFoundError`.

```python
replies = await client.ping_scan("br-lan", ["fe80::5a:3cff:feb2:2"])
```

### `get_ipv4_neighbors()`, `get_ipv6_neighbors()` and `list_lan_interfaces()`

`get_ipv4_neighbors()` runs exactly `/sbin/ip -4 neigh show` (the form that
root's ACL allows; busybox `ip` has no JSON output) and parses it into
`Neighbor` (`ip_address`, `device`, `mac`, `state`, `reachable`).
`get_ipv6_neighbors()` does the same with `-6`.

`list_lan_interfaces()` returns `LanInterface` (`device`, `addresses` as
`ipaddress.IPv4Interface`) for devices that are up, have an IPv4 subnet
(/30 or larger) and are not WAN. WAN devices come from the UCI `network`
interfaces `wan`, `wan6` and those in the firewall zone `wan`; if the
`network` config cannot be read, from `board.json`. Bridges and VLAN
devices (`br-lan`, `br-guest`, `eth0.10`) work.

```python
for n in await client.get_ipv4_neighbors():
    print(n.ip_address, n.device, n.mac, n.state)
for lan in await client.list_lan_interfaces():
    print(lan.device, [str(a) for a in lan.addresses])  # br-lan ['192.168.1.1/24']
```

### `file_exec(command, params=())`

`file exec`. Returns `ExecResult` (`code`, `stdout`, `stderr`); a non-zero
exit code is returned, not raised. A command that is not installed raises
`UbusNotFoundError`, one the ACL does not allow `UbusPermissionError`.

### `get_dhcp_leases(family=0)` — active DHCP leases

`luci-rpc getDHCPLeases`. Reads the dnsmasq and odhcpd lease files.
`family` is `0` (both), `4` or `6`. Requires `rpcd-mod-luci`.

```python
for lease in await client.get_dhcp_leases(family=4):
    print(lease.mac, lease.ip_address, lease.hostname, lease.expires)
```

`DhcpLease`: `family`, `ip_address`, `mac`, `hostname`, `expires` (seconds
remaining; `None` for an infinite lease), `interface`, `duid`, `iaid`,
`ipv6_addresses`.

### `get_hostapd_clients(interface)` and `list_hostapd_interfaces()`

`hostapd.<iface> get_clients`, and the list of `hostapd.*` objects. These
report association, authorization and signal strength, which host hints
lack, and work without `rpcd-mod-luci`. Listing needs no session.

```python
for iface in await client.list_hostapd_interfaces():  # e.g. ('phy0-ap0', 'phy1-ap0')
    result = await client.get_hostapd_clients(iface)  # 'hostapd.' prefix optional
    for mac, station in result.clients.items():
        print(iface, result.frequency, mac, station.authorized, station.signal)
```

`HostapdClients`: `interface`, `frequency` (MHz; `None` for wired 802.1X
objects), `clients` (keyed by MAC). `HostapdClient`: `authorized`,
`authenticated`, `associated`, `aid`, `signal` (dBm), `rx_bytes`/`tx_bytes`,
`rx_packets`/`tx_packets`, `rx_rate`/`tx_rate` (kbit/s), capability flags
(`wmm`, `ht`, `vht`, `he`, `mfp`, …) and the untouched entry in `raw`. Every
station is returned; filtering on `authorized` is up to you.

### `get_wireless_devices()` and `get_network_devices()`

`luci-rpc getWirelessDevices` (radios with their interfaces and iwinfo) and
`luci-rpc getNetworkDevices` (kernel network devices). Require
`rpcd-mod-luci`. On a device without Wi-Fi, `get_wireless_devices()` raises
`UbusNotFoundError`. `getWirelessDevices` returns each interface's
configuration, the Wi-Fi key included, so the minimal ACL does not grant it.

```python
for name, radio in (await client.get_wireless_devices()).items():
    print(name, radio.up, [(i.ifname, i.ssid, i.mode) for i in radio.interfaces])

for name, dev in (await client.get_network_devices()).items():
    print(name, dev.mac, dev.up, dev.devtype, dev.ipv4_addresses, dev.stats.get("rx_bytes"))
```

### `get_system_board()` and `get_board_json()` — device info

`system board` (procd, always present) gives model, hostname and **firmware
version**. `luci-rpc getBoardJSON` returns `/etc/board.json`: hardware
description (model id/name, default network layout), but **no firmware
version**.

```python
board = await client.get_system_board()
print(board.model, board.hostname, board.release.version, board.release.revision)

board_json = await client.get_board_json()
print(board_json.model_id, board_json.model_name, board_json.raw.get("network"))
```

### `uci_get_config()`, `uci_get_section()`, `uci_get_option()`

`uci get` at the three levels it supports. Option values are `str`, or
`tuple[str, ...]` for UCI lists.

```python
sections = await client.uci_get_config("dhcp", section_type="dnsmasq")
lan = await client.uci_get_section("dhcp", "lan")
print(lan.type, lan.options.get("leasetime"))
iface = await client.uci_get_option("dhcp", "lan", "interface")  # 'lan'
```

`UciSection`: `name`, `type`, `anonymous`, `index`, `options`. Sections
from `uci_get_config` are ordered as in the file.

A missing section or option raises `UbusNotFoundError` (rpcd answers status 0
with no payload). A missing config raises `UbusPermissionError`, because rpcd
checks the session's `uci` ACL first. That ACL lists config names, and none
lists a config that does not exist. This holds for root too: root's login
grants every ACL *group*, not every config.

### `file_read()` and `file_read_bytes()`

`file read`. Requires `rpcd-mod-file`, and the path must be allowed by the
session's `file` ACL (otherwise `UbusPermissionError`). This applies to
`root` too: root's ACL is the union of the installed LuCI ACL files, which
include `/tmp/dhcp.leases` and `/etc/board.json` but not, for example,
`/etc/openwrt_release`. rpcd refuses files of 256 KiB or more
(`UbusNotSupportedError`).

```python
text = await client.file_read("/tmp/dhcp.leases")
data = await client.file_read_bytes("/etc/board.json")  # base64 transfer
```

### `get_dnsmasq_leases(path=None)`

Reads and parses dnsmasq's lease file. Without `path`, it uses the
`leasefile` option of the first `dnsmasq` section in `/etc/config/dhcp`
(falling back to `/tmp/dhcp.leases`). If the ACL does not grant `uci` read
access to `dhcp`, as with the ACL from older Home Assistant docs, it reads
`/tmp/dhcp.leases` directly. `parse_dnsmasq_leases(text)` is available
separately.

The other parsers are exported too, for tests that feed captured payloads:
`parse_host_hints`, `parse_dhcp_leases`, `parse_odhcpd_leases`,
`parse_iwinfo_assoclist`, `parse_ip_neighbors`, `parse_arp_scan` and
`parse_ping_scan`.

```python
for lease in await client.get_dnsmasq_leases():
    print(lease.mac, lease.ip_address, lease.hostname, lease.expires_at)
```

`DnsmasqLease`: `expires_at` (Unix time; `None` if infinite), `mac` (`None`
for non-Ethernet hardware addresses), `hwaddr` (as written), `ip_address`,
`hostname`, `client_id`.

### `get_odhcpd_ipv4_leases()`

odhcpd's `dhcp ipv4leases`, for setups where odhcpd serves DHCPv4. Requires
the full `odhcpd` package; with `odhcpd-ipv6only` the method does not exist
and `UbusMethodNotFoundError` is raised.

```python
for lease in await client.get_odhcpd_ipv4_leases():
    print(lease.interface, lease.mac, lease.ip_address, lease.hostname, lease.flags)
```

`OdhcpdLease`: `interface`, `mac`, `ip_address`, `hostname` (`None` when
odhcpd reports an empty name), `valid` (seconds; `None` if infinite),
`flags` (`bound`, `static`, `broken-hostname`), `accept_reconfigure`, `duid`,
`iaid`.

### `call()` — anything else

The escape hatch for procedures without a wrapper. Arguments can be given as
a mapping, keywords, or both; it returns the raw payload, or `None` for
procedures that return nothing. Session handling is the same as for the
typed methods.

```python
info = await client.call("system", "info")
await client.call("uci", "get", {"config": "network", "section": "lan"})
await client.call("luci-rpc", "getDHCPLeases", family=4)
```

### `list_objects()` and `list_object_names()`

```python
names = await client.list_object_names()  # ('dhcp', 'file', 'luci-rpc', ...)
signatures = await client.list_objects("luci-rpc", "file")
signatures["file"]["read"]  # {'path': 'string', 'base64': 'boolean', ...}
```

Neither needs a session. Patterns accept a trailing `*`.

### Clean up

```python
await client.close()
```

## Errors

```
UbusError                          base; .status (ubus status) and .rpc_code (JSON-RPC code)
├── UbusConnectionError            network failure
│   ├── UbusTimeoutError           local timeout, ubus TIMEOUT (7), JSON-RPC -32003
│   ├── UbusSSLError               TLS handshake / certificate failure
│   └── UbusHttpError              non-2xx HTTP status (.http_status), e.g. wrong path → 404
├── UbusAuthenticationError        login rejected
├── UbusPermissionError            PERMISSION_DENIED (6), or -32002 after a successful re-login
├── UbusResponseError              invalid JSON or unexpected payload shape
└── UbusCallError                  any other non-zero status / JSON-RPC error
    ├── UbusInvalidArgumentError   INVALID_COMMAND (1), INVALID_ARGUMENT (2), -32602
    ├── UbusNotFoundError          NOT_FOUND (4)
    │   ├── UbusObjectNotFoundError   -32000 (object does not exist)
    │   ├── UbusMethodNotFoundError   METHOD_NOT_FOUND (3)
    │   └── UbusArpScanUnavailableError   arp-scan is not installed
    ├── UbusNoDataError            NO_DATA (5)
    └── UbusNotSupportedError      NOT_SUPPORTED (8)
```

No `aiohttp` or `json` exception escapes unwrapped (the original is kept as
`__cause__`), and a malformed or truncated payload raises
`UbusResponseError` rather than `TypeError` or `KeyError`.

## ACLs: root and a non-root account

**Root is not unrestricted.** rpcd's root login grants every installed ACL
*group* (on a stock image, LuCI's), not every procedure. Measured on OpenWrt
25.12.6 as root with only LuCI's groups:

| Call | Root, default ACL |
|---|---|
| `luci-rpc` (`getHostHints`, `getDHCPLeases`, `getNetworkDevices`, `getWirelessDevices`, `getBoardJSON`), `system board`, `uci get dhcp`/`wireless` | allowed |
| `iwinfo assoclist` | allowed |
| `file exec /sbin/ip -4 neigh show` (exactly this command line) | allowed |
| `file exec /usr/bin/arp-scan` (any arguments) | allowed; needs `apk add arp-scan` (root may run anything as root anyway) |
| `hostapd.* get_clients` | **denied** (`-32002`) |
| `file read /tmp/dhcp.leases` (`get_dnsmasq_leases`) | **denied** (status 6) |

So `get_presence()` works as root out of the box (plus `arp-scan`), while
`get_hostapd_clients()` and `get_dnsmasq_leases()` need a custom ACL even for
root, such as the one below added to root's groups.

### Minimal ACL for a non-root account

Home Assistant does not need root. [`openwrt/setup.sh`](openwrt/setup.sh)
creates a read-only login `hass` on OpenWrt 25.12. Paste it into an SSH
session on the router as root:

```sh
# Copy-paste setup for a read-only "hass" login on OpenWrt 25.12 (ash/busybox).
# Paste into an SSH session as root, then run `passwd hass` on its own.
# Idempotent; extends a login from the old Home Assistant docs instead of
# adding a second one. Does not touch root.
apk update && apk add rpcd-mod-file rpcd-mod-iwinfo rpcd-mod-luci uhttpd-mod-ubus arp-scan
grep -q '^hass:' /etc/passwd || {
  echo 'hass:x:10001:10001:hass:/var/run/hass:/bin/false' >> /etc/passwd
  echo 'hass:x:0:0:99999:7:::' >> /etc/shadow
  echo 'hass:x:10001:' >> /etc/group
}
cat > /usr/share/rpcd/acl.d/aioubus.json <<'ACL'
{
	"aioubus": {
		"description": "Read-only access for aioubus / Home Assistant",
		"read": {
			"ubus": {
				"luci-rpc": [ "getHostHints", "getDHCPLeases", "getNetworkDevices", "getBoardJSON" ],
				"iwinfo": [ "assoclist" ],
				"hostapd.*": [ "get_clients" ],
				"dhcp": [ "ipv4leases" ],
				"system": [ "board" ],
				"uci": [ "get" ],
				"file": [ "read", "exec" ]
			},
			"uci": [ "dhcp", "firewall" ],
			"file": {
				"/tmp/dhcp.leases": [ "read" ],
				"/usr/libexec/aioubus-arp-scan": [ "exec" ],
				"/usr/libexec/aioubus-ping6": [ "exec" ],
				"/sbin/ip -4 neigh show": [ "exec" ],
				"/sbin/ip -6 neigh show": [ "exec" ]
			}
		}
	}
}
ACL
cat > /usr/libexec/aioubus-arp-scan <<'WRAPPER'
#!/bin/sh
# arp-scan for the rpcd ACL group "aioubus", which may run this script but
# not arp-scan itself: arp-scan options such as -W write files as root.
# Accepts only what aioubus sends: "--version", or
# "-I <interface> -q -x --retry=<0-10> <IPv4 address>...".

refuse() {
	echo "aioubus-arp-scan: $1" >&2
	exit 2
}

ipv4() {
	rest="$1."
	n=0
	while [ -n "$rest" ]; do
		case "${rest%%.*}" in
			[0-9] | [1-9][0-9] | 1[0-9][0-9] | 2[0-4][0-9] | 25[0-5]) ;;
			*) return 1 ;;
		esac
		rest="${rest#*.}"
		n=$((n + 1))
	done
	[ "$n" -eq 4 ]
}

[ -x /usr/bin/arp-scan ] || {
	echo "aioubus-arp-scan: /usr/bin/arp-scan is not installed" >&2
	exit 127
}

if [ "$#" -eq 1 ] && [ "$1" = --version ]; then
	exec /usr/bin/arp-scan --version
fi

[ "$#" -ge 6 ] && [ "$1" = -I ] && [ "$3" = -q ] && [ "$4" = -x ] ||
	refuse "unsupported arguments"
iface="$2"
case "$iface" in
	[A-Za-z0-9_]*) ;;
	*) refuse "invalid interface" ;;
esac
case "$iface" in
	*[!A-Za-z0-9_.:@-]*) refuse "invalid interface" ;;
esac
[ "${#iface}" -le 15 ] || refuse "invalid interface"
case "$5" in
	--retry=[0-9] | --retry=10) retry="${5#--retry=}" ;;
	*) refuse "invalid retry" ;;
esac
shift 5
for ip in "$@"; do
	ipv4 "$ip" || refuse "invalid address"
done

exec /usr/bin/arp-scan -I "$iface" -q -x "--retry=$retry" "$@"
WRAPPER
cat > /usr/libexec/aioubus-ping6 <<'PING6'
#!/bin/sh
# Pings IPv6 clients for the rpcd ACL group "aioubus", then prints the
# router's IPv6 neighbour table, which has their MAC addresses.
# Accepts only what aioubus sends: "--check", or
# "-I <interface> <IPv6 address>..." with at most 64 addresses.

refuse() {
	echo "aioubus-ping6: $1" >&2
	exit 2
}

if [ "$#" -eq 1 ] && [ "$1" = --check ]; then
	exit 0
fi

[ "$#" -ge 3 ] && [ "$#" -le 66 ] && [ "$1" = -I ] ||
	refuse "unsupported arguments"
iface="$2"
case "$iface" in
	[A-Za-z0-9_]*) ;;
	*) refuse "invalid interface" ;;
esac
case "$iface" in
	*[!A-Za-z0-9_.:@-]*) refuse "invalid interface" ;;
esac
[ "${#iface}" -le 15 ] || refuse "invalid interface"
shift 2
for ip in "$@"; do
	case "$ip" in
		*[!0-9a-f:]*) refuse "invalid address" ;;
		*:*:*) ;;
		*) refuse "invalid address" ;;
	esac
	[ "${#ip}" -le 39 ] || refuse "invalid address"
done

for ip in "$@"; do
	{
		/bin/ping6 -c 1 -W 1 -I "$iface" "$ip" ||
			/bin/ping6 -c 1 -W 2 -I "$iface" "$ip"
	} >/dev/null 2>&1 && echo "reply $ip" &
done
wait
exec /sbin/ip -6 neigh show
PING6
chmod 755 /usr/libexec/aioubus-arp-scan /usr/libexec/aioubus-ping6
for f in /usr/share/rpcd/acl.d/aioubus.json /usr/libexec/aioubus-arp-scan /usr/libexec/aioubus-ping6; do
  grep -qxF "$f" /etc/sysupgrade.conf || echo "$f" >> /etc/sysupgrade.conf
done
s=$(uci -q show rpcd | sed -n "s/^rpcd\.\([^.]*\)\.username='hass'$/\1/p" | head -n 1)
[ -n "$s" ] || { s=aioubus; uci set rpcd."$s"=login; uci set rpcd."$s".username=hass; uci set rpcd."$s".password='$p$hass'; }
uci -q get rpcd."$s".read | grep -qw aioubus || uci add_list rpcd."$s".read=aioubus
uci commit rpcd && /etc/init.d/rpcd reload
```

Then set the password, as a separate command (inside a pasted block,
`passwd` would read the following lines as the password):

```sh
passwd hass
```

What the block does:

- installs the packages from *What the device needs*, `arp-scan` included,
  so that wired clients and clients of bridged access points are detected;
- creates a system user `hass` with the shell `/bin/false`. It cannot log
  in over SSH or forward ports: dropbear rejects users whose shell is not
  in `/etc/shells`;
- installs the ACL group `aioubus` in `/usr/share/rpcd/acl.d/aioubus.json`
  and the wrapper `/usr/libexec/aioubus-arp-scan`, and lists both in
  `/etc/sysupgrade.conf`. The group may run the wrapper, not arp-scan:
  arp-scan options such as `-W <file>` write files as root, and the wrapper
  passes on only the arguments `arp_scan()` sends;
- creates the rpcd login `hass` with the password `$p$hass`, meaning "check
  `/etc/shadow`". `passwd` stores a salted SHA-256 hash there. (A hash
  from `uhttpd -m` would be MD5-crypt with an empty salt.) An existing
  `hass` login, for example from older Home Assistant docs, gets the group
  added instead, and keeps its password;
- reloads rpcd. A reload loads the new ACL and keeps existing sessions,
  unlike a restart, which logs out everyone, LuCI included.

The block is idempotent and never touches root. **If you ran it from
aioubus 0.6.0, run it again**: that version's ACL let the account run
`/usr/bin/arp-scan` with any arguments, and so overwrite files as root; it
also granted `uci get wireless` and `luci-rpc getWirelessDevices`, which
both return the Wi-Fi keys. The package
[`openwrt/rpcd-acl-aioubus`](openwrt/README.md) does the same with
`apk add`, but it is not in an OpenWrt feed yet.

The ACL on its own, as installed by the block:

```json
{
	"aioubus": {
		"description": "Read-only access for aioubus / Home Assistant",
		"read": {
			"ubus": {
				"luci-rpc": [ "getHostHints", "getDHCPLeases", "getNetworkDevices", "getBoardJSON" ],
				"iwinfo": [ "assoclist" ],
				"hostapd.*": [ "get_clients" ],
				"dhcp": [ "ipv4leases" ],
				"system": [ "board" ],
				"uci": [ "get" ],
				"file": [ "read", "exec" ]
			},
			"uci": [ "dhcp", "firewall" ],
			"file": {
				"/tmp/dhcp.leases": [ "read" ],
				"/usr/libexec/aioubus-arp-scan": [ "exec" ],
				"/usr/libexec/aioubus-ping6": [ "exec" ],
				"/sbin/ip -4 neigh show": [ "exec" ],
				"/sbin/ip -6 neigh show": [ "exec" ]
			}
		}
	}
}
```

How the ACL works:

- `ubus` grants the procedures; uhttpd checks it before every call. Remove
  the ones you do not use.
- `uci` grants read access to those config files for `uci get`.
- `file` grants paths for `file read` and commands for `file exec`. If you
  change dnsmasq's `leasefile`, grant that path instead. rpcd matches an
  `exec` entry against the **whole command line**: an entry with arguments
  (`/sbin/ip -4 neigh show`) allows exactly that command line, and an entry
  without arguments allows any arguments. That is why the ACL grants the
  wrapper `/usr/libexec/aioubus-arp-scan`, which checks its arguments, and
  not `/usr/bin/arp-scan`.
- Every entry is a glob pattern: `hostapd.*`, or `/sbin/ip -[46] neigh show`
  in LuCI's own ACL. `SessionInfo.acls` returns the patterns as granted.
- ubus `list` shows every object and method, including ones the ACL does
  not allow. It tells you what is installed, not what you may call.
- `uci` `wireless` and `luci-rpc getWirelessDevices` are deliberately
  missing: both return the Wi-Fi keys. `get_presence()` finds the AP
  interfaces through the `hostapd.*` objects in ubus `list` instead, and
  skips `getWirelessDevices` without counting it as denied.
- `uci` `network` is deliberately missing: that config can contain PPPoE
  credentials. Without it, `list_lan_interfaces()` takes the WAN device from
  `board.json`; add `network` if your WAN is not described there (e.g. a
  `wwan` uplink).
- Login itself is allowed by rpcd's built-in `unauthenticated` ACL
  (`session.login`); keep it.

With this ACL, calls outside it raise `UbusPermissionError`. `file.read` of
another path returns status 6 and is not retried; a procedure missing from
`ubus` returns `-32002` and costs one re-login before the error is raised.
`get_presence()` and `check_capabilities()` avoid this: they skip what the
ACL does not grant and report it as `acl_denied` in `Presence.status`. Other
methods send the call and let the router decide.

## Presence and grace periods (`consider_home`)

`get_presence()` reports only what the router observes during that call.
aioubus does not track presence over time: it has no last-seen state, no
grace period and no `consider_home` equivalent. This is deliberate.

- **Why not here.** A grace period is a presence calculation over time.
  This library keeps no state between calls. Home
  Assistant maintainers also rejected the same logic inside the `luci`
  integration's coordinator: integrations should report the router's state,
  not compute their own. Moving that code into the library would only hide
  it, and the state would still be lost whenever Home Assistant restarts.
- **Where it belongs: the router.** hostapd already applies a grace period.
  A station stays in `get_clients` until it has been inactive for
  `ap_max_inactivity` seconds (300 by default) and then fails hostapd's
  probe. On OpenWrt this is set per SSID with the `wifi-iface` option
  `max_inactivity` in `/etc/config/wireless`:

  ```sh
  uci set wireless.default_radio0.max_inactivity='600'
  uci commit wireless && wifi reload
  ```

  `disassoc_low_ack` (on by default) disconnects stations that stop
  acknowledging frames. Turning it off (`option disassoc_low_ack '0'`) can
  reduce flapping for phones in power-save mode. Neither option helps when a
  device turns off its Wi-Fi itself.
- **For clients found by ARP, the kernel is the debounce.** That covers wired
  clients and Wi-Fi clients of bridged access points. A client that misses
  one ARP scan usually stays `REACHABLE` in the router's neighbour table for
  a while, so "ARP reply **or** `REACHABLE`" rides over single lost replies.
  In a field test (sleeping phone behind another AP, 50 polls 30 s apart)
  an ARP reply alone missed 3 of 33 polls while the phone was home; the
  combined rule was right in 50 of 50, noticed leaving 30–60 s later and
  arrival on the next poll.
- `iwinfo assoclist` reports per-station inactivity (`WifiStation.inactive_ms`)
  for display; `get_presence()` does not use it.

`get_host_hints()` is no substitute: it includes stale entries and never
says whether a host is online (see its section above).

## Protocol notes

Taken from the sources and from captured traffic (see *Verification* below):

- The endpoint takes JSON-RPC 2.0 POSTs. `call` takes
  `params: [session, object, procedure, args]` and answers
  `result: [status]` or `result: [status, payload]`. uhttpd and nginx answer
  HTTP 200 even for errors.
- Errors detected by the web server before the procedure runs come back as a
  JSON-RPC `error` object, not as a status: `-32000` object not found,
  `-32002` access denied (also expired or unknown session), `-32003`
  timeout, `-32700` parse error. nginx sets `"id": null` in these.
- `list` needs no session. Without `params` it returns an array of object
  names. With `params` (an array of patterns) it returns
  `{object: {method: {arg: type}}}`; an empty `params` array returns `{}`.
- rpcd-mod-luci reports an infinite DHCP lease as `"expires": false`; odhcpd
  reports one as `"valid": -1`.

## Verification

| Area | Basis |
|---|---|
| Login, wrong credentials, session expiry (`-32002`), object/method not found, invalid argument, procedure `PERMISSION_DENIED`, no-payload results, request parse errors | Captured from OpenWrt 25.12.5 and 24.10.8 (uhttpd) and 24.10.8 (nginx-mod-ubus; the 24.10 bodies are kept as regression tests). Exercised live by `tests/test_live.py` on 25.12.7 over HTTP and HTTPS |
| `getHostHints`, `getDHCPLeases`, `getNetworkDevices`, `getBoardJSON`, `system board`, `uci get`, `file read`, `list` | Captured from real devices with real DHCP clients (Docker `openwrt/rootfs` x86-64 images) |
| `dhcp ipv4leases` | Captured from 25.12.5 running full odhcpd with real DHCP clients |
| The minimal ACL and `openwrt/setup.sh` | The lab provisions its restricted account with `openwrt/setup.sh`; `tests/test_live.py` checks on 25.12.7 that `get_presence()` with that account sees the Wi-Fi and LAN fakes without a single re-login. The setup block was also checked against a login from the old Home Assistant docs (extended, password kept) and on a fresh router (no password until `passwd`) |
| `hostapd.* get_clients` (2.4 GHz AP, associated stations), `getWirelessDevices` with AP and station interfaces | Captured from 25.12.5 in the QEMU lab (`real_test/`), where the radios are virtual (`mac80211_hwsim`) and five stations really associate with hostapd, and exercised live by `tests/test_live.py`. Signal and rates there come from the simulator, not from a real driver. |
| `iwinfo assoclist` | Field names checked against a response from a real radio on OpenWrt 25.12.6 (ath79), whose raw body was not kept; the fixture is derived from rpcd's `iwinfo.c` with synthetic values |
| `file exec` (`ip -4 neigh show`, `arp-scan`), status 4 when arp-scan is missing, status 6 for a command line outside the ACL, root's default ACL (table above) | Output formats, statuses and ACL behaviour observed on OpenWrt 25.12.6 with arp-scan 1.10.0 (2026-11-01) and again on 25.12.7 (2026-12-22: status 4 for an allowed but missing path, 6 for a path outside the ACL, both without a re-login; `-32002` and one re-login for a procedure outside the ACL; glob patterns in paths); fixtures derived from rpcd's `file.c` with synthetic addresses, raw bodies not kept |
| ACL checks and `Presence.status` | Live in the QEMU lab on 25.12.7 with three accounts: root and the `openwrt/setup.sh` account (every source and input `ok`), and an account with the ACL from the old Home Assistant docs (`wifi` `ok` via `hostapd`, the rest `acl_denied`, one login over two polls). Unit tests for every reason |
| `neighbor` as the replacement for `luci-mod-rpc` | Live in the QEMU lab on 25.12.7 as root without the setup block and without `arp-scan`: the `neighbor` clients are the `REACHABLE` LAN entries of `ip -4 neigh show`, `wifi` is `ok`, `arp` is `not_installed`, one login (`luci_parity` in `tests/lab_scenarios.py`, replayed in CI). Compared with `openwrt-luci-rpc` 1.1.17 on the same router (2026-12-26): the same LAN clients in four rounds; it also listed the WAN neighbours |
| OpenWrt `main` (the next major release) | Live in the QEMU lab on snapshot r39764-b1a5dd519a (2026-12-26): every lab scenario passes over HTTP and HTTPS, `luci_parity` included. `luci-mod-rpc` is not in the feed; `uhttpd-mod-ubus`, `rpcd-mod-file`, `rpcd-mod-luci` and `rpcd-mod-iwinfo` come with LuCI, whose ACL still grants root `/sbin/ip -[46] neigh show` and `iwinfo assoclist` |
| `get_presence()` rule | Field test on OpenWrt 25.12.6 (see *Presence and grace periods*); unit tests against the fixtures above; live in the QEMU lab on 25.12.7, with Wi-Fi stations and LAN fakes in all address profiles (DHCP, no hostname, fixed IP, quiet) |
| `uci get network`/`firewall` shapes, `firewall` access for root | Shape as for other `uci get` captures; root's access to `firewall` not tested |
| `hostapd.*` for wired 802.1X, 5 GHz, unauthorized stations, MFP | From source only (`hostapd/src/src/ap/ubus.c` in openwrt/openwrt, `luci.c` in openwrt/luci). The models keep the untouched payload in `raw`. |
| Infinite leases (`expires: false`, `valid: -1`), DHCPv6 leases, odhcpd's pre-2024 field names | From source only |
| Array-wrapped `list` results | From unreleased nginx-ubus-module HEAD only. OpenWrt ships revision `b2d7260`, which was captured and matches uhttpd. |

The fixtures are in `tests/fixtures/`: `openwrt-*` are raw captured bodies,
and `derived/` cites the source each one was written from;
`openwrt-25.12.5-hwsim` comes from the QEMU lab (`real_test/lab.sh capture`).
To capture from your own device, run `scripts/capture_fixtures.py`.
Contributions of hostapd captures from real Wi-Fi hardware are welcome.

## Development

```bash
uv sync
uv run pytest                 # unit tests: a local HTTP/HTTPS server replays captured bodies
uv run ruff check . && uv run ruff format --check .
uv run ty check               # type check (src, tests, scripts)
AIOUBUS_LIVE_URL=http://192.168.1.1/ubus AIOUBUS_LIVE_PASSWORD=... uv run pytest -m live
```

The live checks are in `tests/lab_scenarios.py`. `tests/test_lab_replay.py`
replays recordings of them from an OpenWrt VM (`tests/fixtures/openwrt-*-lab/`),
so they run in every `pytest` without a router. To run them live without a
spare router, `real_test/lab.sh up && real_test/lab.sh test` boots that VM
with fake LAN and Wi-Fi clients (virtual radios); `real_test/lab.sh record`
renews the recordings. See
[real_test/openwrt-presence-testlab.md](real_test/openwrt-presence-testlab.md).

`openwrt/build.sh` builds the `rpcd-acl-aioubus` package in the OpenWrt SDK
(Docker) and checks it; CI runs it.

Releases follow semantic versioning and are published to PyPI from GitHub
releases with trusted publishing (`.github/workflows/release.yml`); no API
token is stored.

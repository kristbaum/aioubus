# Changelog

This project follows [Semantic Versioning](https://semver.org/).

## Unreleased

- `rpcd-acl-aioubus` 0.3.1 is [submitted](https://github.com/openwrt/packages/pull/32083)
  to the OpenWrt packages feed instead of the LuCI feed, so it no longer
  depends on `rpcd-mod-luci`. Routers with LuCI have it already; without
  LuCI, run `apk add rpcd-mod-luci`. If it is
  missing, `get_presence()` reports the router's own Wi-Fi clients only, as
  before. No library change.
- When an account loses its permissions while the client is logged in (for
  example after `apk del rpcd-acl-aioubus`), `get_presence()` logs in again
  once instead of once per rejected call.
- `openwrt/README.md`: a package installed by hand blocks attended sysupgrades.
- Experimental: `openwrt/rpcd-mod-lanclients`, an rpcd plugin that lists the
  clients on the LAN with one ubus call. The library doesn't use it yet.

## 0.9.0 — 2026-12-30

- **IPv6-only clients and networks.** `get_presence()` also reads the IPv6
  neighbour table: a client that is `REACHABLE` there is present, with the
  source `neighbor`. A LAN without IPv4 works, too. Idle IPv6-only clients
  are not scanned for. **Router setup:** paste
  [`openwrt/setup.sh`](openwrt/setup.sh) again, or update `rpcd-acl-aioubus`
  to 0.3.0: the ACL allows `/sbin/ip -6 neigh show`. Older setups keep working
  for IPv4, without extra logins.
- `PresentClient.ip_address` is an IPv6 address if no IPv4 one is known.
- `LanInterface` has `ipv6_addresses`; `addresses` is empty on a LAN without
  IPv4. New: `get_ipv6_neighbors()` and `parse_ip_neighbors(text, family=6)`.
- Names also come from DHCPv6 leases.

## 0.8.0 — 2026-12-30

- README: what replaces `openwrt-luci-rpc`'s `get_all_connected_devices()`,
  and what was checked on OpenWrt `main`. No library change.
- **New `call_timeout` bounds composite calls end to end.** `timeout` applies
  to each request, so `get_presence()` — a login plus a dozen requests —
  could take minutes on a slow router without any single request timing
  out. The composite calls (`get_presence()`, `check_capabilities()`,
  `arp_scan()`, `get_dnsmasq_leases()`, `list_lan_interfaces()`,
  `list_wifi_ap_interfaces()`) now raise a `UbusTimeoutError` naming the
  call once `call_timeout` seconds have passed since it started, login
  included. The default is 60 s; pass `None` to disable the deadline, for
  example for very large ARP scans. `timeout` is unchanged.

## 0.7.0 — 2026-12-23

- Redirects: only a redirect from `http://` to `https://` on the same host
  and path is followed, as uhttpd's `redirect_https` sends (on by default
  with LuCI). The client then uses HTTPS for every later request. Other
  redirects raise `UbusHttpError` naming the target, so the login is never
  re-sent to a URL that wasn't configured. A TLS error after the redirect
  says that the router redirected to HTTPS.
- A login whose ACL grants nothing (`"acls": {}`, e.g. the `hass` login left
  behind after `apk del rpcd-acl-aioubus`) no longer costs a re-login per
  call: `get_presence()` skips every call and reports each source as
  `acl_denied`. Only a login reply without `acls` leaves the decision to
  the server.
- `list_wifi_ap_interfaces()` returns the `hostapd.*` interfaces when the
  session's ACL doesn't grant `luci-rpc getWirelessDevices`, which the
  documented ACL leaves out since 0.6.1. Before, it raised
  `UbusPermissionError` and cost a re-login per call.

## 0.6.1 — 2026-12-22

- **Security, router setup:** the ACL from 0.6.0's
  [`openwrt/setup.sh`](openwrt/setup.sh) let the `hass` account run
  `/usr/bin/arp-scan` with any arguments, because rpcd checks only the path
  of an `exec` entry without arguments. `arp-scan -W <file>` writes a file
  as root, so the account could overwrite any file on the router. The ACL
  now grants only the new wrapper `/usr/libexec/aioubus-arp-scan`, which
  runs arp-scan with nothing but the arguments `arp_scan()` sends. Run the
  setup block again to update a router.
- **Security, router setup:** the ACL no longer grants `uci get wireless`
  or `luci-rpc getWirelessDevices`, which both returned the Wi-Fi keys.
  `get_presence()` finds the AP interfaces through the `hostapd.*` objects
  in ubus `list` when `getWirelessDevices` is not granted, and no longer
  counts that as a denial (which cost a re-login every 10 minutes).
- `arp_scan()`, `get_presence()` and `check_capabilities()` run the wrapper
  and fall back to `/usr/bin/arp-scan` if it is missing or not granted
  (root's LuCI ACL, routers set up with 0.6.0). The command that ran is kept
  until the next login.
- `rpcd-acl-aioubus` 0.2.0 installs the wrapper and the new ACL.

## 0.6.0 — 2026-12-22

- `PresentClient.hostname`: the DHCP lease hostname, else the host-hint
  name, from the data `get_presence()` already fetches. Without `luci-rpc`
  in the ACL, from the dnsmasq lease file or odhcpd. One call per poll now
  gives presence and names.
- Supported OpenWrt versions follow OpenWrt's new policy: the current
  stable series (25.12) and `main`. 24.10 is no longer supported; its
  captured bodies stay as parser regression tests.
- README: the non-root setup is now a copy-paste block,
  [`openwrt/setup.sh`](openwrt/setup.sh). It creates the system user
  `hass` (no shell; dropbear refuses it), an rpcd login checked against
  `/etc/shadow` (salted SHA-256 instead of the unsalted MD5 that
  `uhttpd -m` writes), installs the `aioubus` ACL and `arp-scan`, and
  reloads rpcd instead of restarting it. A login from older Home Assistant
  docs is extended and keeps its password.
- `get_presence(sources=...)`: limit a call to some of `wifi`, `arp` and
  `neighbor`; with only `wifi`, nothing LAN-side is read.
- `get_presence()` checks each call against the ACL from the login and
  skips what it does not grant, instead of paying a re-login per denied
  call (with the old Home Assistant docs ACL: 6 requests and no re-login
  per poll, down from 24 requests with 4 re-logins; measured on 25.12.7). After a skip,
  it logs in again at most every 10 minutes to pick up a changed ACL.
- New: `Presence.status` and `check_capabilities()` report, per source and
  input, why it does or does not work (`CapabilityReason`: `ok`,
  `not_applicable`, `acl_denied`, `not_installed` with the package to
  install, `missing_dependency`, `no_targets`, `error`). New exports:
  `Capabilities`, `CapabilityReason`, `PresenceInput`, `PresenceSource`,
  `SourceStatus`.
- New: `openwrt/rpcd-acl-aioubus`, an OpenWrt package with the same ACL,
  user and login, intended for the LuCI feed (it depends on
  `rpcd-mod-luci`). `openwrt/build.sh` builds and checks it in the OpenWrt
  SDK; CI runs it. `openwrt/README.md` covers setup, build and removal.
- `MIGRATION.md` now describes moving Home Assistant's integration to
  `get_presence()`: Wi-Fi first, then a `scope` option with a capability
  check, the reason codes, and repair issues.
- `aioubus.models` is a package with one module per topic. Every name is
  still importable from `aioubus.models` and `aioubus`.
- Tests: the live checks run against recordings from the QEMU lab
  (`tests/test_lab_replay.py`), so CI covers them without a router;
  `real_test/lab.sh record` renews the recordings. Fixtures re-captured
  from OpenWrt 25.12.7 over uhttpd and nginx.

## 0.5.1 — 2026-12-22

- `get_dnsmasq_leases()` without a path falls back to `/tmp/dhcp.leases`
  when the ACL denies `uci get dhcp` (status 6), instead of raising
  `UbusPermissionError`. The ACL from Home Assistant's OpenWrt (ubus)
  docs grants the lease file but not `uci dhcp`, so device names were
  missing with it. Checked against OpenWrt 25.12.7 in the QEMU lab.

## 0.5.0 — 2026-12-20

- `get_presence()`: wired and Wi-Fi clients the router sees during this
  call. A client is present if it is authorized on a local AP interface
  (`iwinfo assoclist`, `hostapd get_clients` as fallback), replied to this
  call's ARP scan, or is `REACHABLE` in the kernel's neighbour table.
  Nothing is kept between calls. Returns `Presence` with `clients`
  (`PresentClient`), `wifi_available` and `arp_scan_available`; missing
  optional sources do not raise.
- New wrappers: `get_iwinfo_assoclist()` (`WifiStation`),
  `list_wifi_ap_interfaces()`, `file_exec()` (`ExecResult`),
  `get_ipv4_neighbors()` (`Neighbor`), `arp_scan()` and
  `list_lan_interfaces()` (`LanInterface`).
- New exception `UbusArpScanUnavailableError` (a `UbusNotFoundError`) when
  `/usr/bin/arp-scan` is not installed.
- `parse_host_hints`, `parse_dhcp_leases`, `parse_odhcpd_leases`,
  `parse_iwinfo_assoclist`, `parse_ip_neighbors` and `parse_arp_scan` are
  exported from the package root.
- README: root's default ACL on OpenWrt 25.12 (it cannot call
  `hostapd get_clients` or read the dnsmasq lease file), and the minimal ACL
  now grants `iwinfo assoclist`, `file exec` for `arp-scan` and
  `ip -4 neigh show`, and `uci` read for `firewall`.

## 0.4.0 — 2026-10-08

- Package metadata only: the author email was removed. No code changes.

## 0.3.0 — 2026-10-08

- First PyPI release under `GPL-3.0-or-later`. Same code as 0.2.0, with the
  version string fixed so the release workflow accepts the tag.

## 0.2.0 — 2026-10-08 (not published to PyPI)

- Relicensed from Apache-2.0 to `GPL-3.0-or-later` and added the `LICENSE`
  file. No code changes.
- The `v0.2.0` tag and GitHub release exist, but the tag still carried
  `__version__ = "0.1.0"`, so the release workflow's tag check failed and
  nothing was uploaded. Use 0.3.0 instead.

## 0.1.0 — 2026-10-08

Published under Apache-2.0; later releases are `GPL-3.0-or-later`.

First release.

- Async `UbusClient` for the ubus HTTP/JSON-RPC endpoint (uhttpd and
  nginx), over HTTP or HTTPS, with an injectable `aiohttp.ClientSession`.
- Automatic login, local expiry tracking, and a single re-login and retry
  when the server rejects the session.
- Typed wrappers: `luci-rpc` (`getHostHints`, `getDHCPLeases`,
  `getWirelessDevices`, `getNetworkDevices`, `getBoardJSON`), `system board`,
  `hostapd.* get_clients`, `uci get`, `file read`, odhcpd `ipv4leases`,
  dnsmasq lease-file parsing, object listing, and a generic `call()`.
- Exception hierarchy rooted at `UbusError`.
- `uci_get_section()` and `uci_get_option()` raise `UbusNotFoundError` for a
  missing section or option, which rpcd reports as status 0 without a payload.
- `hostapd.* get_clients` and `getWirelessDevices` verified against captured
  traffic from virtual radios in the QEMU test lab (`real_test/`).

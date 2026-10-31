# Changelog

This project follows [Semantic Versioning](https://semver.org/).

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

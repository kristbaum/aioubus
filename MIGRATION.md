# Moving Home Assistant's `ubus` integration to `get_presence()`

Home Assistant's OpenWrt (ubus) integration uses aioubus since
[home-assistant/core#199226](https://github.com/home-assistant/core/pull/199226)
(aioubus 0.5.0). Its coordinator lists the hostapd objects, asks each for
its clients, keeps the authorized ones, and reads names from the dnsmasq or
odhcpd leases chosen by the `dhcp_software` option. This document describes
how to move it to `get_presence()` (aioubus ≥ 0.6.0) in two steps:

1. **Wi-Fi through `get_presence()`.** Same behaviour, less code, names
   without the `dhcp_software` option, and no re-logins with older ACLs.
2. **A `scope` option.** An entry on the main router can track every client
   on the network, including wired ones and those on bridged access points,
   with a capability check in the config flow.

Nothing in either step keeps presence state. The integration still reports
what the router sees during each poll: no `consider_home`, no grace period,
no last-seen tracking. The router does the debouncing (hostapd's
`max_inactivity`, the kernel's neighbour table); see the README, *Presence
and grace periods*.

## What `get_presence()` returns

```python
from aioubus import PresenceSource

presence = await client.get_presence(sources={PresenceSource.WIFI})
presence.clients  # dict[str, PresentClient], keyed by lowercase MAC
presence.status  # Capabilities: why each source did or didn't contribute
```

`PresentClient` has `mac`, `ip_address`, `sources` (a subset of `wifi`,
`arp`, `neighbor`), `interface` and `hostname`. The hostname comes from the
DHCP lease, else from the router's host hints (static leases, `/etc/hosts`,
reverse DNS). Without `luci-rpc` in the ACL it comes from the dnsmasq lease
file, else from odhcpd.

`sources` limits the work: with only `wifi`, no LAN devices, neighbour
table or ARP scan are read.

Errors: `get_presence()` raises `UbusAuthenticationError` and
`UbusConnectionError`. Everything else (a missing package, a denied call, a
malformed answer) shows up in `presence.status` instead of an exception.
Calls the account's ACL does not grant are skipped, not sent, so an account
set up with the ACL from the old Home Assistant docs costs no re-logins.

## Step 1: Wi-Fi through `get_presence()`

### Coordinator

```python
# before: list hostapd objects, ask each, merge authorized stations,
# then read leases for names depending on CONF_DHCP_SOFTWARE.

# after
from aioubus import (
    CapabilityReason,
    PresenceSource,
    UbusAuthenticationError,
    UbusError,
)


class UbusDataUpdateCoordinator(DataUpdateCoordinator[dict[str, str | None]]):
    async def _async_update_data(self) -> dict[str, str | None]:
        try:
            presence = await self.client.get_presence(sources={PresenceSource.WIFI})
        except UbusAuthenticationError as err:
            raise ConfigEntryAuthFailed from err  # once the reauth flow exists
        except UbusError as err:
            raise UpdateFailed(f"Error querying ubus at {self.host}: {err}") from err
        wifi = presence.status.sources[PresenceSource.WIFI]
        if wifi.reason is CapabilityReason.NOT_APPLICABLE:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="no_access_point")
        return {mac: client.hostname for mac, client in presence.clients.items()}
```

- Until the integration has `async_step_reauth`, keep raising
  `UpdateFailed` for `UbusAuthenticationError`: Home Assistant starts a
  reauth flow on `ConfigEntryAuthFailed`, and the flow fails without that
  step.
- `_hostapd`, `_mac2name`, `_unnamed`, `_last_lease_read` and the lease
  helpers go away. Keep the device-registry rule that an empty name doesn't
  overwrite a known name (#190037): `hostname` is `None` when the router
  knows no name.
- Roaming between bands is already covered: a station counts if it is
  authorized on any AP interface of the device.
- `wifi` other than `ok` and `not_applicable` (`acl_denied`,
  `not_installed`, `error`) still returns the clients that could be read,
  which is none. Log it at debug level; step 2 turns it into a repair issue.

### Remove the `dhcp_software` option

Names no longer depend on it.

- Set `MINOR_VERSION = 2` and drop the key in `async_migrate_entry`:

  ```python
  async def async_migrate_entry(hass: HomeAssistant, entry: UbusConfigEntry) -> bool:
      if entry.version == 1 and entry.minor_version < 2:
          data = {k: v for k, v in entry.data.items() if k != CONF_DHCP_SOFTWARE}
          hass.config_entries.async_update_entry(entry, data=data, minor_version=2)
      return True
  ```

- Remove it from the config flow schema, `strings.json` and the selector.
- The YAML import schema keeps accepting the key and ignores it, until
  YAML import is removed.

Existing entries behave as before, old ACLs included, so no repair issue is
needed for this step.

## Step 2: the `scope` option

| `scope` | Polls | For |
|---|---|---|
| `wifi` | `get_presence(sources={WIFI})` | each OpenWrt access point tracking its own Wi-Fi clients (the behaviour before this step) |
| `lan` | `get_presence()` (all sources) | the main router: every client on its LAN, whichever access point it is on |

- Migration: existing entries get `scope: wifi` (`MINOR_VERSION = 3`), so
  nothing changes for them.
- New entries: the config flow logs in, calls `check_capabilities()` and
  suggests `lan` when `arp` is usable, or when the device has no radio.
- The coordinator passes the scope's sources to `get_presence()` and
  returns `presence.clients` as in step 1.

### Config flow

```python
from aioubus import CapabilityReason, PresenceSource, UbusAuthenticationError, UbusError

try:
    caps = await client.check_capabilities()
except UbusAuthenticationError:
    errors["base"] = "invalid_auth"
except UbusError:
    errors["base"] = "cannot_connect"
else:
    needed = PresenceSource.ARP if scope == "lan" else PresenceSource.WIFI
    status = caps.sources[needed]
    if not status.usable:
        errors["base"] = f"{needed}_{status.reason}"  # e.g. "arp_not_installed"
```

`check_capabilities()` logs in again, so it sees the router's current ACL,
runs `arp-scan --version` instead of a scan, and uses `list` to tell a
missing package (`not_installed`, with `status.package`) from a missing ACL
entry (`acl_denied`).

When `scope` is `lan` and the device also has radios, say in the flow that
Wi-Fi clients are included; when `arp` is not usable but `wifi` is, offer
`wifi` instead.

### Reason codes

What each `CapabilityReason` means for the user. The fix is the same for
`arp` and `neighbor`.

| Reason | Meaning | What the user does |
|---|---|---|
| `ok` | Works | — |
| `not_applicable` | Nothing to read: `wifi` on a device without an enabled AP | Use `scope: lan`, or add the entry on the access point |
| `acl_denied` | The account's ACL lacks a call | Paste the setup block from the README again (or install `rpcd-acl-aioubus`); it extends the existing `hass` login |
| `not_installed` | A package is missing; `status.package` names it (`arp-scan`, `rpcd-mod-luci`, `rpcd-mod-iwinfo`, `rpcd-mod-file`) | `apk add <package>`. A plain sysupgrade drops packages, so this can appear after a firmware upgrade |
| `missing_dependency` | The source works, but an input it needs doesn't; `status.missing` lists the inputs | Usually `network_devices`: install `rpcd-mod-luci` |
| `no_targets` | `arp` works, but there was no address to scan | Nothing; it counts as usable |
| `error` | The router answered with an error or a malformed payload | Check the router's logs; report it if it persists |

### Repair issue

When `presence.status` reports a source of the entry's scope as
`acl_denied` or `not_installed`, create a repair issue that links to the
docs and names the package; delete it as soon as a poll reports the source
usable again. Examples: an entry with `scope: lan` and an old ACL, or
`arp-scan` gone after a plain sysupgrade. Users fix it on the router, so the
issue is not fixable in the UI.

## One entity per client across entries

With several entries (one per access point, or a `lan` entry and `wifi`
entries), a client must not end up with one entity per entry, and roaming
must not leave a stale `not_home` behind (#190563). The rule: a client is
connected if any loaded entry of the integration has its MAC in its current
coordinator data. This combines what the entries see right now; it keeps no
history and needs no timers. The entity's unique ID stays the MAC, so entity
IDs don't change.

## Router setup

Both are described in [`openwrt/README.md`](openwrt/README.md):

- the copy-paste block (`openwrt/setup.sh`, quoted in the README): installs
  `rpcd-mod-file`, `rpcd-mod-iwinfo`, `rpcd-mod-luci`, `uhttpd-mod-ubus` and
  `arp-scan`, creates the `hass` user and login, installs the `aioubus` ACL
  group, and extends a login made with the old Home Assistant docs;
- the `rpcd-acl-aioubus` package, which does the same.

An account from the old docs keeps working in step 1 (Wi-Fi through
hostapd, names from the lease file). `scope: lan` needs the new ACL.

The previous version of this document, which mapped `openwrt-ubus-rpc`
calls to aioubus, is in the git history.

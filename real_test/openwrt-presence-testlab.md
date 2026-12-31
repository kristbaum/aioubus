# OpenWrt test lab (QEMU)

A throwaway OpenWrt 25.12 VM on your machine, with fake LAN and Wi-Fi
clients, for testing aioubus against a real rpcd/uhttpd, and later a Home
Assistant ubus integration. `lab.sh` drives the VM. `fakedevs.sh` creates the
fake devices. `lab.env` holds the settings both scripts use.

## Quick start

Requirements: Linux with KVM, `qemu-system-x86_64`, `busybox` (its `udhcpc`
gives the LAN fakes DHCP leases), `uv`, and sudo. `curl`, `sfdisk` and
`debugfs` are used too. They come with every Debian/Ubuntu install
(util-linux and e2fsprogs are priority "required").

```bash
sudo apt install --no-install-recommends qemu-system-x86   # Debian/Ubuntu
command -v busybox || sudo apt install busybox-static      # usually already there

./real_test/lab.sh up      # first run downloads, boots, installs Wi-Fi packages, reboots
./real_test/lab.sh test    # fake devices up, then tests/test_live.py over HTTP and HTTPS
./real_test/lab.sh record  # same over HTTP, recorded for tests/test_lab_replay.py
./real_test/lab.sh package # all live tests with rpcd-acl-aioubus instead of the setup block
./real_test/lab.sh upgrade # sysupgrade with the package and with the setup block (own VMs, no sudo)
./real_test/lab.sh stop    # or: reset (fresh disk next time), destroy (remove everything)
```

Run it as your normal user. It calls `sudo` only to create the bridge and tap
and to run `fakedevs.sh`. QEMU runs unprivileged. Every command can be re-run
safely: `up` skips the steps that are already done, so after `stop`, running
`up` again just boots the VM.

| | |
|---|---|
| ubus endpoint | `http://192.168.77.1/ubus`, `https://192.168.77.1/ubus` (self-signed) |
| LuCI | <http://192.168.77.1/> |
| root | `root` / `testlab-root` |
| restricted user | `hass` / `testlab-hass`, created by `openwrt/setup.sh` (the README's setup block, ACL group `aioubus`) |
| legacy user | `olddocs` / `testlab-olddocs`, with the ACL from Home Assistant's docs before aioubus 0.6 (group `hass`: `hostapd.*`, `uci get`, the dnsmasq lease file) |
| Wi-Fi AP | SSID `testnet`, PSK `testtest`, 2.4 GHz channel 1, on `radio0` |
| ssh | `./real_test/lab.sh ssh` (key in `real_test/.lab/id_ed25519`) |

The lab uses `192.168.77.0/24`, not OpenWrt's default `192.168.1.0/24`, so
it cannot collide with a real router. To use another subnet, set `LAB_NET`
(for example `LAB_NET=10.99.0 ./real_test/lab.sh up`) **before the first
`up`**, or run `reset` afterwards: the router's IP is written into the disk
at creation. All other settings are in [lab.env](lab.env).

## What `lab.sh test` checks

It brings every fake device up, waits until the Wi-Fi fakes have associated,
and runs `pytest -m live tests/test_live.py` twice, over `http` and over
`https`. After each run it repeats the `stock` scenarios with root as on a
router nobody has set up for aioubus: the lab's ACL groups, the wrapper and
`arp-scan` are renamed on the router for that time. Then it runs the `noluci`
scenarios with `rpcd-mod-luci`'s module moved away, which is what
`rpcd-acl-aioubus` finds on a router without LuCI. It passes these variables:

| Variable | Value in the lab |
|---|---|
| `AIOUBUS_LIVE_URL` | `http://192.168.77.1/ubus`, then `https://...` |
| `AIOUBUS_LIVE_PASSWORD` | root password |
| `AIOUBUS_LIVE_ACL_USER` / `_PASSWORD` | restricted `hass` account |
| `AIOUBUS_LIVE_LEGACY_USER` / `_PASSWORD` | `olddocs` account with the old HA docs ACL |
| `AIOUBUS_LIVE_NO_LUCI_USER` / `_PASSWORD` | the `hass` account again, only in the `noluci` run, which leaves out the other accounts |
| `AIOUBUS_LIVE_EXPECT_LAN` | `mac=name,...` of the LAN DHCP fakes that are up (`mac=` for one that sends no hostname) |
| `AIOUBUS_LIVE_EXPECT_FIXED` | `mac=name,...` of the LAN fixed-IP fakes that are up (`mac=` for one with no name on the router) |
| `AIOUBUS_LIVE_EXPECT_WIFI` | `mac=name,...` of the Wi-Fi fakes that are up |
| `AIOUBUS_LIVE_EXPECT_IPV6` | `mac=mode,...` of the LAN fakes with IPv6 that are up: `ll`, `slaac`, `temp`, `dhcp-noname` or `dhcp:<name>`. Those in neither `LAN` nor `FIXED` are IPv6 only |
| `AIOUBUS_LIVE_EXPECT_ARP_SCAN` | `1`: `arp-scan` is installed (not in the `stock` run) |
| `AIOUBUS_LIVE_STOCK_PASSWORD`, `AIOUBUS_LIVE_STOCK_ROOT` | root password and `1`, only in the `stock` run, which leaves out the other accounts |

The checks are the scenarios in `tests/lab_scenarios.py`, one list per
account. Together they cover:

- login, every typed wrapper, `list`, and session expiry followed by re-login
- the restricted ACL: allowed calls work, `file.read /etc/shadow` and
  `luci.setLocaltime` raise `UbusPermissionError`, and `get_presence()`
  finds every fake without a single re-login
- root on a stock router (`luci_parity`): `neighbor` reports the `REACHABLE`
  entries of the IPv4 neighbour table, which is what Home Assistant's `luci`
  integration shows, and `arp` is `not_installed`
- the `hass` account without `rpcd-mod-luci` (`wifi_without_luci`): only Wi-Fi
  clients, with names from the lease file, and statuses that name the package
- the old HA docs ACL: names from the dnsmasq lease file although
  `uci get dhcp` is denied, and Wi-Fi presence through the hostapd fallback
- LAN DHCP fakes appear in `getHostHints` with an IPv4 address and their
  DHCP hostname, and in the dnsmasq lease file read through `file.read`. A
  fake that sends no hostname has a lease and an address, but no name.
- LAN fixed-IP fakes appear in `getHostHints` with an IPv4 address and are
  absent from the leases. They have a name only when the router has a
  *Hostnames* entry for them.
- `get_presence()` and `arp_scan` report every LAN fake that is up, DHCP
  and fixed-IP alike, through `arp-scan` or the neighbour table.
- Wi-Fi fakes appear in `hostapd.* get_clients` as authorized and associated
  on 2412 MHz, and `getWirelessDevices` returns radios.
- IPv6: fakes with a SLAAC, privacy or DHCPv6 address appear in
  `getHostHints` with a non-link-local IPv6 address; IPv6-only fakes there
  have no IPv4 address. DHCPv6 fakes have an odhcpd lease with their MAC and
  the name they sent; SLAAC fakes have none. `get_presence()` reports
  dual-stack fakes through ARP or the neighbour table, and IPv6-only fakes
  through the IPv6 neighbour table while they are active.

Arguments after `test` are passed on to pytest: `./real_test/lab.sh test -k wifi -x`.

To run pytest yourself, for example from an IDE, load the variables first:

```bash
eval "$(./real_test/lab.sh env)"          # or: lab.sh env https
uv run pytest -m live tests/test_live.py
```

The `EXPECT` values describe the fakes that are up when `env` runs. If none
are up, the presence tests are skipped.

## Topology

```
                            host (Linux)
 ┌──────────────────────────────────────────────────────────────────┐
 │ br-owrt 192.168.77.2/24                                          │
 │  ├── tap-owrt ──────────── eth0 = LAN  br-lan 192.168.77.1       │
 │  ├── fdv0 ── netns fd-nas          ┐                             │
 │  ├── fdv1 ── netns fd-hue-bridge   ├─ LAN fakes   (DHCP clients) │
 │  └── ...                           ┘                             │
 │                                                                  │
 │ QEMU user-net ──────────── eth1 = WAN  (internet, for apk)       │
 └──────────────────────────────────────────────────────────────────┘
   inside the VM (mac80211_hwsim, radios=8):
     radio0      = AP "testnet", bridged into br-lan → hostapd.phy0-ap0 (typically)
     radio1..5   = Wi-Fi fakes as stations (radio6, radio7 spare)
```

LAN fakes are network namespaces on the host bridge. Depending on their
profile they speak IPv4, IPv6 or both, take real leases from dnsmasq
(DHCP) and odhcpd (DHCPv6) or use fixed and SLAAC addresses, and they ping
the router every 5 s (quiet ones every 10 min) over each family they have,
so the router's neighbour tables see them. Wi-Fi fakes are station interfaces
on virtual radios inside the VM. `mac80211_hwsim` must run in the guest
kernel, which is why this is a VM and not a container. The stations really
associate with hostapd, so `get_clients` returns real data.

## Fake devices

```bash
./real_test/lab.sh fakes list              # the fleet (no root needed)
./real_test/lab.sh fakes up all            # or: lan | wifi | <name>
./real_test/lab.sh fakes down iphone --hard
./real_test/lab.sh fakes sleep desktop     # LAN fakes only; `fakes up desktop` wakes it
./real_test/lab.sh fakes wait 60           # until all Wi-Fi fakes that are up have associated
./real_test/lab.sh fakes status            # host view, hostapd associations, leases, neighbours
./real_test/lab.sh fakes churn 20 30       # every 20 s toggle a random "mobile" device, 30 rounds
```

`lab.sh fakes ...` runs `sudo real_test/fakedevs.sh ...`. The default fleet:

The LAN fakes cover every combination of IPv4 and IPv6 profile once, and
`quiet` once per family (`fakes list` shows each fake's profile):

| IPv4 / IPv6 | off | `v6-ll` | `v6-slaac` | `v6-temp` | `v6-dhcp` | `v6-dhcp-noname` |
|---|---|---|---|---|---|---|
| `dhcp` | sonos-wired, tv (quiet) | hue-bridge | raspberrypi | desktop (mobile) | nas | game-console (quiet) |
| `dhcp-noname` | smart-plug | sat-receiver | media-player | tablet-dock | voip-phone | ipcam |
| `fixed-ip` | ups | plc | printer | workstation | nvr | kvm-switch |
| `fixed-ip-named` | switch | pihole | hypervisor | dev-box | homeserver | backup-nas |
| `none` | – | matter-plug (quiet) | thread-br | v6-laptop (mobile) | v6-server | v6-camera |

The Wi-Fi fakes are iphone, android and laptop (mobile), and esp32-sensor
and nest-thermostat (static).

A LAN fake's profile is `<ipv4>[,<ipv6>][,quiet]`:

| Profile | Device does | Router sees |
|---|---|---|
| `dhcp` | takes a lease and sends its hostname | lease, address, name |
| `dhcp-noname` | takes a lease without a hostname, like many IoT devices | lease and address, no name |
| `fixed-ip` | uses an address set on the device, below the DHCP pool (`.50+`) | address from the neighbour table only |
| `fixed-ip-named` | same, and `up` adds an entry under *DHCP and DNS > Hostnames* (`config domain`) | address, and a name from that entry |
| `none` | no IPv4 (IPv6-only device) | only what IPv6 shows |
| no IPv6 profile | IPv6 disabled on the device | nothing over IPv6 |
| `v6-ll` | link-local address only, ignores router advertisements | a link-local neighbour entry |
| `v6-slaac` | SLAAC address from the router's ULA prefix (EUI-64) | that address in the IPv6 neighbour table |
| `v6-temp` | SLAAC plus privacy addresses, rotated every few minutes in the lab | changing addresses for the same MAC |
| `v6-dhcp` | DHCPv6 address, sends its hostname as Client FQDN; no SLAAC | an odhcpd lease with the name |
| `v6-dhcp-noname` | DHCPv6 address without a hostname; no SLAAC | an odhcpd lease without a name |
| `…,quiet` | pings the router every 10 min instead of every 5 s | neighbour entries `STALE` most of the time, while the device is there |

The router side needs nothing extra: OpenWrt's defaults already announce a
ULA prefix with SLAAC and run odhcpd as DHCPv6 server on the LAN. busybox's
`udhcpc6` is the DHCPv6 client; its `fqdn:` option omits the RFC 4704 flags
byte, so `fakedevs.sh` sends the option as raw bytes.

`sleep` takes a LAN fake's link down without removing it: it keeps its
address and lease, stops answering, and the router's neighbour entry goes
`STALE`, then `FAILED` once the router probes it. That is a PC that went to
sleep, as opposed to `down`, which unplugs it. `churn` puts LAN devices to
sleep in a third of their departures.

To change the fleet, edit the `DEVICES` table at the top of `fakedevs.sh`.
The script supports up to 7 Wi-Fi fakes, one per spare radio. After changing
Wi-Fi entries, run `./real_test/lab.sh fakes setup` again.

What the router remembers after a device leaves, so a test does not expect
it to disappear:

- `down` stops the device. Its DHCP lease stays in `/tmp/dhcp.leases` until
  it expires (12 h), and `getHostHints` keeps the host as long as the lease
  or a neighbour entry exists. This is the behaviour of a real router.
- `down --hard` also deletes the device's neighbour entry, so ARP-based
  presence drops at once instead of after ARP expiry.
- `sleep` changes nothing on the router at first: lease, hint and neighbour
  entry stay, and only the neighbour state shows that the device is gone.
- A *Hostnames* entry stays after its device leaves, like any router config.
  `cleanup` removes it.
- Wi-Fi fakes have no IP address, because the station interfaces are not
  attached to a network. They show up in `hostapd.* get_clients`. They are
  missing from the leases. They do appear in `getHostHints`, but with no name
  and no address: the stations are interfaces on the router itself, and host
  hints include the router's own interfaces. A Wi-Fi fake that leaves
  disappears from `get_clients` at once.

## Workflows

**After changing the library:** the unit tests (`uv run pytest`) are the main
suite, and they include the replayed lab recordings
(`tests/test_lab_replay.py`). Use the lab when a change affects what goes over
the wire: run `lab.sh up` once (or after a reboot of the host), then
`lab.sh test`.

**Turn a live check into a CI test:** add it to `tests/lab_scenarios.py`,
then run `./real_test/lab.sh record`. It runs the live suite over HTTP and
writes each scenario's requests and the router's answers to
`tests/fixtures/openwrt-<version>-lab/<account>.json` (session tokens
replaced, passwords redacted). `tests/test_lab_replay.py` then runs the same
scenario against the recording. Review the diff before committing: the
recordings contain the fakes' MACs and names and the lab router's own
addresses, nothing else. `test_live_session_expiry_relogin` waits for the
router to expire a session and stays live-only.

**Test the OpenWrt package:** `./real_test/lab.sh package` builds
`rpcd-acl-aioubus` with `openwrt/build.sh` (Docker, OpenWrt SDK) and installs
it over the setup block. It then removes the package and everything the block
created, installs the package again, checks the `hass` user, the login, the
ACL and the wrapper, and runs the same live tests as `lab.sh test`. The
package stays installed until `lab.sh accounts` or `lab.sh up` brings the
setup block back.

**Test a firmware upgrade:** `./real_test/lab.sh upgrade [from]` boots two
throwaway VMs with an older release (`UPGRADE_FROM`, 25.12.6 by default), sets
one up with the package and one with the setup block, and runs `sysupgrade` to
`OPENWRT_VERSION` with settings kept. It checks that the `hass` login, user and
password survive, what `get_presence()` reports afterwards (`acl_denied`
without the package, `arp` `not_installed` with the block), that no poll logs in
again, and that repeating the setup makes everything work. It takes about two
minutes, needs no sudo and doesn't touch the lab router or the fakes. The same
upgrade on a real router (ath79, 2026-12-31) gave the same result.
`PACKAGE_APK=<file>` skips the package build, as for `lab.sh package`.

**Capture fixtures:** `./real_test/lab.sh capture` brings the fakes up and
runs `scripts/capture_fixtures.py` against the lab, over uhttpd and then
over nginx (`nginx-ssl` and `nginx-mod-ubus` on port 8080, installed for the
capture and removed afterwards). The output goes to
`real_test/.lab/captures/openwrt-<version>/` and `…-nginx/`, including
`hostapd_get_clients_phy0-ap0.json`. During the capture, `capture` installs a
temporary ACL group. Without it, root gets `-32002` for some of the error
scenarios, because root's login grants every ACL group, not every procedure.
The group is removed afterwards, so `test` always runs against the stock ACLs.
Review the files, then copy the useful ones into `tests/fixtures/`.

**Home Assistant (ubus integration):** HA must reach `192.168.77.1`, which
exists only on this host. Run HA Core or the HA container on the same host;
with Docker, use `--network host`. Configure the integration with host `192.168.77.1`
and the `hass` / `testlab-hass` account, created exactly as the README
tells users to (`openwrt/setup.sh`). To check an upgrade from the old HA
docs, use `olddocs` / `testlab-olddocs`. For the legacy YAML tracker:

```yaml
device_tracker:
  - platform: ubus
    host: 192.168.77.1
    username: hass
    password: testlab-hass
```

Then run `./real_test/lab.sh fakes churn 20` and watch the `device_tracker`
entities change state. LAN departures with `--hard` and Wi-Fi departures
should show up within one scan interval. LAN departures without `--hard`
show up only after the neighbour entry expires, and lease-based sources
never notice them.

## How it works

`lab.sh up` runs these steps, each skipped if already done:

1. **image:** downloads `openwrt-$OPENWRT_VERSION-x86-64-generic-ext4-combined.img.gz`,
   checks its sha256, and copies it to `.lab/disk.img`. It then writes
   `/etc/uci-defaults/99-testlab` into the rootfs partition with `debugfs`
   (no root and no loop mount needed). On first boot that script sets the
   root password, installs the lab ssh key, and sets the LAN IP. A fresh
   ssh key is created in `.lab/`.
2. **net:** creates `br-owrt` with the host on `.2`, and `tap-owrt` owned by
   your user. If `br_netfilter` is active, which Docker enables, it also adds
   an iptables `FORWARD` accept rule for the bridge. Without it, Docker's
   DROP policy discards the bridged DHCP traffic.
3. **start:** boots QEMU in the background (`.lab/qemu.pid`) with the serial
   console logged to `.lab/serial.log`, and waits for ssh.
4. **provision:** runs `apk add kmod-mac80211-hwsim wpad-mbedtls iw arp-scan`,
   sets `mac80211_hwsim radios=8`, reboots, generates
   `/etc/config/wireless`, brings up the AP on `radio0`, and writes the
   disabled station configs for the Wi-Fi fakes (`fakedevs.sh setup`).
   The stock image already includes `luci-ssl`, `rpcd-mod-luci`,
   `rpcd-mod-file` and `uhttpd-mod-ubus`.
5. **accounts:** pipes `openwrt/setup.sh` into a shell on the router and
   sets the `hass` password with `passwd`, exactly as the README tells users
   to. A unit test keeps the README's copy of the block identical to the
   file, so the lab tests what the README documents. It also creates the
   `olddocs` login with the old HA docs ACL. The step stores the hash of
   `setup.sh` on the router and runs again on the next `up` (or
   `lab.sh accounts`) whenever the file changes.

Provisioning needs internet in the VM. That goes through the WAN port and
QEMU's NAT. Afterwards the lab works offline.

The lab targets the supported OpenWrt series (see the README, *Supported
OpenWrt versions*). For a newer release, set `OPENWRT_VERSION` before the
first `up`, or run `reset` first.

`OPENWRT_VERSION=SNAPSHOT` boots today's build of OpenWrt `main` and installs
LuCI on it (snapshot images have none). Give it its own directory, and set
both variables for every command:

```bash
export OPENWRT_VERSION=SNAPSHOT LAB_DIR=$PWD/real_test/.lab/snapshot
./real_test/lab.sh up && ./real_test/lab.sh test
```

Both labs use the same bridge, so stop one before you start the other. A
snapshot disk ages: after a few days `apk add` finds no kernel modules for it,
and `reset` followed by `up` fetches the current build.

## Manual checks

The curl examples use `jq` to pull out the session token.

```bash
./real_test/lab.sh ssh "ubus list 'hostapd.*'; ubus call luci-rpc getHostHints"

SID=$(curl -s http://192.168.77.1/ubus -d '{"jsonrpc":"2.0","id":1,"method":"call",
  "params":["00000000000000000000000000000000","session","login",
  {"username":"root","password":"testlab-root"}]}' | jq -r '.result[1].ubus_rpc_session')
curl -s http://192.168.77.1/ubus -d "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"call\",
  \"params\":[\"$SID\",\"hostapd.phy0-ap0\",\"get_clients\",{}]}" | jq
```

## Troubleshooting

- **`up` hangs waiting for ssh:** look at `./real_test/lab.sh console`. If
  the VM booted but is unreachable, check `ip -br addr show br-owrt` and
  that `tap-owrt` is a port of the bridge (`bridge link`). A disk created
  with a different `LAB_NET` keeps its old router IP: run `reset`.
  When IPv4 is broken, the router is usually still reachable over IPv6
  link-local, because its MAC address is fixed:
  `ssh -i real_test/.lab/id_ed25519 root@fe80::5054:ff:fe77:1%br-owrt`.
- **`/dev/kvm not writable`:** add yourself to the `kvm` group (log out and
  back in). Without KVM the lab still works, but much slower.
- **LAN fake gets no lease:** check for `busybox` on the host. Check the
  iptables rule from step 2 (`sudo iptables -S FORWARD | grep br-owrt`), and
  check whether a host firewall (ufw, firewalld) filters bridged traffic.
  Without a DHCP client, the script falls back to a static `.200+` address.
  That address shows up in ARP, but not in the lease file, and the LAN
  presence test fails.
- **`fakes wait` times out:** run `./real_test/lab.sh ssh "logread | grep -E 'hostapd|wpa_supplicant'"`.
  All radios must share band and channel, and `setup` forces `2g`/`1`.
- **ubus `-32002` / status 6 for `hass`:** check the ACL JSON on the router
  (`/usr/share/rpcd/acl.d/aioubus.json`), then run `service rpcd reload`
  (a reload keeps sessions; a restart logs everyone out).
- **Start over:** run `./real_test/lab.sh reset && ./real_test/lab.sh up`.
  The download is kept. `destroy` also removes the bridge, the fakes and
  the cached image.

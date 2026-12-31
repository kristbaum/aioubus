# OpenWrt router setup for aioubus

Two ways to give Home Assistant, or any other aioubus client, a read-only
login on an OpenWrt 25.12 router:

| | `setup.sh` (copy-paste block) | `rpcd-acl-aioubus` (apk package) |
|---|---|---|
| How to install | paste the block into an SSH session, then `passwd hass` | `apk add rpcd-acl-aioubus`, then `passwd hass`; without LuCI also `apk add rpcd-mod-luci uhttpd-mod-ubus` |
| Available | now | built from this folder; [submitted](https://github.com/openwrt/packages/pull/32083) to the OpenWrt packages feed |
| ACL kept across a plain sysupgrade | yes (listed in `/etc/sysupgrade.conf`) | no, like every package; the login and user are kept |
| ACL kept across an attended sysupgrade | yes | yes, once the package is in a feed |

Both create the same three things:

- the rpcd ACL group `aioubus` in `/usr/share/rpcd/acl.d/aioubus.json`
  (read-only access to what aioubus uses for presence detection; see the
  main README, *Minimal ACL for a non-root account*);
- the wrapper `/usr/libexec/aioubus-arp-scan`, the only way the group can
  run arp-scan. It accepts only the arguments aioubus sends; an ACL entry
  for arp-scan itself would allow any, `-W <file>` included, which writes
  files as root;
- a system user `hass` without a shell or password, so it can't log in over
  SSH;
- an rpcd login `hass` whose password is checked against `/etc/shadow`
  (`$p$hass`).

`passwd hass` sets the password, stored as a salted SHA-256 hash. Until then
the login accepts no password.

## Setup block

[`setup.sh`](setup.sh) is the block the main README quotes. Paste it into an
SSH session as root, then run `passwd hass` on its own line. It:

- installs `rpcd-mod-file`, `rpcd-mod-iwinfo`, `rpcd-mod-luci`,
  `uhttpd-mod-ubus` and `arp-scan`;
- creates the user `hass` (uid 10001) if it doesn't exist;
- writes the ACL and the arp-scan wrapper and adds both to
  `/etc/sysupgrade.conf`;
- gives an existing `hass` login the `aioubus` group, keeping its password,
  or creates the login;
- reloads rpcd. Existing sessions, LuCI logins included, stay valid.

Running it again changes nothing. It never touches root.

## Package

`rpcd-acl-aioubus` installs the same ACL and wrapper, the user `hass` and the login. It
depends on `rpcd`, `rpcd-mod-file`, `rpcd-mod-iwinfo` and `arp-scan`.

It does **not** install `rpcd-mod-luci`: the package is meant for the OpenWrt
packages feed, which allows no dependencies on other feeds, and
`rpcd-mod-luci` is in the LuCI feed. Routers with LuCI already have it. On a
router without LuCI, install it yourself, together with the HTTP endpoint:

```bash
apk add rpcd-mod-luci uhttpd-mod-ubus
```

Without `rpcd-mod-luci`, aioubus falls back to the router's own Wi-Fi
clients, named from the DHCP lease file. Clients on the LAN or on other
access points are not detected, and the status of the missing data is
`not_installed` with the package `rpcd-mod-luci`. The package prints a hint
when you install it on such a router.

On installation it gives an existing `hass` login the `aioubus` group, or
creates the login `rpcd.aioubus`, and reloads rpcd. `apk del` removes the
ACL and the wrapper; the user, the login and the password stay, as with other OpenWrt
packages that create users.

### Build

With Docker, from the repository root:

```bash
openwrt/build.sh            # writes openwrt/dist/rpcd-acl-aioubus-<version>.apk
```

The script builds in the OpenWrt SDK image (`SDK_IMAGE`, default
`openwrt/sdk:x86-64-25.12.7`), runs the Makefile check, and verifies the
package's dependencies and files against the sources. It then installs the
package in an OpenWrt rootfs container (`ROOTFS_IMAGE`) without LuCI and
without the LuCI feed. The package contains only data files, so the result
installs on every target.

The feed doesn't have the package yet ([openwrt/packages#32083](https://github.com/openwrt/packages/pull/32083) is
open), so `owut` and LuCI's *Attended
Sysupgrade* refuse to upgrade a router where you installed it by hand ("missing
to-version"). Run `apk del rpcd-acl-aioubus` first and install it again
afterwards; the login and its password are kept.

Install a package you built yourself with:

```bash
apk add --allow-untrusted ./rpcd-acl-aioubus-0.3.1-r1.apk
passwd hass
```

### As a feed

The SDK or a buildroot can use this repository as a feed:

```text
src-git aioubus https://github.com/kristbaum/aioubus.git
```

```bash
./scripts/feeds update aioubus
./scripts/feeds install -p aioubus rpcd-acl-aioubus
make package/rpcd-acl-aioubus/compile
```

## Removing the setup

```bash
apk del rpcd-acl-aioubus                          # package only
rm -f /usr/share/rpcd/acl.d/aioubus.json /usr/libexec/aioubus-arp-scan  # setup block only
sed -i '\|/usr/share/rpcd/acl.d/aioubus.json|d; \|/usr/libexec/aioubus-arp-scan|d' /etc/sysupgrade.conf
s="$(uci show rpcd | sed -n "s/^rpcd\.\([^.]*\)\.username='hass'$/\1/p")"
[ -n "$s" ] && uci delete "rpcd.$s" && uci commit rpcd
sed -i '/^hass:/d' /etc/passwd /etc/shadow /etc/group
/etc/init.d/rpcd reload
```

## Experimental: rpcd-mod-lanclients

[`rpcd-mod-lanclients/`](rpcd-mod-lanclients/) is an rpcd plugin that lists the
clients on the LAN with one read-only ubus call, without `arp-scan` or
`rpcd-mod-luci`. aioubus doesn't use it yet; see its README.

## Files

```text
openwrt/
├── setup.sh                           the copy-paste block
├── build.sh                           builds and checks the package (CI runs it)
└── rpcd-acl-aioubus/
    ├── Makefile                       package recipe
    ├── test-version.sh                OpenWrt CI: checks the wrapper instead of a version
    └── files/
        ├── aioubus.json               the ACL
        ├── aioubus-arp-scan           arp-scan wrapper that checks its arguments
        └── rpcd-acl-aioubus.defaults  uci-defaults: create or extend the login
```

`tests/test_openwrt_files.py` checks that the ACL is the same in
`setup.sh`, in the package and in the main README, that the wrapper is the
same in `setup.sh` and in the package, and that the main
README quotes `setup.sh` unchanged. The QEMU lab in `real_test/` creates its
restricted account with `setup.sh` (`lab.sh accounts`); `lab.sh package`
replaces that with the package and runs all live tests.

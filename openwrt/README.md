# OpenWrt side: setup block and the `rpcd-acl-aioubus` package

Two ways to give Home Assistant (or any aioubus client) a read-only login
on an OpenWrt 25.12 router:

| | `setup.sh` (copy-paste block) | `rpcd-acl-aioubus` (apk package) |
|---|---|---|
| Works on 25.12 today | yes | only installed by hand (`--allow-untrusted`) until it is in a feed |
| What the user does | paste the block over SSH, then `passwd hass` | `apk add rpcd-acl-aioubus`, then `passwd hass` |
| ACL across a plain sysupgrade | kept (the block adds it to `/etc/sysupgrade.conf`) | lost, like every package (the login and user stay) |
| ACL across attended sysupgrade (owut/ASU) | kept | kept, once the package is in the official feeds |

Both create the same things:
- the ACL group `aioubus` in `/usr/share/rpcd/acl.d/aioubus.json`;
- a system user `hass` with no shell and no password;
- an rpcd login `hass` with password `$p$hass`, meaning "check `/etc/shadow`".

`passwd hass` then stores a salted SHA-256 hash (`$5$`). That is stronger
than `uhttpd -m`, which writes MD5-crypt with an **empty salt** (`$1$$…`).

## Layout

```text
openwrt/
├── setup.sh                         copy-paste block (README and HA docs quote it)
└── rpcd-acl-aioubus/
    ├── Makefile                     OpenWrt package recipe
    └── files/
        ├── aioubus.json             the ACL (same content as README "Minimal ACL")
        └── rpcd-acl-aioubus.defaults  uci-defaults: create or extend the login
```

`setup.sh`, the README's copy of it, and `files/aioubus.json` must stay
identical: `tests/test_openwrt_files.py` checks that. The lab creates its
restricted account by running `setup.sh` (`real_test/lab.sh accounts`).

## Facts these files rely on

All checked on OpenWrt 25.12.7 in the QEMU lab (`real_test/`) on 2026-12-22:

| Fact | Consequence |
|---|---|
| dropbear rejects users whose shell is not in `/etc/shells` (only `/bin/ash`): `User 'probeuser' has invalid shell, rejected`. Port forwarding (`ssh -N -L`) is refused too | A `/bin/false` user cannot log in over SSH |
| rpcd accepts `$p$<user>` (shadow) and any crypt hash in `option password`, including `$5$` | Salted hashes work without a Unix user too, but OpenWrt has no tool to make one (`mkpasswd`/`cryptpw` absent), so use `passwd` |
| A login with `$p$hass` and shadow field `x` rejects every password (`""`, `x`, `*`, `hass`) | Installing is safe before `passwd hass` |
| `/etc/init.d/rpcd reload` (SIGHUP) loads new ACL files and keeps existing sessions | Use `reload`, never `restart`: a restart ends every session, LuCI logins included |
| New `config login` sections work without a reload | Only ACL changes need the reload |
| uhttpd needs no restart after an ACL change | — |
| rpcd uses the first login whose username and password match | Extend an existing `hass` login (old HA docs) instead of adding a second one |
| A plain sysupgrade keeps `/etc/config/rpcd`, `/etc/passwd`, `/etc/shadow` and `/etc/group`, not package files | The login and password survive; a package's ACL file and `arp-scan` do not |
| apk creates users from `USERID` (`/lib/apk/packages/<pkg>.rusers`; the generated post-install calls `add_group_and_user`) | `USERID:=hass=10001:hass=10001` works with apk |
| `rpcd-mod-luci` comes from the LuCI feed; `rpcd-mod-file` and `rpcd-mod-iwinfo` from base (`rpcd`); `arp-scan` from packages | See "Which feed" below |
| No package in `openwrt/packages`, `openwrt`, `luci`, `routing`, `telephony` or `video` uses uid 10001 or the user name `hass` (94 `USERID` lines checked; the highest uids are 44312 and 65533) | `USERID:=hass=10001:hass=10001` stays |

## Build the package

You need Docker. You don't need a toolchain: the package installs only data
files (`PKGARCH:=all`). The SDK image runs as uid 1000.

```bash
mkdir -p /tmp/sdk-out
docker run --rm \
  -v "$PWD/openwrt/rpcd-acl-aioubus:/src:ro" -v /tmp/sdk-out:/out \
  openwrt/sdk:x86-64-25.12.7 sh -c '
    cp -r /src package/rpcd-acl-aioubus
    make defconfig >/dev/null
    make package/rpcd-acl-aioubus/compile V=s
    cp bin/packages/*/base/rpcd-acl-aioubus-*.apk /out/'
```

Result: `/tmp/sdk-out/rpcd-acl-aioubus-0.1.0-r1.apk`, about 2 KB, with
`arch:noarch` and `depends: libc rpcd rpcd-mod-file rpcd-mod-iwinfo arp-scan`.
No feeds are needed to build it. Dependencies are recorded and resolved
at install time. `make package/rpcd-acl-aioubus/check V=s` (the
Makefile check from the OpenWrt wiki) passes too.

### This repository as a feed

Developing the package here, in `openwrt/`, works. The SDK finds it with
the feed pointing at this folder or at the repository root (both tried
with the 25.12.7 SDK on 2026-12-22):

```bash
echo 'src-link aioubus /path/to/aioubus' >> feeds.conf     # local checkout
echo 'src-git aioubus https://github.com/kristbaum/aioubus.git' >> feeds.conf  # published
./scripts/feeds update aioubus && ./scripts/feeds install -p aioubus rpcd-acl-aioubus
make package/rpcd-acl-aioubus/compile
```

The SDK warns "No feed for package 'rpcd-mod-file'" (and `rpcd-mod-iwinfo`,
`arp-scan`) unless the `base` and `packages` feeds are installed too. The
warning does not stop the build. For the upstream submission, copy
`rpcd-acl-aioubus/` to `utils/rpcd-acl-aioubus/` in `openwrt/packages`.
The Makefile needs no changes for that.

## Test it in the lab

```bash
./real_test/lab.sh ssh 'cat > /tmp/p.apk' < /tmp/sdk-out/rpcd-acl-aioubus-0.1.0-r1.apk
./real_test/lab.sh ssh 'apk add --allow-untrusted /tmp/p.apk && printf "pw\npw\n" | passwd hass'
```

Cases run on 2026-12-22, all passed:

1. **Existing `hass` login** (the lab's own `testlab` section with an
   `uhttpd -m` hash): left as it is, no second section. The user `hass`
   was created (uid 10001, `/bin/false`).
2. **Login from the old HA docs** (unnamed section, `$p$hass`,
   `list read 'hass'`): `aioubus` was appended to that section's `read`
   list, with no new section and the password kept. `get_presence()` then
   made 10 requests and 0 re-logins and found 5 Wi-Fi and 10 LAN clients.
3. **Fresh router**: section `rpcd.aioubus` was created. Every password was
   rejected until `passwd hass`, then login worked with group `aioubus`.
4. **`apk del`**: removes the ACL file. The user, the login and the
   password stay, like users of other OpenWrt packages.

`setup.sh` was run in states 2 and 3, twice in state 2 (idempotent), with
the same results. Its `apk add` line was run against the 25.12.7 feeds.

## Submitting upstream

Rules from `openwrt/packages` `CONTRIBUTING.md`, read 2026-12-22:

- **New packages go to `master` only.** Release branches get "security and
  bug-fixes" only: "Do NOT add new packages". So the package can ship with
  the next major release (expected around February 2027), not with 25.12.
  Until then, the copy-paste block is the setup for 25.12.
- Commits: subject `rpcd-acl-aioubus: add new package`, plus
  `Signed-off-by` with a real name and a real email address (no GitHub
  noreply address). You add the sign-off yourself.
- **LLM use must be disclosed** in the PR or the commits. Autonomous agents
  must not contribute: PRs believed to be agent-made are closed. A person
  submits this package and answers the review, not an agent.
- `PKG_MAINTAINER` is `kristbaum`. Upstream expects `Name <email>`, and the
  sign-off rules ask for a real name and email address, so fill in both
  when submitting. (They are left out here, like in this repository's
  Python package metadata.) `PKG_RELEASE` starts at 1. Use SPDX license
  identifiers.
- Integration files such as rpcd ACLs live in `files/` next to the
  Makefile (already the case).
- No dependencies outside core or the packages feed.

### Which feed

`rpcd-mod-luci` is in the **LuCI** feed. A package in `openwrt/packages`
may not depend on it, so this Makefile doesn't. Without `rpcd-mod-luci`
there are no host hints, leases or LAN devices, so no LAN-wide detection.
On images without LuCI, users install it themselves (`setup.sh` does).
Options:

1. **`openwrt/packages`**, as it is now: works without LuCI for Wi-Fi-only
   use. Document `rpcd-mod-luci` as needed for LAN-wide detection.
2. **`openwrt/luci`**, next to `rpcd-mod-luci` (under `libs/`): it can
   depend on it, but it is a non-UI package in the UI repository.

Decide before submitting.

### Decisions

- **Name `rpcd-acl-aioubus`.** The ACL describes what aioubus calls, and any
  aioubus user can use it, not only Home Assistant. Counterpoints, not
  strong enough to change it: users search for "Home Assistant", not for a
  Python library, and a reviewer may ask why a router package is named
  after a client library that doesn't run on the router. The package
  description names Home Assistant to cover the first point.
- **ACL group `aioubus`.** It could still be renamed, because no released
  Home Assistant version depends on it (the integration switches in its
  next release). It stays: package, file and group then share one name.
- **License `GPL-3.0-or-later`**, the same as this repository.
- **`arp-scan` is a dependency.** Without it only this device's own Wi-Fi
  clients are found; with it, wired clients and clients of bridged access
  points too. About 216 KiB with `libpcap1`.
- **uid 10001**: no collision (table above).

### Sources

- `openwrt/packages` `CONTRIBUTING.md` (read 2026-12-22).
- The OpenWrt wiki page
  [Creating packages](https://openwrt.org/docs/guide-developer/packages).
  It blocks automated clients (Anubis), so it was read from the Internet
  Archive's copy of 2025-10-05, last edited on the wiki 2025-03-08. Points
  used:
  - `MAINTAINER` is "required for new packages";
  - `PKGARCH:=all` for packages with only scripts or resources;
  - `USERID` creates a user and group at install time;
  - a uci-defaults script "will be executed automatically on runtime
    installations … or embedding into an image";
  - `make package/<name>/check V=s` tests the Makefile.

  The page still describes opkg. The apk-specific behaviour above (users
  from `.rusers`, the generated post-install) was read from
  `/lib/functions.sh` and the SDK build log of 25.12.7 instead.
- OpenWrt 25.12.7: `/lib/functions.sh` (`default_postinst`,
  `add_group_and_user`), `/etc/init.d/rpcd`, `sysupgrade -l`.

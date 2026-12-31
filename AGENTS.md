# AGENTS.md

aioubus is an async Python client for OpenWrt's ubus HTTP/JSON-RPC API
(`/ubus` on uhttpd or nginx). Home Assistant integrations use it as a
dependency, so it must not import Home Assistant or keep presence state.
It parses the protocol and returns typed models. The one combination it
does, `get_presence()`, applies a fixed rule to the router's observations
from that single call; nothing carries over between calls.

## Layout

- `src/aioubus/client.py`: `UbusClient` (transport, login, session renewal, typed wrappers)
- `src/aioubus/models/`: frozen dataclasses for every response, one module per topic, all re-exported by `aioubus.models`; `_parse.py` validates the payloads
- `src/aioubus/_observe.py`: one `get_presence()`/`check_capabilities()` run (which calls, ACL skipping, statuses); `_acl.py` matches the session ACL
- `src/aioubus/_presence.py`: pure helpers behind `get_presence()` (LAN/WAN detection, ARP targets, the presence rule)
- `src/aioubus/exceptions.py`: error hierarchy rooted at `UbusError`; `const.py` has the status codes
- `tests/`: unit tests against `FakeUbus` (`conftest.py`), a local HTTP/HTTPS server that replays fixtures
- `tests/fixtures/openwrt-*`: raw bodies captured from real devices; `derived/` holds bodies written from upstream source, with the source cited
- `tests/lab_scenarios.py`: the live checks; `test_live.py` runs them against a router, `test_lab_replay.py` replays their recordings (`fixtures/openwrt-*-lab/`)
- `scripts/capture_fixtures.py`: captures new fixtures from a live device
- `openwrt/`: copy-paste router setup (`setup.sh`), the `rpcd-acl-aioubus` package and `build.sh` (SDK build and checks, also run in CI); see its README
- `real_test/`: QEMU OpenWrt lab with fake LAN and Wi-Fi clients (see below)

## Checks

CI runs all of these. Run them before you finish a change:

```bash
uv sync
uv run ruff format --check . && uv run ruff check .
uv run ty check                # type check: src, tests and scripts; warnings fail
uv run pytest                  # coverage gate in CI: --cov-fail-under=95
```

## Testing against a real router

Use the lab in `real_test/` for any change that affects what goes over the
wire or how payloads are parsed: new wrappers, model fields, error mapping,
session handling. It is documented in
[real_test/openwrt-presence-testlab.md](real_test/openwrt-presence-testlab.md).

```bash
./real_test/lab.sh up      # once: boots and provisions the OpenWrt 25.12 VM
./real_test/lab.sh test    # fake devices up, then tests/test_live.py over HTTP and HTTPS
./real_test/lab.sh record  # same over HTTP, writes the recordings test_lab_replay.py replays
./real_test/lab.sh stop
```

The lab is for finding out how a router behaves. What you learn there goes
into tests that run without it:

- A new live check goes into `tests/lab_scenarios.py`, in the scenario list
  of the account it needs. `lab.sh record` records it, and
  `tests/test_lab_replay.py` replays the recording in CI. Review the
  recording (`git diff`) before you commit it.
- Single payloads go into `tests/fixtures/` (`lab.sh capture`) for unit
  tests of parsers and error mapping.
- Only what needs real time or a real network stays live-only
  (`test_live_session_expiry_relogin`).

- The lab needs KVM, qemu and sudo (for the bridge and the fake devices).
  If you can't run it, for example in a sandbox, say so in your summary.
  Don't claim live verification you didn't do.
- `./real_test/lab.sh capture` records fixtures, including hostapd data
  from virtual radios, into `real_test/.lab/captures/`. Review them before
  you copy them into `tests/fixtures/`.
- rpcd's root is not unrestricted: its login grants every ACL *group*, so
  root can call only what some installed ACL grants (`-32002` otherwise),
  and `uci` access is per config name. Keep this in mind when you interpret
  a status from the lab.
- Scenarios must skip cleanly (`need()`) when the router isn't expected to
  have what they check; `test_live.py` skips when its `AIOUBUS_LIVE_*`
  variables are unset.
- `lab.sh package` builds `rpcd-acl-aioubus` with `openwrt/build.sh`,
  installs it on the lab router and checks it. Run it after changing
  anything in `openwrt/`.
- `lab.sh upgrade` runs a sysupgrade with the package and with the setup block
  in VMs of its own (no sudo). Run it after changing what `openwrt/` installs
  or keeps.
- The lab creates its restricted account with `openwrt/setup.sh`, which the
  README quotes verbatim (`tests/test_openwrt_files.py` keeps the copies
  identical). If you change the ACL or the block, run `lab.sh accounts`.

## Conventions

- Model payloads from captured traffic, not from guesses. If a shape exists
  only in upstream source, add it under `fixtures/derived/` with the source
  cited, keep the model permissive (`raw` field), and record it in the
  README's *Verification* table.
- No presence state: no last-seen tracking, grace periods or `consider_home`
  in the library, and don't suggest them for the HA integrations either.
  The router owns that (`max_inactivity`); see the README's *Presence and
  grace periods* section.
- Normalize MACs once, at the library boundary: lowercase, colon-separated.
- Never let `aiohttp`, `json`, `KeyError` or `TypeError` escape. Map them to
  a `UbusError` subclass and keep the original as `__cause__`.
- Never log credentials or session tokens.
- Don't copy code from `openwrt-ubus-rpc` or `openwrt-luci-rpc`.
- Update `README.md` (API docs, required packages, ACL) and `CHANGELOG.md`
  with every user-visible change.

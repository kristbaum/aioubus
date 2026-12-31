"""Test openwrt/rpcd-mod-lanclients on the lab router (see its README).

Installs the plugin and a throwaway login, compares what it lists with the
fakes that are up, and removes both again. Without ``--no-sudo`` it also takes
fakes away and brings them back, which asks for the sudo password.
"""

# ruff: noqa: ASYNC221, INP001, PLR2004, S603, S607, T201

import argparse
import asyncio
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from aioubus import UbusClient
from aioubus.exceptions import UbusPermissionError

HERE = Path(__file__).resolve().parent
FILES = HERE.parent / "openwrt" / "rpcd-mod-lanclients" / "files"
PLUGIN = "/usr/share/rpcd/ucode/lanclients"
ACL = "/usr/share/rpcd/acl.d/lanclients.json"
USER, PASSWORD = "lanprobe", "probe-test-pw"
QUIET_DHCP = "a8:23:fe:a1:00:09"  # tv: has a lease, pings only every 10 min
LEAVING = {  # fake: (how it leaves, MAC)
    "desktop": ("sleep", "02:00:00:a1:00:05"),
    "v6-server": ("sleep", "02:00:00:c3:00:04"),
    "iphone": ("down", "f0:18:98:b2:00:01"),
}
# The kernel keeps an entry REACHABLE for up to 45 s, then the probe must fail.
LEAVE_TIMEOUT = 75

# busybox' `ip neigh` can only show and flush.
DEAD_HOSTS = """
import * as rtnl from 'rtnl';
const C = rtnl.const, add = ARGV[0] == 'add';
for (let h in [
	[2, '192.168.77.240', '02:de:ad:00:00:04'],
	[10, 'fe80::dead', '02:de:ad:00:00:06'],
])
	rtnl.request(
		add ? C.RTM_NEWNEIGH : C.RTM_DELNEIGH,
		add ? C.NLM_F_CREATE | C.NLM_F_REPLACE : 0,
		{ family: h[0], dev: 'br-lan', dst: h[1],
			...(add ? { lladdr: h[2], state: C.NUD_STALE } : {}) });
"""
# Entries that are REACHABLE already keep the timer of the old lifetime.
ALL_STALE = """
import * as rtnl from 'rtnl';
const C = rtnl.const;
for (let n in rtnl.request(C.RTM_GETNEIGH, C.NLM_F_DUMP, {}))
	if (n.dev == 'br-lan' && n.state == C.NUD_REACHABLE)
		rtnl.request(C.RTM_NEWNEIGH, C.NLM_F_REPLACE,
			{ family: n.family, dev: n.dev, dst: n.dst, lladdr: n.lladdr, state: C.NUD_STALE });
"""
FORGET_IPV4 = """
import * as rtnl from 'rtnl';
const C = rtnl.const;
for (let n in rtnl.request(C.RTM_GETNEIGH, C.NLM_F_DUMP, {}))
	if (n.lladdr == ARGV[0] && n.family == 2)
		rtnl.request(C.RTM_DELNEIGH, 0, { family: 2, dev: n.dev, dst: n.dst });
"""

failures: list[str] = []


def check(what: str, ok: object, detail: object = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {what}{f': {detail}' if detail else ''}", flush=True)
    if not ok:
        failures.append(what)


def ssh(command: str, stdin: str = "") -> str:
    run = subprocess.run(
        [HERE / "lab.sh", "ssh", command], input=stdin, capture_output=True, text=True, check=False
    )
    if run.returncode:
        raise SystemExit(f"router command failed: {command}\n{run.stdout}{run.stderr}")
    return run.stdout.strip()


def fakes(*args: str) -> None:
    subprocess.run([HERE / "lab.sh", "fakes", *args], check=True)


def expected(kind: str) -> dict[str, str]:
    out = subprocess.run(
        [HERE / "fakedevs.sh", "expect", kind], capture_output=True, text=True, check=True
    ).stdout.strip()
    pairs = (item.split("=", 1) for item in out.split(",") if item)
    return dict(pairs)


def install() -> None:
    ssh(f"cat > {PLUGIN}", (FILES / "lanclients").read_text())
    ssh(f"cat > {ACL}", (FILES / "lanclients.json").read_text())
    ssh(
        f"uci -q delete rpcd.{USER}; uci set rpcd.{USER}=login;"
        f"uci set rpcd.{USER}.username={USER};"
        f'uci set rpcd.{USER}.password="$(uhttpd -m {PASSWORD})";'
        f"uci add_list rpcd.{USER}.read=lanclients; uci commit rpcd;"
        "/etc/init.d/rpcd reload; sleep 2; ubus list lanclients"
    )


def remove() -> None:
    ssh(
        f"rm -f {PLUGIN} {ACL}; uci -q delete rpcd.{USER}; uci commit rpcd;"
        "cat > /tmp/dead.uc; ucode /tmp/dead.uc del; rm /tmp/dead.uc; /etc/init.d/rpcd reload",
        DEAD_HOSTS,
    )


async def listed(client: UbusClient, **args: bool) -> dict[str, Any]:
    return (await client.call("lanclients", "list", args))["clients"]


async def presence(plugin: UbusClient, hass: UbusClient) -> None:
    lan, fixed, wifi, ipv6 = (expected(k) for k in ("lan", "fixed", "wifi", "ipv6"))
    everyone = {*lan, *fixed, *wifi, *ipv6}
    # Quiet IPv6-only fakes have no lease: make the router hear from them once.
    ssh("ping -6 -c 2 ff02::1%br-lan >/dev/null; true")
    check("fakes are up", bool(lan and fixed and wifi and ipv6), len(everyone))
    host_mac = ssh("ip neigh show 192.168.77.2 | sed 's/.*lladdr \\([^ ]*\\).*/\\1/'")

    ssh(
        "cat > /tmp/dead.uc; ucode /tmp/dead.uc add; rm /tmp/dead.uc;"
        "[ $(ip neigh | grep -c 02:de:ad) = 2 ]",
        DEAD_HOSTS,
    )
    calls = 0
    task = asyncio.create_task(listed(plugin))
    start = time.monotonic()
    while not task.done():
        await hass.call("uci", "get", {"config": "dhcp"})
        calls += 1
    clients = await task
    took = time.monotonic() - start
    check("finds every fake", everyone <= clients.keys(), sorted(everyone - clients.keys()))
    extra = sorted(clients.keys() - everyone - {host_mac})
    check("lists nobody else, dead hosts included", not extra, extra)
    check("answers within 2 s", took < 2, f"{took:.2f} s")
    check("doesn't block rpcd", calls > 20, f"{calls} other calls answered")
    wrong = [
        m for m, n in {**fixed, **lan}.items() if n != (clients.get(m, {}).get("hostname") or "")
    ]
    check("names match", not wrong, wrong)
    no_v6 = [m for m in ipv6 if not clients.get(m, {}).get("ipv6")]
    check("IPv6 fakes have an IPv6 address", not no_v6, no_v6)
    check("Wi-Fi fakes have an AP", all(clients.get(m, {}).get("wifi") for m in wifi))

    found = (await hass.get_presence()).clients.keys()
    print(f"     get_presence() for comparison: missing {sorted(everyone - found)}")

    # Only the lease is left of a quiet device: the plugin must resolve it.
    out = ssh(
        f"cat > /tmp/forget.uc; ucode /tmp/forget.uc {QUIET_DHCP}; rm /tmp/forget.uc;"
        f"echo entry=$(ip neigh | grep {QUIET_DHCP} | grep -vc FAILED);"
        f"echo listed=$(ubus call lanclients list | grep -c {QUIET_DHCP})",
        FORGET_IPV4,
    )
    check(
        "finds a device known only by its lease",
        out.split() == ["entry=0", "listed=1"],
        out.split(),
    )


async def expiry(plugin: UbusClient) -> None:
    """Entries that expire while the plugin waits for a dead host still count."""
    everyone = {m for k in ("lan", "fixed", "wifi") for m in expected(k)}
    knobs = "/proc/sys/net/ipv[46]/neigh/br-lan/base_reachable_time_ms"
    ssh(f"for f in {knobs}; do echo 600 > $f; done")
    try:
        missed = set[str]()
        for _ in range(5):
            ssh("cat > /tmp/dead.uc; ucode /tmp/dead.uc add; rm /tmp/dead.uc", DEAD_HOSTS)
            ssh("cat > /tmp/stale.uc; ucode /tmp/stale.uc; rm /tmp/stale.uc", ALL_STALE)
            missed |= everyone - (await listed(plugin)).keys()
    finally:
        ssh(f"for f in {knobs}; do echo 30000 > $f; done")
    check("lists devices whose entries expire during the call", not missed, len(missed) or "")


async def access(plugin: UbusClient, hass: UbusClient) -> None:
    for client, name, obj, method, args in (
        (hass, "hass", "lanclients", "list", {}),
        (plugin, USER, "file", "read", {"path": "/etc/shadow"}),
        (plugin, USER, "luci-rpc", "getHostHints", {}),
    ):
        try:
            await client.call(obj, method, args)
        except UbusPermissionError:
            denied = True
        else:
            denied = False
        check(f"{name} may not call {obj} {method}", denied)


async def stability(plugin: UbusClient) -> None:
    usage = (
        "P=$(pidof rpcd); echo $(ls /proc/$P/fd | wc -l) "
        "$(sed -n 's/VmRSS:[^0-9]*\\([0-9]*\\).*/\\1/p' /proc/$P/status)"
    )
    pid = ssh("pidof rpcd")
    await asyncio.gather(*(listed(plugin, probe=False) for _ in range(100)))
    fds, rss = map(int, ssh(usage).split())
    for batch in range(5):
        await asyncio.gather(*(listed(plugin, probe=batch == 0) for _ in range(100)))
    fds2, rss2 = map(int, ssh(usage).split())
    check("500 calls leak no file descriptors", fds2 <= fds + 2, f"{fds} -> {fds2}")
    check("500 calls leak little memory", rss2 - rss < 512, f"{rss} -> {rss2} KiB")
    check("rpcd didn't restart", ssh("pidof rpcd") == pid)


async def leaving(plugin: UbusClient) -> None:
    gone_after: dict[str, float] = {}
    left_at: dict[str, float] = {}
    try:
        for name, (command, _) in LEAVING.items():
            fakes(command, name)
            left_at[name] = time.monotonic()
        while (
            len(gone_after) < len(LEAVING)
            and time.monotonic() - min(left_at.values()) < LEAVE_TIMEOUT
        ):
            clients = await listed(plugin)
            for name, (_, mac) in LEAVING.items():
                if name not in gone_after and mac not in clients:
                    gone_after[name] = time.monotonic() - left_at[name]
            await asyncio.sleep(1)
    finally:
        for name in LEAVING:
            fakes("up", name)
    for name in LEAVING:
        after = gone_after.get(name)
        check(f"{name} disappears", after is not None, f"after {after:.0f} s" if after else "")
    fakes("wait", "60")
    missing = set(LEAVING)
    deadline = time.monotonic() + 30
    while missing and time.monotonic() < deadline:
        clients = await listed(plugin)
        missing = {n for n in missing if LEAVING[n][1] not in clients}
        await asyncio.sleep(1)
    check("all of them come back", not missing, sorted(missing))


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-sudo", action="store_true", help="skip fakes that leave")
    options = parser.parse_args()
    if not options.no_sudo:
        subprocess.run(["sudo", "-v"], check=True)
    try:
        install()
        async with (
            UbusClient("192.168.77.1", USER, PASSWORD) as plugin,
            UbusClient("192.168.77.1", "hass", "testlab-hass") as hass,
        ):
            await presence(plugin, hass)
            await expiry(plugin)
            await access(plugin, hass)
            await stability(plugin)
            if not options.no_sudo:
                await leaving(plugin)
    finally:
        remove()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

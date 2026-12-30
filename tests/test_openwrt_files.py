"""The router setup exists three times; keep the copies identical.

``openwrt/setup.sh`` is the copy-paste block, the README quotes it verbatim
(``real_test/lab.sh`` runs it), and the package installs
``files/aioubus.json``, ``files/aioubus-arp-scan`` and ``files/aioubus-ping6``,
which must be the ACL and the wrappers the block writes.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "openwrt" / "setup.sh"
ACL = ROOT / "openwrt" / "rpcd-acl-aioubus" / "files" / "aioubus.json"
WRAPPER = ROOT / "openwrt" / "rpcd-acl-aioubus" / "files" / "aioubus-arp-scan"
PING = ROOT / "openwrt" / "rpcd-acl-aioubus" / "files" / "aioubus-ping6"


def readme_block(lang: str, after: str) -> str:
    readme = (ROOT / "README.md").read_text()
    section = readme[readme.index(after) :]
    match = re.search(rf"^```{lang}\n(.*?)^```$", section, re.MULTILINE | re.DOTALL)
    assert match is not None, f"no {lang} block after {after!r}"
    return match.group(1)


def test_readme_quotes_setup_block() -> None:
    assert readme_block("sh", "### Minimal ACL") == SETUP.read_text()


def test_setup_block_writes_package_acl() -> None:
    match = re.search(r"<<'ACL'\n(.*?)^ACL$", SETUP.read_text(), re.MULTILINE | re.DOTALL)
    assert match is not None
    assert match.group(1) == ACL.read_text()


@pytest.mark.parametrize(("tag", "wrapper"), [("WRAPPER", WRAPPER), ("PING6", PING)])
def test_setup_block_writes_package_wrapper(tag: str, wrapper: Path) -> None:
    match = re.search(rf"<<'{tag}'\n(.*?)^{tag}$", SETUP.read_text(), re.MULTILINE | re.DOTALL)
    assert match is not None
    assert match.group(1) == wrapper.read_text()


@pytest.mark.parametrize("wrapper", [WRAPPER, PING])
def test_wrapper_is_executable(wrapper: Path) -> None:
    assert wrapper.stat().st_mode & 0o111


def ping_wrapper(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - our own script
        ["/bin/sh", str(PING), *arguments], capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["-I", "br-lan"],
        ["-f", "::1", "::1"],
        ["-I", "-x", "::1"],
        ["-I", "br-lan;id", "::1"],
        ["-I", "a-name-of-16-char", "::1"],
        ["-I", "br-lan", "-f"],
        ["-I", "br-lan", "192.168.1.1"],
        ["-I", "br-lan", "fe80::1%lo"],
        ["-I", "br-lan", "::1 -f"],
        ["-I", "br-lan", "1:" * 20],
        ["-I", "br-lan", *["::1"] * 65],
    ],
)
def test_ping_wrapper_refuses(arguments: list[str]) -> None:
    run = ping_wrapper(*arguments)
    assert run.returncode == 2
    assert run.stderr.startswith("aioubus-ping6: ")
    assert run.stdout == ""


def test_ping_wrapper_check() -> None:
    assert ping_wrapper("--check").returncode == 0


def test_readme_shows_package_acl() -> None:
    shown = readme_block("json", "The ACL on its own")
    assert shown == ACL.read_text()
    group = json.loads(shown)["aioubus"]["read"]
    # arp-scan itself would run with any arguments, -W <file> included.
    assert "/usr/libexec/aioubus-arp-scan" in group["file"]
    assert not any(
        "arp-scan" in path for path in group["file"].keys() - {"/usr/libexec/aioubus-arp-scan"}
    )
    assert "network" not in group["uci"]  # may hold PPPoE credentials
    assert "wireless" not in group["uci"]  # holds the Wi-Fi keys
    # returns each interface's configuration, the Wi-Fi keys included
    assert "getWirelessDevices" not in group["ubus"]["luci-rpc"]

"""The router setup exists three times; keep the copies identical.

``openwrt/setup.sh`` is the copy-paste block, the README quotes it verbatim
(``real_test/lab.sh`` runs it), and the package installs
``files/aioubus.json`` and ``files/aioubus-arp-scan``, which must be the ACL
and the arp-scan wrapper the block writes.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "openwrt" / "setup.sh"
ACL = ROOT / "openwrt" / "rpcd-acl-aioubus" / "files" / "aioubus.json"
MAKEFILE = ROOT / "openwrt" / "rpcd-acl-aioubus" / "Makefile"
WRAPPER = ROOT / "openwrt" / "rpcd-acl-aioubus" / "files" / "aioubus-arp-scan"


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


def test_setup_block_writes_package_wrapper() -> None:
    match = re.search(r"<<'WRAPPER'\n(.*?)^WRAPPER$", SETUP.read_text(), re.MULTILINE | re.DOTALL)
    assert match is not None
    assert match.group(1) == WRAPPER.read_text()


def test_package_fits_the_packages_feed() -> None:
    # openwrt/packages allows dependencies on base and itself only;
    # rpcd-mod-luci is in the LuCI feed, so users install it themselves.
    match = re.search(r"^  DEPENDS:=(.*)$", MAKEFILE.read_text(), re.MULTILINE)
    assert match is not None
    assert match.group(1).split() == ["+rpcd", "+rpcd-mod-file", "+rpcd-mod-iwinfo", "+arp-scan"]


def test_wrapper_is_executable() -> None:
    assert WRAPPER.stat().st_mode & 0o111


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

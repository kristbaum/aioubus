"""The router setup exists three times; keep the copies identical.

``openwrt/setup.sh`` is the copy-paste block, the README quotes it verbatim
(``real_test/lab.sh`` runs it), and the package installs
``files/aioubus.json``, which must be the ACL the block writes.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "openwrt" / "setup.sh"
ACL = ROOT / "openwrt" / "rpcd-acl-aioubus" / "files" / "aioubus.json"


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


def test_readme_shows_package_acl() -> None:
    shown = readme_block("json", "The ACL on its own")
    assert shown == ACL.read_text()
    group = json.loads(shown)["aioubus"]["read"]
    assert "/usr/bin/arp-scan" in group["file"]
    assert "network" not in group["uci"]  # may hold PPPoE credentials

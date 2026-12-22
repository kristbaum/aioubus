"""The live scenarios, replayed from recordings of the QEMU lab.

Each recording holds what the router answered when ``tests/test_live.py``
ran the scenario against the lab (``real_test/lab.sh record``). Replaying it
runs the same checks without a router: the client sends the same requests,
and :class:`~lab_recording.Replay` answers each with the recorded body.
"""

from pathlib import Path

import pytest
from conftest import FIXTURES, FakeUbus
from lab_recording import Replay, load
from lab_scenarios import SCENARIOS, Lab

from aioubus import UbusClient

LAB = "openwrt-25.12.7-lab"
RECORDINGS = {path.stem: load(path) for path in sorted((FIXTURES / LAB).glob("*.json"))}


def logins(ubus: FakeUbus) -> int:
    return sum(
        isinstance(r, dict) and r.get("params", [None])[1:3] == ["session", "login"]
        for r in ubus.requests
    )


def test_no_stale_recordings() -> None:
    recorded = {(a, n) for a, (_, _, scenarios) in RECORDINGS.items() for n in scenarios}
    assert recorded <= {(a, n) for a, scenarios in SCENARIOS.items() for n in scenarios}


@pytest.mark.parametrize(
    ("account", "name"),
    [(a, n) for a, scenarios in SCENARIOS.items() for n in scenarios],
)
async def test_replay(account: str, name: str, ubus: FakeUbus) -> None:
    if name not in RECORDINGS.get(account, ("", None, {}))[2]:
        pytest.skip(reason="not recorded yet: run real_test/lab.sh record")
    username, expect, scenarios = RECORDINGS[account]
    replay = Replay(scenarios[name])
    ubus.route = replay
    async with UbusClient(
        "127.0.0.1", username, "unused", scheme=ubus.scheme, port=ubus.port, verify_ssl=False
    ) as client:
        await SCENARIOS[account][name](Lab(client, expect, lambda: logins(ubus)))
    assert not replay.unmatched, replay.unmatched


def test_recordings_hold_no_secrets() -> None:
    text = "".join(p.read_text() for p in Path(FIXTURES / LAB).glob("*.json"))
    assert "testlab-" not in text  # the lab's passwords
    assert "Ubuntu" not in text  # the host's QEMU machine name, see lab_recording
    assert '"password": "<redacted>"' in text

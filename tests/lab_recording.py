"""Record a client's HTTP exchanges with a router, and replay them.

A recording file holds, per scenario of :mod:`lab_scenarios`, the requests
the client sent and the raw bodies the router answered, plus the
:class:`~lab_scenarios.Expect` the scenarios were run with::

    {"source": ..., "username": ..., "expect": {...},
     "scenarios": {"<name>": [{"request": {...}, "body": "..."}, ...]}}

Session tokens are replaced with placeholders and passwords are redacted.
The MAC addresses and names in the lab recordings belong to the lab's fake
devices (``real_test/fakedevs.sh``). The CPU and machine names the router
reports (the host's, under QEMU) are replaced with ``Example CPU`` and
``Example Board X1``, as in the other fixtures. Don't record a real
network without anonymising it first.
"""

import json
import re
from collections import defaultdict, deque
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
from lab_scenarios import Expect

_SID_RE = re.compile(r"[0-9a-f]{32}")
NULL_SID = "0" * 32
# The board as the router reports it: under QEMU, the host's CPU and machine.
_BOARD = (
    (re.compile(r'"system":"[^"]*"'), '"system":"Example CPU"'),
    (re.compile(r'"model":"[^"]*"'), '"model":"Example Board X1"'),
    (re.compile(r'"board_name":"[^"]*"'), '"board_name":"example-board-x1"'),
    (
        re.compile(r'"model":\{"id":"[^"]*","name":"[^"]*"\}'),
        '"model":{"id":"example-board-x1","name":"Example Board X1"}',
    ),
)


def anonymise(text: str) -> str:
    """Replace the board's CPU and model names in a raw response body."""
    for pattern, replacement in _BOARD:
        text = pattern.sub(replacement, text)
    return text


def request_key(request: Any) -> str:
    """What a replayed request is matched on: everything but the session token."""
    if not isinstance(request, dict):
        return "raw"
    params = list(request.get("params") or [])
    if request.get("method") == "call" and len(params) == 4:
        _sid, obj, procedure, args = params
        if (obj, procedure) == ("session", "login"):
            args = {"username": args.get("username")}
        return json.dumps(["call", obj, procedure, args], sort_keys=True)
    return json.dumps([request.get("method"), params], sort_keys=True)


class Recorder:
    """Collects request and response bodies of an ``aiohttp`` session."""

    def __init__(self) -> None:
        self._exchanges: list[SimpleNamespace] = []
        trace = aiohttp.TraceConfig()
        trace.on_request_chunk_sent.append(self._sent)
        trace.on_response_chunk_received.append(self._received)
        self.trace = trace

    async def _sent(self, _s: aiohttp.ClientSession, ctx: SimpleNamespace, params: Any) -> None:
        if not hasattr(ctx, "request"):
            ctx.request, ctx.body = b"", b""
            self._exchanges.append(ctx)
        ctx.request += params.chunk

    async def _received(self, _s: aiohttp.ClientSession, ctx: SimpleNamespace, params: Any) -> None:
        ctx.body += params.chunk

    def logins(self) -> int:
        return sum(b'"session", "login"' in ex.request for ex in self._exchanges)

    def exchanges(self, secrets: list[str]) -> list[dict[str, Any]]:
        """The exchanges so far, with tokens and ``secrets`` replaced."""
        tokens: dict[str, str] = {NULL_SID: NULL_SID}
        out = []
        for ex in self._exchanges:
            request = json.loads(ex.request)
            text = ex.body.decode()
            if request_key(request).startswith('["call", "session", "login"'):
                request["params"][3]["password"] = "<redacted>"
                for sid in _SID_RE.findall(text):
                    tokens.setdefault(sid, f"{len(tokens):032x}")
            raw = json.dumps(request)
            for real, fake in tokens.items():
                raw, text = raw.replace(real, fake), text.replace(real, fake)
            for secret in secrets:
                raw, text = raw.replace(secret, "<redacted>"), text.replace(secret, "<redacted>")
            out.append({"request": json.loads(raw), "body": anonymise(text)})
        return out


def save(
    path: Path,
    source: str,
    username: str,
    expect: Expect,
    scenarios: dict[str, list[dict[str, Any]]],
) -> None:
    data = {
        "source": source,
        "username": username,
        "expect": asdict(expect),
        "scenarios": dict(sorted(scenarios.items())),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1) + "\n")


def load(path: Path) -> tuple[str, Expect, dict[str, list[dict[str, Any]]]]:
    data = json.loads(path.read_text())
    return data["username"], Expect(**data["expect"]), data["scenarios"]


class Replay:
    """Answers each request with the next recorded body for the same request."""

    def __init__(self, exchanges: list[dict[str, Any]]) -> None:
        self._bodies: dict[str, deque[str]] = defaultdict(deque)
        for ex in exchanges:
            self._bodies[request_key(ex["request"])].append(ex["body"])
        self.unmatched: list[Any] = []

    def __call__(self, request: Any) -> str:
        bodies = self._bodies.get(request_key(request))
        if not bodies:
            self.unmatched.append(request)
            return json.dumps(
                {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "not recorded"}}
            )
        # The last answer repeats: a scenario may ask once more than it did live.
        return bodies.popleft() if len(bodies) > 1 else bodies[0]

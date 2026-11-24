"""Same expert, different people, through the real member provider and the running Agent Bus.

Needs the bus, a customer-data instance and ``busctl.py users`` after it registered
(README: "同一位专家，不同的人用")::

    AGENTBUS_IT=1 pytest tests/integration/test_real_user_login.py

Each person is logged in with ``busctl.py login <user> --out <file>``, the way one
WorkSwarm is logged in as one person; the test writes those files under tmp_path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from openjiuwen.harness_protocol import (
    HarnessContext,
    HarnessInput,
    OutputChannel,
    OutputEvent,
    TurnEventKind,
    TurnLifecycleEvent,
)

from agentbus_harness import AgentBusConfig, AgentBusHarness, a2a

ROOT = Path(__file__).resolve().parents[4]  # repository root
CALLER = ROOT / ".local/bus/caller.json"
USERS = ROOT / ".local/bus/users.json"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("AGENTBUS_IT") != "1" or not CALLER.exists() or not USERS.exists(),
        reason="needs AGENTBUS_IT=1, the running Agent Bus and busctl users",
    ),
]
QUESTION = "列出贷款逾期的客户"


def login(user: str, tmp_path: Path) -> Path:
    out = tmp_path / f"login-{user}.json"
    python = ROOT / ".venv/bin/python"
    subprocess.run([str(python if python.exists() else sys.executable), str(ROOT / "bus/busctl.py"), "login", user,
                    "--out", str(out)], check=True, capture_output=True)
    return out


async def ask(monkeypatch: pytest.MonkeyPatch, login_file: Path | None) -> TurnLifecycleEvent | Any:
    monkeypatch.delenv("OPENJIUWEN_TEAM_JOIN", raising=False)
    a2a._USER_LOGINS.clear()
    env = {"AGENTBUS_CALLER_CONFIG": str(CALLER)}
    if login_file is not None:
        env["AGENTBUS_USER_LOGIN"] = str(login_file)
    h = AgentBusHarness(AgentBusConfig.from_mapping({"env": env}))
    await h.start(HarnessContext(agent_name="customer-data", agent_id="customer-data", host_session_id="it",
                                 system_prompt=""))
    try:
        receipt = await h.send(HarnessInput(content=QUESTION))
        events = [e async for e in h.turn_events(receipt.turn_id)]
    finally:
        await h.stop()
    answer = "".join(str(e.event.content) for e in events
                     if isinstance(e.event, OutputEvent) and e.event.channel is OutputChannel.ANSWER)
    end = [e.event for e in events if isinstance(e.event, TurnLifecycleEvent)][-1]
    return end, answer


@pytest.mark.parametrize("user, rows, who", [("wangmin", 3, "王敏 · 客户经理（本人管户）"),
                                             ("liqiang", 12, "李强 · 风险经理（全分行）")])
async def test_each_person_gets_their_own_scope(user, rows, who, tmp_path, monkeypatch):
    end, answer = await ask(monkeypatch, login(user, tmp_path))
    assert end.kind is TurnEventKind.FINISHED, end
    assert who in answer and f"逾期客户共 {rows} 户" in answer
    if user == "wangmin":
        assert "G 公司" not in answer and "A 公司" in answer


async def test_intern_and_the_service_account_are_stopped_at_the_gateway(tmp_path, monkeypatch):
    for login_file in (login("intern", tmp_path), None):
        end, answer = await ask(monkeypatch, login_file)
        assert end.kind is TurnEventKind.FAILED and answer == ""
        assert end.result.error.code == "CALLER_NOT_AUTHORIZED"
    assert json.loads((tmp_path / "login-intern.json").read_text())["username"] == "intern"

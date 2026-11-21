"""Against the running Agent Bus (README: "起 Agent Bus" + the demo expert).

    AGENTBUS_IT=1 pytest tests/integration                       # demo-expert, one call
    AGENTBUS_IT=1 AGENTBUS_IT_FAILOVER=1 pytest tests/integration  # + kill the serving instance

The failover test starts two instances of the demo role under the agent id
``agentbus-it`` (ports 19181/19182), grants it to the caller, kills whichever
instance serves the call right after its start phase, and expects the retry on
the other one. It leaves ``agentbus-it`` in RDC's agent list and in the caller's grants.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from openjiuwen.harness_protocol import (
    HarnessContext,
    HarnessInput,
    ItemLifecycleEvent,
    OutputChannel,
    OutputEvent,
    ProviderEvent,
    TurnEventKind,
    TurnLifecycleEvent,
)

from agentbus_harness import AgentBusConfig, AgentBusHarness

DEMO = Path(__file__).resolve().parents[4]  # demos/expert-bus
CALLER = DEMO / ".local/bus/caller.json"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("AGENTBUS_IT") != "1" or not CALLER.exists(),
        reason="needs AGENTBUS_IT=1 and the running Agent Bus",
    ),
]


def harness(monkeypatch: pytest.MonkeyPatch, **cfg: Any) -> AgentBusHarness:
    monkeypatch.delenv("OPENJIUWEN_TEAM_JOIN", raising=False)
    return AgentBusHarness(AgentBusConfig.from_mapping({"env": {"AGENTBUS_CALLER_CONFIG": str(CALLER)}, **cfg}))


def ctx(agent: str) -> HarnessContext:
    return HarnessContext(agent_name=agent, agent_id=agent, host_session_id="it", system_prompt="")


def outputs(events: list[Any], channel: OutputChannel) -> str:
    return "".join(
        str(e.event.content) for e in events if isinstance(e.event, OutputEvent) and e.event.channel is channel
    )


async def test_demo_expert_streams_through_the_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    h = harness(monkeypatch)
    await h.start(ctx("demo-expert"))
    receipt = await h.send(HarnessInput(content="集成测试"))
    events = [e async for e in h.turn_events(receipt.turn_id)]
    await h.stop()
    end = [e.event for e in events if isinstance(e.event, TurnLifecycleEvent)][-1]
    assert end.kind is TurnEventKind.FINISHED, end.result.error
    assert end.result.final_output == "收到：集成测试。"
    assert outputs(events, OutputChannel.REASONING) and outputs(events, OutputChannel.ANSWER) == "收到：集成测试。"
    items = [e.event for e in events if isinstance(e.event, ItemLifecycleEvent)]
    assert [i.kind.value for i in items] == ["started", "completed"] and items[0].data["name"] == "echo"
    assert any(isinstance(e.event, ProviderEvent) and e.event.event_type == "phase.start" for e in events)


def _launch(port: int, config: Path, machine: str) -> tuple[subprocess.Popen[str], str]:
    proc = subprocess.Popen(
        [
            str(DEMO / ".venv/bin/python"),
            "-m",
            "expertbus_expert.host",
            "--role",
            "demo",
            "--config",
            str(config),
            "--port",
            str(port),
            "--bus",
            str(DEMO / ".local/bus/expert.json"),
            "--advertise-host",
            "host.docker.internal",
            "--machine",
            machine,
        ],
        cwd=DEMO / "experts",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    deadline = time.monotonic() + 30
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        try:
            state = json.loads(line)
        except ValueError:
            continue
        if state.get("state") == "registered":
            return proc, str(state["instance_id"])
    proc.kill()
    raise RuntimeError(f"instance on {port} did not register")


@pytest.mark.skipif(os.environ.get("AGENTBUS_IT_FAILOVER") != "1", reason="set AGENTBUS_IT_FAILOVER=1")
async def test_killed_instance_fails_over(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "role.json"
    config.write_text(json.dumps({"agent_id": "agentbus-it"}), encoding="utf-8")
    procs = dict([_launch(19181, config, "it-a")[::-1], _launch(19182, config, "it-b")[::-1]])
    try:
        subprocess.run(
            [str(DEMO / ".venv/bin/python"), str(DEMO / "bus/busctl.py"), "grant", "agentbus-it"],
            check=True,
            capture_output=True,
        )
        h = harness(monkeypatch, failover_wait_s=20)
        await h.start(ctx("agentbus-it"))
        receipt = await h.send(HarnessInput(content="故障切换"))
        events: list[Any] = []
        killed = None
        started = time.monotonic()
        async for envelope in h.turn_events(receipt.turn_id):
            events.append(envelope)
            event = envelope.event
            if isinstance(event, ProviderEvent) and event.event_type == "phase.start" and killed is None:
                killed = str(event.payload["instance"])
                procs[killed].send_signal(signal.SIGKILL)
        await h.stop()
        elapsed = time.monotonic() - started
        end = [e.event for e in events if isinstance(e.event, TurnLifecycleEvent)][-1]
        assert end.kind is TurnEventKind.FINISHED, end.result.error
        survivor = next(i for i in procs if i != killed)
        answer = outputs(events, OutputChannel.ANSWER)
        assert f"实例 {killed} 离线，已切到 {survivor}" in answer and answer.endswith("收到：故障切换。")
        assert end.result.provider_data["attempts"] == 2 and elapsed < 25
        print(
            json.dumps(
                {
                    "killed": killed,
                    "survivor": survivor,
                    "elapsed_s": round(elapsed, 1),
                    "waits": [
                        e.event.payload
                        for e in events
                        if isinstance(e.event, ProviderEvent) and e.event.event_type == "failover.wait"
                    ],
                },
                ensure_ascii=False,
                default=dict,
            )
        )
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
        for proc in procs.values():
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

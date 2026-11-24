"""AgentBusHarness against a fake bus (a real local HTTP/SSE server, see fake_bus.py)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
from openjiuwen.harness_protocol import (
    HarnessContext,
    HarnessInput,
    ItemEventKind,
    ItemLifecycleEvent,
    OutputChannel,
    OutputEvent,
    ProviderEvent,
    TurnEventKind,
    TurnLifecycleEvent,
)

import fake_bus
from agentbus_harness import AgentBusConfig, AgentBusHarness, a2a
from agentbus_harness.inputs import Signal, Upstream
from agentbus_harness.team import Completion, TeamTask

from agentbus_harness.mapping import QUERY_LINE

from fake_bus import COMPLETED, FakeBus, artifact, run, start, status, submitted

HANDOFF = """<team-clock now="2026-11-21 09:00:00 +08:00"/>

<team-inbound from="team_leader" message_id="m-1" type="direct" time="2026-11-21 09:00:00 +08:00">
[任务开工] 任务 [task-1]「应收账款分析」已由调度框架启动并指派给你，现在开始执行。

## 目标与验收标准

分析应收账款周转天数 &amp; 坏账

## 上下游

- 上游（已完成、你可依赖的交付）：
（无）

## 交付方式

- 完成后调用 `member_complete_task(task_id='task-1', summary=..., note=...)` 提交
</team-inbound>"""

TEAM_CONTEXT = """<team-context>
# 成员身份

你的 member_name: material
</team-context>
"""


class FakeTeam:
    member_name, team_name, session_id, autonomous = "material", "team-x", "sess-1", False

    def __init__(
        self, *tasks: TeamTask, upstream: list[Upstream] | None = None, completion: Completion | None = None
    ) -> None:
        self.tasks = {t.task_id: t for t in tasks}
        self.ups = upstream or []
        self.completion = completion or Completion(True, "completed")
        self.completed: list[tuple[str, str, str]] = []
        self.queue: list[TeamTask] = []  # pending tasks assigned to the member (autonomous follow-on)
        self.signals: list[Signal] = []
        self.log: list[tuple[str, Any]] = []  # board writes in order (branch tasks, completions, cancels)

    async def pick(self, signal: Signal) -> TeamTask | None:
        self.signals.append(signal)
        return next((self.tasks[i] for i in signal.task_ids if i in self.tasks), None)

    async def upstream(self, task_id: str) -> list[Upstream]:
        return self.ups

    async def next_assigned(self) -> TeamTask | None:
        return self.queue.pop(0) if self.queue else None

    async def complete(self, task: TeamTask, *, summary: str, note: str) -> Completion:
        self.completed.append((task.task_id, summary, note))
        self.log.append(("complete", task.task_id))
        return self.completion

    async def add_tasks(self, specs: list[dict[str, Any]]) -> list[str]:
        self.log.append(("add", [s["task_id"] for s in specs]))
        return [s["task_id"] for s in specs]

    async def cancel(self, task_id: str) -> bool:
        self.log.append(("cancel", task_id))
        return True


TASK = TeamTask(
    task_id="task-1", title="应收账款分析", content="分析应收账款周转天数 & 坏账", status="in_progress", revision=0
)


def make(
    bus: FakeBus,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    team: FakeTeam | None = None,
    env_extra: dict[str, str] | None = None,
    **cfg: Any,
) -> AgentBusHarness:
    monkeypatch.delenv("OPENJIUWEN_TEAM_JOIN", raising=False)
    for var in ("EXPERT_AGENT_ID", "AGENTBUS_AGENT_ID", "AGENTBUS_CALLER_CONFIG", "AGENTBUS_SERVICE_URL", "AGENTBUS_USER_LOGIN"):
        monkeypatch.delenv(var, raising=False)
    caller = tmp_path / "caller.json"
    caller.write_text(json.dumps(bus.caller()), encoding="utf-8")
    env = {"AGENTBUS_CALLER_CONFIG": str(caller), "AGENTBUS_SERVICE_URL": bus.url, **(env_extra or {})}
    if team is not None:
        env["OPENJIUWEN_TEAM_JOIN"] = "{}"  # the opener below stands in for the real client
    config = AgentBusConfig.from_mapping(
        {
            "cwd": "/w",
            "env": env,
            "inherit_process_env": False,
            "skills": (),
            "skill_conflict": "skip",
            "failover_wait_s": 3,
            "probe_interval_s": 0.05,
            "query_timeout_s": 1,
            **cfg,
        }
    )

    @contextlib.asynccontextmanager
    async def opener(_env: dict[str, str]):  # type: ignore[no-untyped-def]
        yield team

    return AgentBusHarness(config, team_opener=opener)


def context(name: str = "material") -> HarnessContext:
    return HarnessContext(agent_name=name, agent_id=f"team-x_{name}", host_session_id="host-1", system_prompt="")


async def run_turn(harness: AgentBusHarness, text: str) -> list[Any]:
    receipt = await harness.send(HarnessInput(content=text))
    return [e async for e in harness.turn_events(receipt.turn_id)]


def payloads(events: list[Any], kind: type) -> list[Any]:
    return [e.event for e in events if isinstance(e.event, kind)]


def text_of(events: list[Any], channel: OutputChannel) -> str:
    return "".join(str(e.content) for e in payloads(events, OutputEvent) if e.channel is channel)


def terminal(events: list[Any]) -> TurnLifecycleEvent:
    return payloads(events, TurnLifecycleEvent)[-1]


async def test_handoff_maps_stream_and_completes_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.scripts = [run(result={"metrics": [1]}, tool_result="x" * 25000)]
        team = FakeTeam(TASK, upstream=[Upstream("取数", "fetcher", "营收 100 亿")])
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        events = await run_turn(harness, HANDOFF)
        await harness.stop()

    end = terminal(events)
    assert end.kind is TurnEventKind.FINISHED and end.result.final_output == "收到：你好。"
    assert text_of(events, OutputChannel.REASONING) == "先确认问题，再查数据。"
    assert text_of(events, OutputChannel.ANSWER) == "收到：你好。"
    items = payloads(events, ItemLifecycleEvent)
    assert [(i.kind, i.item_type) for i in items] == [
        (ItemEventKind.STARTED, "tool"),
        (ItemEventKind.COMPLETED, "tool"),
    ]
    assert items[0].data["name"] == "echo" and items[0].data["arguments"] == {"q": "你好"}
    result = items[1].data["result"]
    assert len(result) == 20000 + len("…[truncated]") and result.endswith("…[truncated]")
    item_ids = [e.item_id for e in events if isinstance(e.event, ItemLifecycleEvent)]
    assert item_ids[0] == item_ids[1] and item_ids[0].endswith(":1:t1")
    phases = [p for p in payloads(events, ProviderEvent) if p.event_type == "phase.start"]
    assert phases[0].payload["instance"] == "i-a" and harness.instance == "i-a"

    call = bus.calls[0]
    assert call["path"] == "/a2a/agents/material"
    assert call["headers"]["authorization"] == "Bearer tok-1" and call["headers"]["x-user-id"] == "user-1"
    assert call["headers"]["accept"] == "text/event-stream"
    body = call["body"]
    assert body["method"] == "SendStreamingMessage"
    message = body["params"]["message"]
    # the brief is the service's (built from formal results), not the board's
    assert message["parts"][0]["text"] == "# 应收账款分析\n\n（服务给的说明 1）"
    [(_, claim)] = bus.reports("claims")
    assert claim == {"task_id": "task-1", "member": "material", "wait_s": 20.0}
    # the remote task id is reported as soon as it appears, then again once the instance is known
    remotes = bus.reports("remote")
    assert [p for p, _ in remotes] == ["/api/calls/c-1/remote"] * 2
    assert [(b["remote_task_id"], b["instance"]) for _, b in remotes] == [("rt-1", ""), ("rt-1", "i-a")]
    [(path, commit)] = bus.reports("commit")
    assert path == "/api/calls/c-1/commit" and commit["text"] == "收到：你好。" and commit["result"] == {"metrics": [1]}
    assert commit["instance"] == "i-a" and commit["machine"] == "m1"
    assert message["metadata"] == {"session": "host-1", "team": "team-x", "member": "material", "task_id": "task-1"}
    # A2A 1.0 contextId names the graph node and attempt; RDC's audit keeps it as conversation_id (§9.7)
    assert message["contextId"] == "eb-g1a2b3c-data-material-1"

    [(task_id, summary, note)] = team.completed
    assert task_id == "task-1" and summary == "收到：你好。"
    assert note.startswith("收到：你好。") and '"metrics"' in note
    assert end.result.provider_data["completion"]["ok"] is True
    assert bus.activity == [
        {"instance_id": "i-a", "busy": True, "session_id": "sess-1", "task_title": "应收账款分析"},
        {"instance_id": "i-a", "busy": False, "session_id": "sess-1", "task_title": "应收账款分析"},
    ]
    assert list(end.result.provider_data["result"]["metrics"]) == [1]


async def test_team_context_and_chat_are_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = '<team-inbound from="team_leader" message_id="m" type="direct" time="t">\n请先熟悉一下数据\n</team-inbound>'
    plan = (
        '<team-inbound from="team_leader" message_id="m" type="direct" time="t">\n'
        "[任务开工·计划阶段] 任务 [task-1]「x」已由调度框架启动\n</team-inbound>"
    )
    async with FakeBus() as bus:
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        for text in (TEAM_CONTEXT, chat, plan, "随便说点什么"):
            events = await run_turn(harness, text)
            end = terminal(events)
            assert end.kind is TurnEventKind.FINISHED and end.result.final_output == ""
            assert end.result.provider_data["ignored"]
            assert not payloads(events, OutputEvent)
        await harness.stop()
    assert bus.calls == [] and bus.token_calls == 0 and team.signals == []


async def test_delivery_is_written_to_the_team_outputs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = tmp_path / "team-workspace" / "outputs"
    context_block = TEAM_CONTEXT.replace("</team-context>", f"- 最终产物目录: `{outputs}`\n</team-context>")
    async with FakeBus() as bus:
        bus.scripts = [run()]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        await run_turn(harness, context_block)  # announces the directory, hands over nothing
        await run_turn(harness, HANDOFF)
        await harness.stop()
    written = outputs / "task-1-material.md"
    assert written.read_text(encoding="utf-8") == "# 应收账款分析\n\n收到：你好。\n"
    [(_, summary, note)] = team.completed
    assert summary == "收到：你好。" and note.startswith(f"交付文件：`{written}`\n\n收到：你好。")


async def test_handoff_for_a_task_no_longer_ours_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        team = FakeTeam()  # the board has nothing open for this member (done, revoked, ...)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        end = terminal(await run_turn(harness, TEAM_CONTEXT + "\n" + HANDOFF))
        await harness.stop()
    assert end.result.provider_data["ignored"] == "no task of this member is open"
    assert team.signals[0].task_ids == ["task-1"] and bus.calls == []


async def test_token_is_cached_and_agent_id_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.scripts = [run(), run()]
        # The expert-bus service is down: activity reports are dropped, the turns still succeed.
        harness = make(
            bus,
            tmp_path,
            monkeypatch,
            env_extra={"EXPERT_AGENT_ID": "finance-analyst", "AGENTBUS_SERVICE_URL": "http://127.0.0.1:9"},
        )
        await harness.start(context("finance_analyst"))
        for text in ("第一件事", "第二件事"):
            assert terminal(await run_turn(harness, text)).kind is TurnEventKind.FINISHED
        await harness.stop()
    assert bus.token_calls == 1
    assert [c["path"] for c in bus.calls] == ["/a2a/agents/finance-analyst"] * 2
    assert bus.calls[0]["body"]["params"]["message"]["parts"][0]["text"] == "第一件事"  # direct mode outside a team
    assert "contextId" not in bus.calls[0]["body"]["params"]["message"]  # no graph, no node to name


async def test_stream_break_waits_for_registry_then_switches_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with FakeBus() as bus:
        first = [("frame", submitted()), start("i-a"), ("frame", status({"type": "text", "delta": "半截"})), ("break",)]
        bus.scripts = [first, run(instance="i-b", answer=("完整答案",))]
        bus.online = [["i-a", "i-b"], ["i-a", "i-b"], ["i-a!", "i-b"]]  # i-a goes offline on the third probe
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        started = time.monotonic()
        events = await run_turn(harness, HANDOFF)
        elapsed = time.monotonic() - started
        await harness.stop()

    end = terminal(events)
    assert end.kind is TurnEventKind.FINISHED and end.result.final_output == "完整答案"
    assert len(bus.calls) == 2 and bus.resolve_calls >= 3 and elapsed < 2.5
    answer = text_of(events, OutputChannel.ANSWER)
    # the broken call is queried first; only when its instance is gone is a new attempt sent
    assert answer == f"半截{QUERY_LINE}\n\n实例 i-a 离线，已切到 i-b\n\n完整答案"
    assert [b["reason"] for _, b in bus.reports("lost")] == ["instance_gone"] and bus.get_task_calls
    assert [p for p, _ in bus.reports("commit")] == ["/api/calls/c-2/commit"]
    assert end.result.provider_data["attempts"] == 2 and harness.instance == "i-b"
    # each attempt the service hands out is its own conversation in the audit
    assert [c["body"]["params"]["message"]["contextId"] for c in bus.calls] == [
        "eb-g1a2b3c-data-material-1", "eb-g1a2b3c-data-material-2"]
    waits = [p for p in payloads(events, ProviderEvent) if p.event_type == "failover.wait"]
    assert waits[0].payload == {"instance": "i-a", "code": "STREAM_LOST"}
    assert team.completed and team.completed[0][1] == "完整答案"
    assert [(a["instance_id"], a["busy"]) for a in bus.activity] == [
        ("i-a", True),
        ("i-a", False),
        ("i-b", True),
        ("i-b", False),
    ]


async def test_no_instance_answer_retries_once_without_switch_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_route = {
        "jsonrpc": "2.0",
        "id": "1",
        "error": {
            "code": -32603,
            "message": "No routable instance",
            "data": {"code": "ROUTE_NO_CANDIDATES", "retryable": False},
        },
    }
    async with FakeBus() as bus:
        bus.scripts = [[("reply", 200, no_route)], run(instance="i-b")]
        bus.online = [[], ["i-b"]]
        harness = make(bus, tmp_path, monkeypatch)
        await harness.start(context())
        events = await run_turn(harness, "查一下")
        await harness.stop()
    end = terminal(events)
    assert end.kind is TurnEventKind.FINISHED and len(bus.calls) == 2
    assert "离线" not in text_of(events, OutputChannel.ANSWER)


async def test_second_failure_fails_the_turn_and_leaves_the_task_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with FakeBus() as bus:
        bus.scripts = [[start("i-a"), ("break",)], [start("i-b"), ("break",)], run()]
        bus.online = [["i-b"]]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        end = terminal(await run_turn(harness, HANDOFF))
        await harness.stop()
    # the second instance is still online but silent: the result is unknown and nothing is resent
    assert end.kind is TurnEventKind.FAILED and end.result.error.code == "REMOTE_UNKNOWN"
    assert len(bus.calls) == 2 and team.completed == []
    assert [b["reason"] for _, b in bus.reports("lost")] == ["instance_gone", "unknown"]


async def test_unauthorized_fails_without_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    denied = {
        "jsonrpc": "2.0",
        "id": "1",
        "error": {
            "code": -32600,
            "message": "not authorized",
            "data": {"code": "CALLER_NOT_AUTHORIZED", "retryable": False},
        },
    }
    async with FakeBus() as bus:
        bus.scripts = [[("reply", 200, denied)]]
        harness = make(bus, tmp_path, monkeypatch)
        await harness.start(context())
        end = terminal(await run_turn(harness, "查一下"))
        await harness.stop()
    assert end.kind is TurnEventKind.FAILED
    assert end.result.error.code == "CALLER_NOT_AUTHORIZED" and end.result.error.category == "auth_required"
    assert len(bus.calls) == 1 and bus.resolve_calls == 0


async def test_busy_rejection_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rejected = [
        ("frame", submitted()),
        ("frame", status(state="TASK_STATE_REJECTED", text="BUSY: all slots of this instance are in use")),
    ]
    async with FakeBus() as bus:
        bus.scripts = [rejected, run(instance="i-b")]
        bus.online = [["i-a"], ["i-b"]]
        harness = make(bus, tmp_path, monkeypatch)
        await harness.start(context())
        end = terminal(await run_turn(harness, "查一下"))
        await harness.stop()
    assert end.kind is TurnEventKind.FINISHED and len(bus.calls) == 2


async def test_artifact_without_deltas_is_emitted_as_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.scripts = [
            [("frame", submitted()), start(), ("frame", artifact("整段答案")), ("frame", status(state=COMPLETED))]
        ]
        harness = make(bus, tmp_path, monkeypatch)
        await harness.start(context())
        events = await run_turn(harness, "查一下")
        await harness.stop()
    assert text_of(events, OutputChannel.ANSWER) == "整段答案"
    assert terminal(events).result.final_output == "整段答案"


async def test_abort_closes_the_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.scripts = [
            [("frame", submitted()), start(), ("frame", status({"type": "reasoning", "delta": "想"})), ("hold",)]
        ]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        receipt = await harness.send(HarnessInput(content=HANDOFF))
        events: list[Any] = []
        async for envelope in harness.turn_events(receipt.turn_id):
            events.append(envelope)
            if isinstance(envelope.event, OutputEvent):  # the expert is mid-answer: stop it
                await harness.abort()
        await asyncio.wait_for(bus.client_gone.wait(), 5)
        await harness.stop()
    end = terminal(events)
    assert end.kind is TurnEventKind.ABORTED and end.result.termination.kind.value == "user_abort"
    assert text_of(events, OutputChannel.REASONING) == "想" and team.completed == []
    assert len(bus.calls) == 1


async def test_stop_during_a_call_ends_the_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.scripts = [[("frame", submitted()), ("hold",)]]
        harness = make(bus, tmp_path, monkeypatch)
        await harness.start(context())
        receipt = await harness.send(HarnessInput(content="查一下"))
        await asyncio.wait_for(bus.held.wait(), 5)
        cursor = harness.turn_events(receipt.turn_id)
        await asyncio.wait_for(harness.stop(), 5)
        events = [e async for e in cursor]
        await asyncio.wait_for(bus.client_gone.wait(), 5)
    assert terminal(events).kind is TurnEventKind.ABORTED


async def test_autonomous_member_goes_on_to_its_next_assigned_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with FakeBus() as bus:
        bus.scripts = [run(answer=("甲",)), run(answer=("乙",))]
        team = FakeTeam(TASK)
        team.autonomous = True
        team.queue = [TeamTask(task_id="task-2", title="写摘要", content="一句话", status="in_progress", revision=0)]
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        events = await run_turn(harness, HANDOFF)
        await harness.stop()
    end = terminal(events)
    assert end.kind is TurnEventKind.FINISHED and end.result.final_output == "甲\n\n乙"
    assert [c[0] for c in team.completed] == ["task-1", "task-2"]
    assert [c["body"]["params"]["message"]["metadata"]["task_id"] for c in bus.calls] == ["task-1", "task-2"]
    tool_ids = {e.item_id for e in events if isinstance(e.event, ItemLifecycleEvent)}
    assert len(tool_ids) == 2  # each task's tool items carry their own scope
    assert [a["task_title"] for a in bus.activity] == ["应收账款分析", "应收账款分析", "写摘要", "写摘要"]


async def test_a_broken_stream_is_queried_not_resent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    done = {"id": "rt-1", "status": {"state": COMPLETED},
            "artifacts": [{"name": "answer", "parts": [{"text": "查回来的答案"}, {"data": {"type": "result", "n": 2}}]}]}
    async with FakeBus() as bus:
        bus.scripts = [[("frame", submitted()), start("i-a"), ("frame", status({"type": "text", "delta": "半"})), ("break",)]]
        bus.online = [["i-a"]]
        bus.get_tasks = [(200, {"jsonrpc": "2.0", "id": "1", "result": {"id": "rt-1", "status": {"state": "TASK_STATE_WORKING"}}}),
                         (200, {"jsonrpc": "2.0", "id": "1", "result": done})]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        events = await run_turn(harness, HANDOFF)
        await harness.stop()
    end = terminal(events)
    assert end.kind is TurnEventKind.FINISHED and end.result.final_output == "查回来的答案"
    assert len(bus.calls) == 1 and len(bus.get_task_calls) == 2
    assert bus.get_task_calls[0]["body"]["params"] == {"id": "rt-1"} and bus.get_task_calls[0]["path"] == "/a2a/agents/material"
    assert QUERY_LINE in text_of(events, OutputChannel.ANSWER)
    assert [p for p, _ in bus.reports("querying")] == ["/api/calls/c-1/querying"] and not bus.reports("lost")
    [(_, commit)] = bus.reports("commit")
    assert commit["text"] == "查回来的答案" and commit["result"] == {"n": 2}
    assert team.completed[0][1] == "查回来的答案"


async def test_a_formal_result_is_reused_without_calling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.rulings = [{"decision": "reuse", "text": "已有的底稿", "result": {"m": 1}}]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        end = terminal(await run_turn(harness, HANDOFF))
        await harness.stop()
    assert end.kind is TurnEventKind.FINISHED and end.result.final_output == "已有的底稿"
    assert bus.calls == [] and not bus.reports("commit")
    assert team.completed[0][1] == "已有的底稿" and '"m": 1' in team.completed[0][2]


async def test_a_task_off_the_graph_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.rulings = [{"decision": "reject", "reason": "not_in_graph", "message": "这项任务不在已确认的编排图上，不执行。"},
                       {"decision": "reject", "reason": "stopped", "message": "你已停止这次任务。"}]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        first = terminal(await run_turn(harness, HANDOFF))
        second = terminal(await run_turn(harness, HANDOFF))
        await harness.stop()
    assert first.kind is TurnEventKind.FAILED and first.result.error.code == "GRAPH_NOT_IN_GRAPH"
    assert "编排图" in first.result.error.message
    assert second.result.error.code == "GRAPH_STOPPED" and team.log == [("cancel", "task-1")]
    assert bus.calls == [] and team.completed == []


async def test_waiting_shows_one_line_per_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        wait = {"decision": "wait", "plan_id": "g1", "node_id": "n"}
        bus.rulings = [{**wait, "reason": "upstream"}, {**wait, "reason": "upstream"}, {**wait, "reason": "paused"}]
        bus.scripts = [run()]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        events = await run_turn(harness, HANDOFF)
        await harness.stop()
    assert terminal(events).kind is TurnEventKind.FINISHED
    assert text_of(events, OutputChannel.ANSWER) == "等上游完成\n\n已暂停，等你继续\n\n收到：你好。"
    assert len(bus.reports("claims")) == 4


async def test_a_failed_check_puts_its_branch_on_the_board_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    branch = [{"task_id": "g1-revise-writer", "title": "修订", "content": "改", "assignee": "writer",
               "depends_on": ["g1-check-numeric-checker"], "depended_by": ["g1-final-editor-in-chief"]}]
    async with FakeBus() as bus:
        bus.scripts = [run()]
        bus.commit_reply = {"ok": True, "board": branch}
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        assert terminal(await run_turn(harness, HANDOFF)).kind is TurnEventKind.FINISHED
        await harness.stop()
    assert team.log == [("add", ["g1-revise-writer"]), ("complete", "task-1")]


async def test_nothing_runs_without_the_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.control_down = True
        bus.scripts = [run()]
        team = FakeTeam(TASK)
        harness = make(bus, tmp_path, monkeypatch, team=team)
        await harness.start(context())
        end = terminal(await run_turn(harness, HANDOFF))
        await harness.stop()
    assert end.kind is TurnEventKind.FAILED and end.result.error.code == "CONTROL_UNAVAILABLE"
    assert bus.calls == [] and team.completed == []



def login_file(tmp_path: Path, bus: FakeBus, refresh: str = "rt-0") -> Path:
    path = tmp_path / "login.json"
    path.write_text(json.dumps({"token_url": bus.url + "/token", "client_id": "expert-bus-login",
                                "refresh_token": refresh, "username": "wangmin", "user_id": "u-wangmin"}))
    return path


@pytest.fixture(autouse=True)
def _fresh_logins() -> None:
    a2a._USER_LOGINS.clear()


async def test_user_login_makes_calls_for_that_person(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with FakeBus() as bus:
        bus.scripts = [run(), run()]
        login = login_file(tmp_path, bus)
        harness = make(bus, tmp_path, monkeypatch, env_extra={"AGENTBUS_USER_LOGIN": str(login)})
        await harness.start(context())
        for text in ("第一件事", "第二件事"):
            assert terminal(await run_turn(harness, text)).kind is TurnEventKind.FINISHED
        await harness.stop()
    # one refresh, reused for both calls; the user's own token and subject go to the Gateway
    assert [f["grant_type"] for f in bus.token_forms] == ["refresh_token"]
    assert bus.token_forms[0] == {"grant_type": "refresh_token", "client_id": "expert-bus-login", "refresh_token": "rt-0"}
    for call in bus.calls:
        assert call["headers"]["authorization"] == "Bearer " + fake_bus.user_jwt("u-wangmin", 1)
        assert call["headers"]["x-user-id"] == "u-wangmin"
    saved = json.loads(login.read_text())
    assert saved["refresh_token"] == "rt-1" and oct(login.stat().st_mode & 0o777) == "0o600"  # rotated, kept private


async def test_an_ended_login_fails_the_turn_instead_of_using_the_service_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with FakeBus() as bus:
        bus.scripts = [run()]
        harness = make(bus, tmp_path, monkeypatch,
                       env_extra={"AGENTBUS_USER_LOGIN": str(login_file(tmp_path, bus, refresh="dead"))})
        await harness.start(context())
        end = terminal(await run_turn(harness, "第一件事"))
        await harness.stop()
    assert end.kind is TurnEventKind.FAILED
    assert end.result.error.code == "LOGIN_EXPIRED" and end.result.error.category == "auth_required"
    assert bus.calls == [] and [f["grant_type"] for f in bus.token_forms] == ["refresh_token"]


def test_context_id_needs_plan_node_and_attempt() -> None:
    from agentbus_harness.control import context_id

    assert context_id({"plan_id": "g1a2b3c", "node_id": "check-numeric-checker", "attempt": 3}) == (
        "eb-g1a2b3c-check-numeric-checker-3")
    assert context_id({"decision": "run", "call_id": "c-1", "attempt": 1}) == ""
    assert context_id({"plan_id": "g1a2b3c", "node_id": "x"}) == ""
    assert a2a.request_body("b", {})["params"]["message"].keys() == {"messageId", "role", "parts"}

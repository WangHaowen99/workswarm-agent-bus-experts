"""openJiuwen-level check: the built wheel as a real team member against the real Gateway.

    /tmp/ojw/venv/bin/python exp/team_exp.py dist/agentbus_harness-0.1.0-py3-none-any.whl [scheduled|autonomous]

The wheel is extracted (the way WorkSwarm installs a custom agent) and found
through its ``openjiuwen.harness_providers`` entry point. The team (framework
bootstrap, leader on core's mock LLM) has one predefined external member
``demo-expert`` on ``agentbus``. An operator outside the roster adds two tasks
for it, the second depending on the first. Expected: the first input
(``<team-context>``) is ignored, each task's turn streams llm_reasoning /
tool_call / tool_result / llm_output chunks tagged with the member, both tasks
end completed by the member, and the second brief carries the first delivery.

Needs AGENTBUS_CALLER_CONFIG (defaults to demos/expert-bus/.local/bus/caller.json),
the running bus and demo-expert. Writes $TMPDIR/agentbus-exp/<mode>.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import uuid
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CORE = Path(os.environ.get("OJW_CORE", "/tmp/ojw/agent-core"))  # tests.unit_tests.fixtures.mock_llm
MEMBER = "demo-expert"
T0 = time.monotonic()
LOG: list[dict[str, Any]] = []


def log(kind: str, **kw: Any) -> None:
    rec = {"t": round(time.monotonic() - T0, 2), "kind": kind, **kw}
    LOG.append(rec)
    print(json.dumps(rec, ensure_ascii=False, default=str)[:360], flush=True)


def install_wheel(wheel: Path) -> None:
    target = Path(tempfile.mkdtemp(prefix="agentbus-site-"))
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(target)
    sys.path.append(str(target))
    import importlib

    importlib.invalidate_caches()
    from openjiuwen.harness_providers.factory import resolve_provider

    provider = resolve_provider("agentbus")
    log("provider", module=type(provider).__module__, path=str(target), card=provider.card.name)
    assert str(target) in sys.modules[type(provider).__module__].__file__


def spec(mode: str, team: str, db: str) -> dict[str, Any]:
    return {
        "team_name": team,
        "lifecycle": "temporary",
        "spawn_mode": "inprocess",
        "dispatch_mode": mode,
        # framework bootstrap needs scheduled dispatch; autonomous teams are built by the leader
        "bootstrap_mode": "framework" if mode == "scheduled" else "leader",
        "team_mode": "predefined",
        "team_display_name": "agentbus 实验",
        "leader": {"member_name": "team_leader", "display_name": "负责人", "desc": "experiment"},
        "agents": {
            "leader": {
                "model": {
                    "model_client_config": {
                        "client_provider": "OpenAI",
                        "api_base": "http://mock",
                        "api_key": "k",
                        "verify_ssl": False,
                    },
                    "model_request_config": {"model": "mock-model", "temperature": 0.0},
                },
                "tools": [],
                "max_iterations": 3,
                "language": "cn",
            }
        },
        "external_cli_agents": [{"cli_agent": "agentbus"}],
        "predefined_members": [
            {
                "role_type": "external_cli",
                "member_name": MEMBER,
                "display_name": "演示专家",
                "desc": "Agent Bus 远端专家",
                "external_cli": {"cli_agent": "agentbus"},
            }
        ],
        "transport": {"type": "inprocess"},
        "storage": {"type": "sqlite", "params": {"connection_string": db}},
    }


async def main(wheel: Path, mode: str) -> int:
    import logging

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("LOG %(name)s %(message)s"))
    logging.getLogger("agentbus_harness").addHandler(handler)
    logging.getLogger("agentbus_harness").setLevel(logging.INFO)
    sys.path.insert(0, str(CORE))
    os.environ.setdefault("AGENTBUS_CALLER_CONFIG", str(HERE.parents[2] / ".local/bus/caller.json"))
    install_wheel(wheel)
    from openjiuwen.agent_teams.context import reset_session_id, set_session_id
    from openjiuwen.agent_teams.external.client import ExternalTeamClient
    from openjiuwen.agent_teams.external.descriptor import TeamJoinDescriptor
    from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec
    from openjiuwen.core.runner import Runner
    from tests.unit_tests.fixtures.mock_llm import create_text_response, create_tool_call_response, mock_llm_context

    work = Path(tempfile.mkdtemp(prefix="agentbus-team-"))
    os.chdir(work)
    db, team, session = str(work / "team.db"), f"ab_{uuid.uuid4().hex[:6]}", f"sess_{uuid.uuid4().hex[:6]}"
    team_spec = TeamAgentSpec.model_validate(spec(mode, team, db))
    await Runner.start()
    counts: Counter = Counter()
    member_chunks: list[dict[str, Any]] = []
    leader_ready = asyncio.Event()

    with mock_llm_context(mock_memory=False) as mock_llm:
        texts = [create_text_response(f"收到（第 {i} 轮）") for i in range(1, 20)]
        if mode == "autonomous":
            # A leader-bootstrapped team exists only after build_team (twice: the first call may be the
            # model capability probe; a second build_team is refused harmlessly).
            build = json.dumps(
                {
                    "display_name": "agentbus 实验",
                    "team_desc": "实验",
                    "leader_display_name": "负责人",
                    "leader_desc": "实验",
                },
                ensure_ascii=False,
            )
            texts[:0] = [create_tool_call_response("build_team", build, tool_call_id=f"b{i}") for i in (1, 2)]
        mock_llm.set_responses(texts)

        async def consume() -> None:
            async for chunk in Runner.run_agent_team_streaming(
                agent_team=team_spec,
                inputs={"query": "开始"},
                session=session,
            ):
                ctype, src = getattr(chunk, "type", ""), getattr(chunk, "source_member", None)
                counts[f"{ctype}@{src}"] += 1
                if src == MEMBER and ctype in ("llm_reasoning", "tool_call", "tool_result", "llm_output"):
                    payload = getattr(chunk, "payload", None)
                    member_chunks.append(
                        {
                            "type": ctype,
                            "role": str(getattr(chunk, "role", "")),
                            "payload": json.dumps(payload, ensure_ascii=False, default=str)[:200],
                        }
                    )
                if ctype == "llm_output" and src in (None, "team_leader"):
                    leader_ready.set()

        consumer = asyncio.create_task(consume())
        await asyncio.wait_for(leader_ready.wait(), 30)
        operator = TeamJoinDescriptor(
            session_id=session,
            team_name=team,
            member_name="operator",
            scope="operator",
            dispatch_mode=mode,
            db_config={"db_type": "sqlite", "connection_string": db},
            transport_config={"backend": "inprocess", "team_name": team, "node_id": "operator"},
        )
        ok = False
        async with ExternalTeamClient(operator) as op:
            token = set_session_id(session)
            try:
                res = await op._require_tasks().add_graph(
                    [  # noqa: SLF001 - create_task has no assignee
                        TaskGraphSpec(title="取数", content="拉取 2025 年营收", task_id="task-a", assignee=MEMBER),
                        TaskGraphSpec(
                            title="写摘要",
                            content="根据取数结果写一句话",
                            task_id="task-b",
                            assignee=MEMBER,
                            depends_on=("task-a",),
                        ),
                    ]
                )
            finally:
                reset_session_id(token)
            log("tasks.created", ok=res.ok, reason=getattr(res, "reason", None))
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                await asyncio.sleep(0.5)
                rows = {t.task_id: t for t in await op.list_tasks()}
                if all(rows.get(i) is not None and rows[i].status == "completed" for i in ("task-a", "task-b")):
                    ok = True
                    break
            rows = {t.task_id: t for t in await op.list_tasks()}
            for task_id in ("task-a", "task-b"):
                t = rows.get(task_id)
                log(
                    "task",
                    task_id=task_id,
                    status=getattr(t, "status", None),
                    assignee=getattr(t, "assignee", None),
                    summary=getattr(t, "summary", None),
                    note=(getattr(t, "note", None) or "")[:160],
                )
            members = await op.list_members()
            log("members", members=[(m.member_name, m.status, m.role) for m in members])
        consumer.cancel()
        try:
            await consumer
        except BaseException:  # noqa: BLE001
            pass
    await Runner.stop()

    kinds = Counter(c["type"] for c in member_chunks)
    answers = "".join(json.loads(c["payload"]).get("content", "") for c in member_chunks if c["type"] == "llm_output")
    log("member.chunks", kinds=dict(kinds), roles=sorted({c["role"] for c in member_chunks}))
    log("member.answers", text=answers[:400])
    log("all.chunks", counts=dict(counts))
    checks = {
        "both_tasks_completed": ok,
        "four_chunk_kinds": all(kinds[k] for k in ("llm_reasoning", "tool_call", "tool_result", "llm_output")),
        "two_expert_turns": kinds["tool_call"] == 2,  # the team-context input made no call
        "upstream_in_second_brief": "上游交付" in answers or "取数" in answers,
    }
    log("checks", **checks)
    out = Path(tempfile.gettempdir()) / "agentbus-exp"
    out.mkdir(exist_ok=True)
    (out / f"{mode}.json").write_text(
        json.dumps(
            {"checks": checks, "log": LOG, "member_chunks": member_chunks}, ensure_ascii=False, default=str, indent=1
        ),
        encoding="utf-8",
    )
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(Path(sys.argv[1]).resolve(), sys.argv[2] if len(sys.argv) > 2 else "scheduled")))

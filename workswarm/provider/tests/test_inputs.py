"""Handoff filtering, brief building, completion text and configuration."""

from __future__ import annotations

import pytest
from openjiuwen.harness_protocol import HarnessInput

from agentbus_harness import AgentBusConfig, AgentBusProvider
from agentbus_harness.inputs import Upstream, brief, completion, input_text, parse

from test_harness import HANDOFF, TEAM_CONTEXT

EN_START = """<team-inbound from="team_leader" message_id="m" type="direct" time="t">
[Task Started] Task [t-9] "Margin check" was started by the scheduling framework and is assigned to you — begin now.

## Goal and acceptance criteria

Check gross margin.

## How to deliver

- Call `member_complete_task(...)` when done
</team-inbound>"""

ASSIGNED = """<team-event kind="task-assigned" task_id="t-3">
[任务指派] 任务 [t-3]「坏账核验」已指派给你，完整内容如下，用 claim_task(status=claimed) 开始执行。

核对坏账准备 &lt;5%
</team-event>"""

BOARD = """<team-event kind="task-board">
以下是你现在可以开始的任务（已附完整内容）：
- [t-1] [pending] 取数: 拉财报 → material (3 分钟前)
- [t-2] [pending] 汇总: 写摘要 (待领取) (1 分钟前)
</team-event>"""

REVISED = """<team-event kind="task-revised">
你正在执行的任务被修改了：
- t-4 · 资本结构 · r1 → r2
</team-event>"""


def test_scheduled_handoff_names_its_task_and_drops_delivery_section() -> None:
    signal = parse(HANDOFF, in_team=True)
    assert signal is not None and signal.kind == "start" and signal.task_ids == ["task-1"]
    assert signal.title == "应收账款分析"
    assert signal.body.startswith("## 目标与验收标准\n\n分析应收账款周转天数 & 坏账")
    assert "交付方式" not in signal.body and "member_complete_task" not in signal.body


def test_english_and_autonomous_notices() -> None:
    en = parse(EN_START, in_team=True)
    assert en is not None and (en.kind, en.task_ids, en.title) == ("start", ["t-9"], "Margin check")
    assert "How to deliver" not in en.body
    assigned = parse(ASSIGNED, in_team=True)
    assert assigned is not None and (assigned.kind, assigned.task_ids) == ("task-assigned", ["t-3"])
    assert assigned.body == "核对坏账准备 <5%"
    board = parse(BOARD, in_team=True)
    assert (
        board is not None and board.kind == "task-board" and board.task_ids[:1] == ["t-1"] and "t-2" in board.task_ids
    )
    revised = parse(REVISED, in_team=True)
    assert revised is not None and (revised.kind, revised.task_ids) == ("task-revised", ["t-4"])


def test_context_chat_and_plan_mode_hand_over_nothing() -> None:
    assert parse(TEAM_CONTEXT, in_team=True) is None
    assert (
        parse('<team-inbound from="user" message_id="m" type="direct" time="t">\n你好\n</team-inbound>', in_team=True)
        is None
    )
    assert (
        parse(
            '<team-inbound from="team_leader" message_id="m" type="direct" time="t">\n'
            "[任务开工·计划阶段] 任务 [t-1]「x」已由调度框架启动并指派给你。\n</team-inbound>",
            in_team=True,
        )
        is None
    )
    assert parse('<team-event kind="all-done">\n全部完成\n</team-event>', in_team=True) is None
    # A context block prepended to a handoff does not hide it.
    combined = parse(TEAM_CONTEXT + "\n\n" + HANDOFF, in_team=True)
    assert combined is not None and combined.task_ids == ["task-1"]


def test_plain_text_is_a_direct_request_only_outside_a_team() -> None:
    direct = parse("  帮我查一下营收  ", in_team=False)
    assert direct is not None and direct.kind == "direct" and direct.body == "帮我查一下营收"
    assert parse("帮我查一下营收", in_team=True) is None
    assert parse(TEAM_CONTEXT, in_team=False) is None


def test_input_text_joins_text_blocks() -> None:
    blocks = [{"type": "text", "text": '<team-clock now="x"/>'}, {"type": "text", "text": "hi"}]
    assert input_text(HarnessInput(content=blocks)) == '<team-clock now="x"/>\n\nhi'


def test_brief_and_completion_text() -> None:
    text = brief("取数", "拉 2025 年报", [Upstream("口径", "", "x" * 30000)])
    assert text.startswith("# 取数\n\n拉 2025 年报\n\n## 上游交付\n\n### 口径\n\n")
    assert text.endswith("…") and len(text) < 20100
    summary, note = completion("## 结论\n\n营收 " + "很" * 300, {"rows": 3})
    assert summary.startswith("营收") and len(summary) == 200 and summary.endswith("…")
    assert note.endswith('"rows": 3\n}\n```')
    assert completion("", None)[0] == "（专家未返回正文）"
    assert completion("# 只有标题", None)[0] == "只有标题"


def test_config_accepts_host_keys_and_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("EXPERT_AGENT_ID", "AGENTBUS_AGENT_ID", "AGENTBUS_SERVICE_URL", "AGENTBUS_CALLER_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENTBUS_FAILOVER_WAIT_S", "4")
    cfg = AgentBusConfig.from_mapping(
        {
            "cwd": "/w",
            "skills": (),
            "skill_conflict": "skip",
            "inherit_process_env": False,
            "cli_path": "/x",
            "system_prompt_mode": "append",
            "model": {"name": "m"},
            "env": {"AGENTBUS_CALLER_CONFIG": "/c.json", "AGENTBUS_SERVICE_URL": "http://svc:1/"},
        }
    )
    assert (cfg.caller_config, cfg.service_url, cfg.failover_wait_s) == ("/c.json", "http://svc:1", 4.0)
    assert cfg.resolve_agent_id("writer") == "writer"
    assert (
        AgentBusConfig.from_mapping({"env": {"EXPERT_AGENT_ID": "fin-insight"}}).resolve_agent_id("w") == "fin-insight"
    )
    assert (
        AgentBusConfig.from_mapping({"agent_id": "chart", "env": {"EXPERT_AGENT_ID": "x"}}).resolve_agent_id("w")
        == "chart"
    )
    with pytest.raises(ValueError, match="unknown agentbus config keys: gateway"):
        AgentBusConfig.from_mapping({"gateway": "x"})


def test_provider_ignores_model_choice() -> None:
    provider = AgentBusProvider()
    assert provider.model_config(object()) == {} and provider.card.name == "agentbus"

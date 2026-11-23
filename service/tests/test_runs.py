"""The confirmed graph and its formal results (runs.py): order, branch, reuse, query, pause, swap, approval."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from expertbus_service.catalog import Profile
from expertbus_service.events import EventBus
from expertbus_service.runs import Plans, verdict

pytestmark = pytest.mark.anyio

ROSTER = [{"station": s, "agent_id": a, "display_name": n} for s, a, n in [
    ("查数", "material", "资料专家"), ("分析", "finance-analyst", "财务分析专家"), ("分析", "risk-analyst", "风险分析专家"),
    ("图表", "chart", "图表专家"), ("写作", "writer", "写作专家"), ("核验", "numeric-checker", "数值核验员"),
    ("核验", "citation-checker", "引用核验员"), ("主编", "editor-in-chief", "主编")]]
STATION = {r["agent_id"]: r["station"] for r in ROSTER} | {"visualizer": "图表"}
GOAL = "编制工行 2025 年报的「经营分析」章节"


class FakeRegistry:
    def __init__(self) -> None:
        self.online = {a: 1 for a in STATION}

    def profile(self, agent_id: str) -> Profile:
        return Profile(agent_id=agent_id, display_name={"visualizer": "可视化专家"}.get(agent_id, agent_id),
                       avatar="Team-4", stations=[STATION.get(agent_id, "")])

    def expert(self, agent_id: str) -> dict[str, Any]:
        return {"agent_id": agent_id, "online": self.online.get(agent_id, 0)}

    def experts(self) -> list[dict[str, Any]]:
        return [{"agent_id": a, "display_name": self.profile(a).display_name, "avatar": "Team-4",
                 "stations": [st], "online": self.online.get(a, 0)} for a, st in STATION.items()]


def checked(failed: int = 0) -> dict[str, Any]:
    issues = [{"text": "营业收入同比 2.1%", "detail": "原文为 2.0%〔p.26〕"}] * failed
    return {"checks": {"numbers": {"rules": [
        {"id": "N2", "name": "同比与变化", "status": "fail" if failed else "pass", "failed": failed, "issues": issues},
        {"id": "N1", "name": "金额与单位", "status": "pass", "failed": 0, "issues": []}]}}}


@pytest.fixture
def reg() -> FakeRegistry:
    return FakeRegistry()


@pytest.fixture
def plans(tmp_path: Path, reg: FakeRegistry) -> Plans:
    return Plans(EventBus(), reg, tmp_path)


def tid(p: dict[str, Any], node: str) -> str:
    return f"{p['plan_id']}-{node}"


async def run(plans: Plans, p: dict[str, Any], node: str, text: str = "", result: dict[str, Any] | None = None):
    member = node.split("-", 1)[1]
    d = await plans.claim(tid(p, node), member, wait_s=0)
    assert d["decision"] == "run", d
    return plans.commit(d["call_id"], text or f"{node} 的交付", result, instance=f"i-{member}", machine="mac-local",
                        model="m1", elapsed_s=3.0), d


async def to_checks(plans: Plans, p: dict[str, Any]) -> None:
    for node in ("data-material", "ana-finance-analyst", "ana-risk-analyst", "chart-chart"):
        await run(plans, p, node, result={"metrics": [{"label": "营业收入", "page": 14}]} if node == "data-material" else None)
    await run(plans, p, "draft-writer", "## 经营分析\n\n营业收入 8,382.70 亿元〔p.14〕。")


async def test_nothing_runs_before_the_user_confirms(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    assert plans.propose("explore", "run-1", GOAL, ROSTER) is p
    rows = [r["key"] for r in plans.view(p["plan_id"])["rows"]]
    assert rows == ["data", "ana", "chart", "draft", "check", "revise", "recheck", "review", "final"]
    assert (await plans.claim(tid(p, "data-material"), "material", wait_s=0))["reason"] == "unconfirmed"
    with pytest.raises(Exception, match="确认开工"):
        plans.start_tasks(p["plan_id"])
    plans.confirm(p["plan_id"])
    start = plans.start_tasks(p["plan_id"])
    deps = {t["task_id"].split("-", 1)[1]: [d.split("-", 1)[1] for d in t["depends_on"]] for t in start["tasks"]}
    assert deps == {
        "data-material": [], "ana-finance-analyst": ["data-material"], "ana-risk-analyst": ["data-material"],
        "chart-chart": ["ana-finance-analyst", "ana-risk-analyst"],
        "draft-writer": ["ana-finance-analyst", "ana-risk-analyst", "chart-chart"],
        "check-numeric-checker": ["draft-writer"], "check-citation-checker": ["draft-writer"],
        "final-editor-in-chief": ["check-numeric-checker", "check-citation-checker"],
    }
    assert [s["member_name"] for s in start["spawn"]] == [r["agent_id"] for r in ROSTER]
    assert (await plans.claim("ana-finance-analyst", "finance-analyst", wait_s=0))["reason"] == "not_in_graph"
    assert (await plans.claim(tid(p, "data-material"), "writer", wait_s=0))["reason"] == "not_assignee"
    assert (await plans.claim(tid(p, "revise-writer"), "writer", wait_s=0))["reason"] == "branch_not_taken"


async def test_order_and_briefs_come_from_formal_results(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    d = await plans.claim(tid(p, "draft-writer"), "writer", wait_s=0)
    assert d["decision"] == "wait" and d["reason"] == "upstream"
    _, first = await run(plans, p, "data-material", "底稿：营业收入 8,382.70 亿元〔p.14〕", {"metrics": [{"page": 14}]})
    assert "上游交付" not in first["brief"] and GOAL in first["brief"]
    d = await plans.claim(tid(p, "ana-risk-analyst"), "risk-analyst", wait_s=0)
    assert "底稿：营业收入" in d["brief"] and '"page": 14' in d["brief"]


async def test_passing_checks_skip_the_branch_and_approval_binds_the_report(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    await to_checks(plans, p)
    d = await plans.claim(tid(p, "check-numeric-checker"), "numeric-checker", wait_s=0)
    assert "营业收入 8,382.70" in d["brief"] and "资料" not in d["brief"].split("上游交付")[1]
    out = plans.commit(d["call_id"], "结论：通过", checked(0))
    assert out["board"] == []
    assert (await plans.claim(tid(p, "final-editor-in-chief"), "editor-in-chief", wait_s=0))["reason"] == "upstream"
    await run(plans, p, "check-citation-checker", "结论：通过", checked(0))
    v = plans.view(p["plan_id"])
    assert v["taken"]["pass"] and not v["taken"]["fail"]
    assert {n["state"] for r in v["rows"] if r["cond"] for n in r["nodes"]} == {"skipped"}
    with pytest.raises(Exception):
        plans.approve(p["plan_id"])
    await run(plans, p, "final-editor-in-chief", "可发布。0 处问题。")
    v = plans.view(p["plan_id"])
    assert v["state"] == "ready" and v["report"]["open_issues"] == 0 and v["report"]["title"] == "经营分析"
    text = plans.report_text(p["plan_id"])
    assert "营业收入 8,382.70" in text and "主编定稿意见" in text and "可发布" in text
    plans.approve(p["plan_id"])
    v = plans.view(p["plan_id"])
    assert v["state"] == "delivered" and v["report"]["approved_digest"] == v["report"]["digest"]


async def test_failed_check_revises_once_then_waits_for_the_user(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    await to_checks(plans, p)
    out, _ = await run(plans, p, "check-numeric-checker", "结论：需修改（2 处）", checked(2))
    board = {b["task_id"].split("-", 1)[1]: b for b in out["board"]}
    assert set(board) == {"revise-writer", "recheck-numeric-checker", "recheck-citation-checker"}
    assert board["revise-writer"]["assignee"] == "writer"
    assert board["revise-writer"]["depended_by"] == [tid(p, "final-editor-in-chief")]
    assert [x.split("-", 1)[1] for x in board["recheck-numeric-checker"]["depends_on"]] == ["revise-writer"]
    await run(plans, p, "check-citation-checker", "结论：通过", checked(0))
    # the editor now also waits for the re-checks
    d = await plans.claim(tid(p, "final-editor-in-chief"), "editor-in-chief", wait_s=0)
    assert d["decision"] == "wait" and d["reason"] == "upstream"
    d = await plans.claim(tid(p, "revise-writer"), "writer", wait_s=0)
    assert "营业收入同比 2.1%" in d["brief"] and "营业收入 8,382.70" in d["brief"]
    plans.commit(d["call_id"], "## 经营分析\n\n营业收入同比增长 2.0%〔p.26〕。", None)
    d = await plans.claim(tid(p, "recheck-numeric-checker"), "numeric-checker", wait_s=0)
    assert "增长 2.0%" in d["brief"] and "8,382.70" not in d["brief"]
    plans.commit(d["call_id"], "结论：需修改（1 处）", checked(1))
    await run(plans, p, "recheck-citation-checker", "结论：通过", checked(0))
    v = plans.view(p["plan_id"])
    assert v["state"] == "review" and v["taken"]["refail"] and len(v["review"]["issues"]) == 1
    assert (await plans.claim(tid(p, "final-editor-in-chief"), "editor-in-chief", wait_s=0))["reason"] == "review"
    plans.decide_review(p["plan_id"], "continue")
    d = await plans.claim(tid(p, "final-editor-in-chief"), "editor-in-chief", wait_s=0)
    assert d["decision"] == "run" and "未解决的问题" in d["brief"] and "数值核验员：不通过（1 处）" in d["brief"]
    assert "增长 2.0%" in d["brief"].split("上游交付")[1]
    plans.commit(d["call_id"], "修改后发布。", None)
    v = plans.view(p["plan_id"])
    assert v["state"] == "ready" and v["report"]["open_issues"] == 1


async def test_stop_after_review_rejects_the_editor(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    await to_checks(plans, p)
    await run(plans, p, "check-numeric-checker", "", checked(1))
    await run(plans, p, "check-citation-checker", "", checked(0))
    await run(plans, p, "revise-writer")
    await run(plans, p, "recheck-numeric-checker", "", checked(1))
    await run(plans, p, "recheck-citation-checker", "", checked(0))
    plans.decide_review(p["plan_id"], "stop")
    d = await plans.claim(tid(p, "final-editor-in-chief"), "editor-in-chief", wait_s=0)
    assert d["decision"] == "reject" and d["reason"] == "stopped"


async def test_a_formal_result_is_reused_and_a_second_answer_is_not_taken(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    d1 = await plans.claim(tid(p, "data-material"), "material", wait_s=0)
    d2 = plans.lost(d1["call_id"], "not_started")  # the answer to `lost` is the next decision
    assert d2["decision"] == "run" and d2["attempt"] == 2
    plans.commit(d2["call_id"], "第二次的底稿", None)
    again = await plans.claim(tid(p, "data-material"), "material", wait_s=0)
    assert again["decision"] == "reuse" and again["text"] == "第二次的底稿"
    node = next(n for r in plans.view(p["plan_id"])["rows"] for n in r["nodes"] if n["id"] == "data-material")
    assert node["record"]["reused"] and node["record"]["attempt"] == 2


async def test_a_broken_call_is_queried_not_resent(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    d = await plans.claim(tid(p, "data-material"), "material", wait_s=0)
    plans.remote(d["call_id"], "task-77", "i-material", "mac-local")
    # the member restarts and asks again: the call that has a remote task is queried
    q = await plans.claim(tid(p, "data-material"), "material", wait_s=0)
    assert q["decision"] == "query" and q["remote_task_id"] == "task-77" and q["call_id"] == d["call_id"]
    plans.querying(d["call_id"])
    assert plans.node(p, "data-material")["state"] == "querying"
    assert plans.commit(d["call_id"], "查回来的底稿", None)["ok"]
    assert p["results"]["data-material"]["attempt"] == 1
    # still alive but silent: nothing is resent
    d = await plans.claim(tid(p, "ana-finance-analyst"), "finance-analyst", wait_s=0)
    stop = plans.lost(d["call_id"], "unknown")
    assert stop["decision"] == "stop" and plans.node(p, "ana-finance-analyst")["state"] == "unknown"
    # its instance is gone: a new attempt is safe
    d = await plans.claim(tid(p, "ana-risk-analyst"), "risk-analyst", wait_s=0)
    again = plans.lost(d["call_id"], "instance_gone")
    assert again["decision"] == "run" and again["attempt"] == 2


async def test_pause_holds_the_next_node(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    await run(plans, p, "data-material")
    plans.set_paused(p["plan_id"], True)
    d = await plans.claim(tid(p, "ana-finance-analyst"), "finance-analyst", wait_s=0)
    assert d["reason"] == "paused" and plans.node(p, "ana-finance-analyst")["state"] == "held"
    plans.set_paused(p["plan_id"], False)
    assert (await plans.claim(tid(p, "ana-finance-analyst"), "finance-analyst", wait_s=0))["decision"] == "run"


async def test_an_offline_expert_is_swapped_by_a_new_confirmation(plans: Plans, reg: FakeRegistry):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    for node in ("data-material", "ana-finance-analyst", "ana-risk-analyst"):
        await run(plans, p, node)
    reg.online["chart"] = 0
    d = await plans.claim(tid(p, "chart-chart"), "chart", wait_s=0)
    assert d["reason"] == "offline"
    node = plans.node(p, "chart-chart")
    assert node["state"] == "offline" and node["replacement"]["agent_id"] == "visualizer"
    plans.swap(p["plan_id"], "chart-chart", "visualizer")
    assert len(p["confirmations"]) == 2 and p["confirmations"][1]["reason"] == "swap chart -> visualizer"
    # the board member stays the one the leader spawned (the card anchors its avatar flight on it)
    shown = next(n for r in plans.view(p["plan_id"])["rows"] for n in r["nodes"] if n["id"] == "chart-chart")
    assert (shown["member"], shown["agent_id"]) == ("chart", "visualizer")
    d = await plans.claim(tid(p, "chart-chart"), "chart", wait_s=0)
    assert d["decision"] == "run" and d["agent_id"] == "visualizer"


async def test_plans_survive_a_restart(tmp_path: Path, plans: Plans, reg: FakeRegistry):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    await run(plans, p, "data-material", "底稿")
    reloaded = Plans(EventBus(), reg, tmp_path)
    q = await reloaded.claim(tid(p, "data-material"), "material", wait_s=0)
    assert q["decision"] == "reuse" and q["text"] == "底稿"


async def test_claim_waits_for_the_upstream_commit(plans: Plans):
    import asyncio
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    plans.confirm(p["plan_id"])
    d = await plans.claim(tid(p, "data-material"), "material", wait_s=0)
    waiting = asyncio.create_task(plans.claim(tid(p, "ana-finance-analyst"), "finance-analyst", wait_s=5))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    plans.commit(d["call_id"], "底稿", None)
    assert (await asyncio.wait_for(waiting, 2))["decision"] == "run"


@pytest.mark.parametrize("anyio_backend", ["asyncio"])
def test_a_missing_verdict_is_not_a_pass(anyio_backend):
    assert verdict(None)["passed"] is False
    assert verdict({"text": "结论：通过"})["passed"] is False
    v = verdict(checked(2))
    assert not v["passed"] and v["failed"] == 2 and v["issues"][0]["rule"] == "N2"

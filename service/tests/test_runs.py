"""The confirmed graph and its formal results (runs.py): order, branch, reuse, query, pause, swap, approval."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from expertbus_service.catalog import Profile
from expertbus_service.events import EventBus
from expertbus_service.runs import PlanError, Plans, verdict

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


# ---- step graphs (contracts §9.6) ------------------------------------------------------------------

CATALOG = {"version": "2026-11-24", "capabilities": [
    {"id": "customer.overdue@1", "name": "查逾期客户", "kind": "data", "family": "customer-data"},
    {"id": "customer.profile@1", "name": "查客户资料", "kind": "data", "family": "customer-data"},
    {"id": "analysis.finance@1", "name": "财务分析", "kind": "process"},
    {"id": "analysis.risk@1", "name": "风险分析", "kind": "process"},
    {"id": "report.write@1", "name": "写报告", "kind": "process"},
    {"id": "check.numeric@1", "name": "数值核验", "kind": "process", "check": True},
    {"id": "report.edit@1", "name": "主编定稿", "kind": "process"}]}
OVERDUE_GOAL = "列出贷款逾期的客户"
CREDIT_GOAL = "给华东精密做一份授信调查报告"


def who(agent_id: str, family: str = "", version: str = "1.0.0") -> dict[str, Any]:
    return {"agent_id": agent_id, "family": family or agent_id, "version": version,
            "display_name": f"{family or agent_id} 专家", "avatar": "Team-2"}


def step(key: str, title: str, cap: str, deps: tuple[str, ...] = (), chosen: dict[str, Any] | None = None,
         kind: str = "process", unfilled: str | None = None) -> dict[str, Any]:
    """A step as the selection record has it (§9.5)."""
    return {"key": key, "title": title, "capability": cap, "kind": kind, "depends_on": list(deps),
            "duty": f"交付{title}的结果。", "candidates": [], "chosen": chosen, "unfilled": unfilled,
            "model_reason": None, "model_overruled": False}


def overdue() -> list[dict[str, Any]]:
    return [step("overdue", "查逾期客户", "customer.overdue@1", chosen=who("customer-data"), kind="data")]


def credit(**override: dict[str, Any] | None) -> list[dict[str, Any]]:
    steps = [step("profile", "查客户资料", "customer.profile@1", chosen=who("customer-data"), kind="data"),
             step("finance", "财务分析", "analysis.finance@1", ("profile",), who("finance-analyst")),
             step("risk", "风险分析", "analysis.risk@1", ("profile",), who("risk-analyst")),
             step("write", "写报告", "report.write@1", ("finance", "risk"), who("writer")),
             # the checker runs at its second major version: the board member stays the family
             step("verify", "数值核验", "check.numeric@1", ("write",), who("numeric-checker-v2", "numeric-checker", "2.0.0"))]
    for s in steps:
        if s["key"] in override:
            s["chosen"] = override[s["key"]]
            s["unfilled"] = None if override[s["key"]] else "没有已开通的在线专家"
    return steps


@pytest.fixture
def splans(tmp_path: Path, reg: FakeRegistry) -> Plans:
    cat = tmp_path / "capabilities.json"
    cat.write_text(json.dumps(CATALOG, ensure_ascii=False), encoding="utf-8")
    for agent in ("customer-data", "numeric-checker-v2", "writer", "finance-analyst", "risk-analyst",
                  "editor-in-chief"):
        reg.online[agent] = 1
    return Plans(EventBus(), reg, tmp_path, capabilities_path=cat)


def nodes(plans: Plans, p: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {n["id"]: n for r in plans.view(p["plan_id"])["rows"] for n in r["nodes"]}


async def srun(plans: Plans, p: dict[str, Any], node: str, text: str = "", result: dict[str, Any] | None = None):
    member = plans.node(p, node)["member"]
    d = await plans.claim(tid(p, node), member, wait_s=0)
    assert d["decision"] == "run", d
    return plans.commit(d["call_id"], text or f"{node} 的交付", result), d


async def test_a_one_step_task_is_one_row_and_one_task(splans: Plans):
    p = splans.propose("explore", "run-s1", OVERDUE_GOAL, [], steps=overdue())
    v = splans.view(p["plan_id"])
    assert v["selection_id"] == "run-s1"
    assert [(r["key"], r["label"], r["cond"]) for r in v["rows"]] == [("overdue", "查逾期客户", False)]
    node = v["rows"][0]["nodes"][0]
    assert (node["id"], node["member"], node["agent_id"]) == ("overdue-customer-data", "customer-data", "customer-data")
    assert (node["step"], node["capability"], node["version"]) == ("overdue", "customer.overdue@1", "1.0.0")
    splans.confirm(p["plan_id"])
    start = splans.start_tasks(p["plan_id"])
    assert [s["member_name"] for s in start["spawn"]] == ["customer-data"]
    assert start["spawn"][0]["desc"].startswith("查逾期客户")
    assert start["tasks"] == [{"task_id": tid(p, "overdue-customer-data"), "title": "查逾期客户",
                               "assignee": "customer-data", "depends_on": [],
                               "content": "交付查逾期客户的结果。\n用户原话：列出贷款逾期的客户"}]
    out, d = await srun(splans, p, "overdue-customer-data", "## 逾期客户\n\n| 客户 | 逾期天数 |\n| 甲 | 35 |")
    assert OVERDUE_GOAL in d["brief"] and "上游交付" not in d["brief"] and out["board"] == []
    v = splans.view(p["plan_id"])
    assert v["state"] == "ready" and v["report"]["title"] == "逾期客户" and v["report"]["open_issues"] == 0
    assert "| 甲 | 35 |" in splans.report_text(p["plan_id"]) and "核验结论" not in splans.report_text(p["plan_id"])
    splans.approve(p["plan_id"])
    assert splans.view(p["plan_id"])["state"] == "delivered"


async def test_five_steps_run_in_parallel_and_the_check_revises_the_step_it_checks(splans: Plans):
    p = splans.propose("explore", "run-s5", CREDIT_GOAL, [], steps=credit())
    v = splans.view(p["plan_id"])
    assert [r["key"] for r in v["rows"]] == ["profile", "finance", "risk", "write", "verify",
                                             "revise", "recheck", "review"]
    assert [r["label"] for r in v["rows"]][:5] == ["查客户资料", "财务分析", "风险分析", "写报告", "数值核验"]
    assert [r["cond"] for r in v["rows"]] == [False] * 5 + [True] * 3
    ns = nodes(splans, p)
    assert ns["verify-numeric-checker"]["member"] == "numeric-checker"
    assert ns["verify-numeric-checker"]["agent_id"] == "numeric-checker-v2"
    assert ns["verify-numeric-checker"]["version"] == "2.0.0"
    assert ns["finance-finance-analyst"]["inputs"] == ns["risk-risk-analyst"]["inputs"] == ["profile-customer-data"]
    assert ns["write-writer"]["inputs"] == ["finance-finance-analyst", "risk-risk-analyst"]
    assert ns["revise-writer"]["inputs"] == ["verify-numeric-checker"]
    assert ns["revise-writer"]["step"] == "write" and ns["recheck-numeric-checker"]["agent_id"] == "numeric-checker-v2"
    assert ns["recheck-numeric-checker"]["inputs"] == ["revise-writer"]
    assert ns["review"]["inputs"] == ["recheck-numeric-checker"]

    splans.confirm(p["plan_id"])
    start = splans.start_tasks(p["plan_id"])
    assert [t["task_id"].split("-", 1)[1] for t in start["tasks"]] == [
        "profile-customer-data", "finance-finance-analyst", "risk-risk-analyst", "write-writer",
        "verify-numeric-checker"]
    assert [s["member_name"] for s in start["spawn"]] == ["customer-data", "finance-analyst", "risk-analyst",
                                                          "writer", "numeric-checker"]
    await srun(splans, p, "profile-customer-data", "客户资料：华东精密，2025 年营收 12.3 亿元")
    # the two analyses do not wait for each other
    fin = await splans.claim(tid(p, "finance-finance-analyst"), "finance-analyst", wait_s=0)
    risk = await splans.claim(tid(p, "risk-risk-analyst"), "risk-analyst", wait_s=0)
    assert fin["decision"] == risk["decision"] == "run" and "营收 12.3 亿元" in risk["brief"]
    assert (await splans.claim(tid(p, "write-writer"), "writer", wait_s=0))["reason"] == "upstream"
    splans.commit(fin["call_id"], "财务：营收增长 8%", None)
    splans.commit(risk["call_id"], "风险：担保充足", None)
    await srun(splans, p, "write-writer", "# 授信调查报告\n\n营收 12.4 亿元。")
    # the checker is called at the locked version, the board names its family
    d = await splans.claim(tid(p, "verify-numeric-checker"), "numeric-checker", wait_s=0)
    assert d["agent_id"] == "numeric-checker-v2" and "营收 12.4 亿元" in d["brief"] and "担保充足" not in d["brief"]
    out = splans.commit(d["call_id"], "结论：需修改（1 处）", checked(1))
    board = {b["task_id"].split("-", 1)[1]: b for b in out["board"]}
    assert set(board) == {"revise-writer", "recheck-numeric-checker"}
    assert board["revise-writer"]["assignee"] == "writer" and board["revise-writer"]["depended_by"] == []
    assert "修订「写报告」" in board["revise-writer"]["content"] and CREDIT_GOAL in board["revise-writer"]["content"]
    assert splans.view(p["plan_id"])["state"] == "running"
    d = await splans.claim(tid(p, "revise-writer"), "writer", wait_s=0)
    assert "营业收入同比 2.1%" in d["brief"] and "营收 12.4 亿元" in d["brief"]
    splans.commit(d["call_id"], "# 授信调查报告\n\n营收 12.3 亿元。", None)
    d = await splans.claim(tid(p, "recheck-numeric-checker"), "numeric-checker", wait_s=0)
    assert d["agent_id"] == "numeric-checker-v2" and "12.3 亿元" in d["brief"] and "12.4" not in d["brief"]
    splans.commit(d["call_id"], "结论：通过", checked(0))
    v = splans.view(p["plan_id"])
    assert v["state"] == "ready" and v["taken"]["fail"] and v["taken"]["repass"]
    assert nodes(splans, p)["review"]["state"] == "skipped"
    text = splans.report_text(p["plan_id"])
    assert text.startswith("# 授信调查报告") and "12.3 亿元" in text and "12.4" not in text
    assert "## 核验结论" in text and "numeric-checker 专家：通过" in text


async def test_a_step_graph_without_an_editor_is_ready_once_the_user_continues(splans: Plans):
    p = splans.propose("explore", "run-s5", CREDIT_GOAL, [], steps=credit())
    splans.confirm(p["plan_id"])
    for node in ("profile-customer-data", "finance-finance-analyst", "risk-risk-analyst", "write-writer"):
        await srun(splans, p, node)
    await srun(splans, p, "verify-numeric-checker", "", checked(2))
    await srun(splans, p, "revise-writer", "# 报告\n\n改后")
    await srun(splans, p, "recheck-numeric-checker", "", checked(1))
    assert splans.view(p["plan_id"])["state"] == "review"
    splans.decide_review(p["plan_id"], "continue")
    v = splans.view(p["plan_id"])
    assert v["state"] == "ready" and v["report"]["open_issues"] == 1
    assert "## 未解决的问题" in splans.report_text(p["plan_id"])


async def test_whoever_reads_the_check_waits_for_the_branch(splans: Plans):
    steps = [step("write", "写报告", "report.write@1", chosen=who("writer")),
             step("verify", "数值核验", "check.numeric@1", ("write",), who("numeric-checker-v2", "numeric-checker", "2.0.0")),
             step("edit", "主编定稿", "report.edit@1", ("verify",), who("editor-in-chief"))]
    p = splans.propose("explore", "run-ed", "年报经营分析", [], steps=steps)
    assert [r["key"] for r in splans.view(p["plan_id"])["rows"]] == [
        "write", "verify", "revise", "recheck", "review", "edit"]
    splans.confirm(p["plan_id"])
    await srun(splans, p, "write-writer", "## 经营分析\n\n初稿")
    out, _ = await srun(splans, p, "verify-numeric-checker", "", checked(1))
    assert {b["task_id"].split("-", 1)[1]: b["depended_by"] for b in out["board"]}["revise-writer"] == [
        tid(p, "edit-editor-in-chief")]
    d = await splans.claim(tid(p, "edit-editor-in-chief"), "editor-in-chief", wait_s=0)
    assert d["decision"] == "wait" and d["reason"] == "upstream"
    await srun(splans, p, "revise-writer", "## 经营分析\n\n改稿")
    await srun(splans, p, "recheck-numeric-checker", "", checked(1))
    assert (await splans.claim(tid(p, "edit-editor-in-chief"), "editor-in-chief", wait_s=0))["reason"] == "review"
    splans.decide_review(p["plan_id"], "continue")
    assert splans.view(p["plan_id"])["state"] == "running"
    d = await splans.claim(tid(p, "edit-editor-in-chief"), "editor-in-chief", wait_s=0)
    assert d["decision"] == "run" and "## 核验结论" in d["brief"] and "未解决的问题" in d["brief"]
    assert "改稿" in d["brief"].split("上游交付")[1] and "初稿" not in d["brief"].split("上游交付")[1]
    splans.commit(d["call_id"], "修改后发布。", None)
    text = splans.report_text(p["plan_id"])
    assert "改稿" in text and "## 主编定稿\n\n修改后发布。" in text and splans.view(p["plan_id"])["state"] == "ready"


async def test_a_vacant_step_is_shown_and_blocks_confirmation(splans: Plans):
    p = splans.propose("explore", "run-gap", CREDIT_GOAL, [], steps=credit(risk=None))
    ns = nodes(splans, p)
    gap = ns["risk"]
    assert gap["state"] == "unfilled" and gap["unfilled"] == "没有已开通的在线专家" and gap["online"] is None
    assert gap["member"] == gap["agent_id"] == "" and ns["write-writer"]["inputs"] == ["finance-finance-analyst", "risk"]
    with pytest.raises(PlanError, match="风险分析") as exc:
        splans.confirm(p["plan_id"])
    assert exc.value.status == 409 and splans.view(p["plan_id"])["state"] == "proposed"
    with pytest.raises(PlanError, match="no roster"):
        splans.propose("explore", "run-none", OVERDUE_GOAL, [], steps=[
            step("overdue", "查逾期客户", "customer.overdue@1", kind="data", unfilled="没有在线专家")])


async def test_bad_steps_do_not_make_a_graph(splans: Plans):
    cyc = [step("a", "甲", "analysis.risk@1", ("b",), who("risk-analyst")),
           step("b", "乙", "analysis.finance@1", ("a",), who("finance-analyst"))]
    with pytest.raises(PlanError, match="成环") as exc:
        splans.propose("explore", "run-x", "x", [], steps=cyc)
    assert exc.value.status == 400
    with pytest.raises(PlanError, match="reserved"):
        splans.propose("explore", "run-y", "x", [], steps=[step("review", "审", "analysis.risk@1", chosen=who("risk-analyst"))])


async def test_the_old_six_stations_ignore_the_step_fields(plans: Plans):
    p = plans.propose("explore", "run-1", GOAL, ROSTER)
    v = plans.view(p["plan_id"])
    assert v["selection_id"] is None
    node = v["rows"][0]["nodes"][0]
    assert (node["step"], node["capability"], node["version"]) == (None, None, None)


async def test_a_saved_teams_steps_preview_the_same_rows(splans: Plans):
    prev = splans.preview([], "x", steps=credit(risk=None))
    p = splans.propose("explore", "run-gap", "x", [], steps=credit(risk=None))
    assert [r["key"] for r in prev["rows"]] == [r["key"] for r in splans.view(p["plan_id"])["rows"]]
    states = {n["id"]: n["state"] for r in prev["rows"] for n in r["nodes"]}
    assert states["risk"] == "unfilled" and states["write-writer"] == "pending"


async def test_an_offline_step_expert_is_replaced_by_one_with_the_same_capability(splans: Plans, reg: FakeRegistry):
    base = reg.experts
    reg.experts = lambda: base() + [  # type: ignore[method-assign]
        {"agent_id": "fin-insight", "display_name": "财务洞察专家", "avatar": "Team-4", "stations": ["分析"],
         "online": 1, "tasks": [{"id": "analysis.finance@1"}]},
        {"agent_id": "crm-scraper", "display_name": "别家的客户资料", "avatar": "", "online": 1,
         "tasks": [{"id": "customer.profile@1"}]},
        {"agent_id": "customer-data-v2", "family": "customer-data", "display_name": "客户资料专家", "avatar": "",
         "online": 1, "tasks": [{"id": "customer.profile@1"}]}]
    reg.online["fin-insight"] = 1
    p = splans.propose("explore", "run-s5", CREDIT_GOAL, [], steps=credit())
    splans.confirm(p["plan_id"])
    reg.online["customer-data"] = 0
    assert (await splans.claim(tid(p, "profile-customer-data"), "customer-data", wait_s=0))["reason"] == "offline"
    # a data step only takes its own family
    assert splans.node(p, "profile-customer-data")["replacement"]["agent_id"] == "customer-data-v2"
    reg.online["customer-data"] = 1
    await srun(splans, p, "profile-customer-data")
    reg.online["finance-analyst"] = 0
    assert (await splans.claim(tid(p, "finance-finance-analyst"), "finance-analyst", wait_s=0))["reason"] == "offline"
    assert splans.node(p, "finance-finance-analyst")["replacement"]["agent_id"] == "fin-insight"
    splans.swap(p["plan_id"], "finance-finance-analyst", "fin-insight")
    d = await splans.claim(tid(p, "finance-finance-analyst"), "finance-analyst", wait_s=0)
    assert d["decision"] == "run" and d["agent_id"] == "fin-insight"


async def test_step_plans_survive_a_restart(tmp_path: Path, splans: Plans, reg: FakeRegistry):
    p = splans.propose("explore", "run-s5", CREDIT_GOAL, [], steps=credit())
    splans.confirm(p["plan_id"])
    await srun(splans, p, "profile-customer-data", "底稿")
    again = Plans(EventBus(), reg, tmp_path, capabilities_path=splans.capabilities_path)
    assert again.view(p["plan_id"])["rows"][0]["label"] == "查客户资料"
    assert (await again.claim(tid(p, "profile-customer-data"), "customer-data", wait_s=0))["decision"] == "reuse"

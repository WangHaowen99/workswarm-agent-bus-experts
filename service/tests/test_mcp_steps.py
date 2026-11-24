"""MCP tools in step mode (contracts §6, §9.3, §9.6): steps in, graph and tasks out, the initiator's token."""
from __future__ import annotations

import json
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette

import expertbus_service
from expertbus_service.events import EventBus
from expertbus_service.mcp_app import build_mcp, mcp_routes
from expertbus_service.plan import NEXT_STEPS, NO_ROSTER_STEPS, WAIT_CONFIRM, WAIT_UNFILLED
from expertbus_service.runs import Plans
from expertbus_service.teams import TeamStore
from test_runs import CATALOG, CREDIT_GOAL, FakeRegistry, credit

pytestmark = pytest.mark.anyio

STEPS = [{"key": "profile", "title": "查客户资料", "capability": "customer.profile@1", "duty": "客户基本信息与授信历史"},
         {"key": "finance", "title": "财务分析", "capability": "analysis.finance@1", "depends_on": ["profile"],
          "duty": "偿债能力结论"},
         {"key": "risk", "title": "风险分析", "capability": "analysis.risk@1", "depends_on": ["profile"],
          "duty": "主要风险"},
         {"key": "write", "title": "写报告", "capability": "report.write@1", "depends_on": ["finance", "risk"],
          "duty": "授信调查报告"},
         {"key": "verify", "title": "数值核验", "capability": "check.numeric@1", "depends_on": ["write"],
          "duty": "核验报告里的数字"}]


@dataclass
class FakeRun:
    run_id: str
    goal: str
    steps: list[dict[str, Any]]
    explorer: str = "built-in"
    state: str = "done"
    roster: list[dict[str, Any]] = field(default_factory=list)
    branches: list[Any] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "state": self.state, "steps": self.steps, "selection_id": self.run_id}


class FakeExplore:
    """ExploreService.start(goal, stations=None, steps=None, initiator=None, initiator_token=None) -> Run."""

    def __init__(self) -> None:
        self.runs: dict[str, FakeRun] = {}
        self.calls: list[dict[str, Any]] = []
        self.selected = credit()  # what the selection hands back for any steps

    async def start(self, goal: str, stations: list[str] | None = None, steps: list[dict[str, Any]] | None = None,
                    initiator: Any = None, initiator_token: str | None = None) -> FakeRun:
        self.calls.append({"goal": goal, "stations": stations, "steps": steps, "initiator": initiator,
                           "initiator_token": initiator_token})
        run = FakeRun(f"run-{len(self.runs) + 1}", goal, self.selected if steps else [])
        self.runs[run.run_id] = run
        return run

    async def wait(self, run_id: str) -> FakeRun:
        return self.runs[run_id]


@dataclass
class FakeCheck:
    check_id: str
    team_id: str
    goal: str
    steps: list[dict[str, Any]]
    state: str = "done"
    roster: list[dict[str, Any]] = field(default_factory=list)
    members: list[Any] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {"check_id": self.check_id, "state": self.state, "steps": self.steps}


class FakeChecks:
    def __init__(self) -> None:
        self.checks: dict[str, FakeCheck] = {}
        self.calls: list[dict[str, Any]] = []
        self.selected = credit()

    def start(self, team: dict[str, Any], goal: str = "", initiator: Any = None,
              initiator_token: str | None = None) -> FakeCheck:
        self.calls.append({"team": team["id"], "initiator": initiator, "initiator_token": initiator_token})
        check = FakeCheck(f"chk-{len(self.checks) + 1}", team["id"], goal, self.selected)
        self.checks[check.check_id] = check
        return check

    async def wait(self, check_id: str) -> FakeCheck:
        return self.checks[check_id]

    @staticmethod
    def pending_decision(check: FakeCheck) -> bool:
        return False


@pytest.fixture
def svc(tmp_path: Path) -> SimpleNamespace:
    cat = tmp_path / "capabilities.json"
    cat.write_text(json.dumps(CATALOG, ensure_ascii=False), encoding="utf-8")
    reg = FakeRegistry()
    s = SimpleNamespace(settings=SimpleNamespace(public_url="http://127.0.0.1:18500", cards_dir=tmp_path / "cards",
                                                 capabilities_path=cat),
                        explore=FakeExplore(), checks=FakeChecks(), teams=TeamStore(None),
                        plans=Plans(EventBus(), reg, tmp_path, capabilities_path=cat))

    def plan_for(source_id: str) -> dict[str, Any]:
        """Services.plan_for with the steps passed through (the agreed app.py change)."""
        src = s.explore.runs.get(source_id) or s.checks.checks[source_id]
        view = src.view()
        return s.plans.propose("explore" if source_id in s.explore.runs else "check", source_id, src.goal, src.roster,
                               steps=view.get("steps"), selection_id=view.get("selection_id"))

    s.plan_for = plan_for
    return s


@pytest.fixture
def initiator(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """expertbus_service.initiator as agreed: verify(token) -> Initiator, InitiatorError on failure."""
    seen: list[str] = []
    mod = types.ModuleType("expertbus_service.initiator")

    @dataclass
    class Initiator:
        user_id: str
        username: str
        roles: list[str]

    class InitiatorError(Exception):
        pass

    async def verify(token: str) -> Initiator:
        seen.append(token)
        if token != "good-token":
            raise InitiatorError("token expired")
        return Initiator("u-1", "wangmin", ["risk-manager"])

    mod.Initiator, mod.InitiatorError, mod.verify = Initiator, InitiatorError, verify
    monkeypatch.setitem(sys.modules, "expertbus_service.initiator", mod)
    monkeypatch.setattr(expertbus_service, "initiator", mod, raising=False)
    return seen


def body(res: Any) -> dict[str, Any]:
    return json.loads(res.content[0].text)


async def test_the_leader_splits_the_task_and_gets_one_task_per_step(svc: SimpleNamespace):
    server = build_mcp(svc)
    async with Client(server) as c:
        desc = next(t for t in (await c.list_tools()).tools if t.name == "explore_team")
        assert "只拆一步" in desc.description and "check.numeric@1 数值核验（核验）" in desc.description
        assert "宁少勿多" in desc.description
        assert "customer.overdue@1 查逾期客户（数据）" in desc.description
        assert set(desc.input_schema["properties"]) == {"goal", "steps"}
        # the step item is inline: no $ref / anyOf for the model gateway to trip on
        assert "$ref" not in json.dumps(desc.input_schema) and "anyOf" not in json.dumps(desc.input_schema)
        assert desc.input_schema["properties"]["steps"]["items"]["required"] == [
            "key", "title", "capability", "depends_on", "duty"]
        res = await c.call_tool("explore_team", {"goal": CREDIT_GOAL, "steps": STEPS})
        assert not res.is_error and res.meta["ui"]["resourceUri"] == "ui://expert-bus/explore"
        call = svc.explore.calls[-1]
        assert call["initiator"] is None and call["initiator_token"] is None  # no header, no initiator
        assert call["steps"][0] == {"key": "profile", "title": "查客户资料", "capability": "customer.profile@1",
                                    "depends_on": [], "duty": "客户基本信息与授信历史"}
        res = await c.call_tool("wait_team", {"run_id": res.structured_content["run_id"]})
        data = body(res)
        assert data["say"] == "编排图已出，确认后开工。" and data["next"] == WAIT_CONFIRM and "unfilled" not in data
        verify = next(r for r in data["roster"] if r["step"] == "verify")
        assert verify == {"station": "数值核验", "step": "verify", "capability": "check.numeric@1",
                          "agent_id": "numeric-checker-v2", "version": "2.0.0", "display_name": "numeric-checker 专家",
                          "reason": ""}
        plan_id = data["plan_id"]
        assert svc.plans.view(plan_id)["selection_id"] == "run-1"
        assert (await c.call_tool("start_plan", {"plan_id": plan_id})).is_error
        svc.plans.confirm(plan_id)
        started = body(await c.call_tool("start_plan", {"plan_id": plan_id}))
        assert started["next"] == NEXT_STEPS
        assert [s["member_name"] for s in started["spawn"]] == [
            "customer-data", "finance-analyst", "risk-analyst", "writer", "numeric-checker"]
        assert [t["title"] for t in started["tasks"]] == ["查客户资料", "财务分析", "风险分析", "写报告", "数值核验"]
        assert started["tasks"][0]["content"] == f"交付查客户资料的结果。\n用户原话：{CREDIT_GOAL}"


async def test_a_vacant_step_keeps_the_graph_from_starting(svc: SimpleNamespace):
    svc.explore.selected = credit(risk=None)
    async with Client(build_mcp(svc)) as c:
        run_id = (await c.call_tool("explore_team", {"goal": CREDIT_GOAL, "steps": STEPS})).structured_content["run_id"]
        data = body(await c.call_tool("wait_team", {"run_id": run_id}))
        assert data["plan_id"] and data["next"] == WAIT_UNFILLED
        assert data["say"] == "「风险分析」没有可用的专家，暂不能开工。"
        assert data["unfilled"] == ["风险分析：没有已开通的在线专家"] and len(data["roster"]) == 4
        svc.explore.selected = [{**s, "chosen": None, "unfilled": "没有在线专家"} for s in credit()]
        run_id = (await c.call_tool("explore_team", {"goal": CREDIT_GOAL, "steps": STEPS})).structured_content["run_id"]
        data = body(await c.call_tool("wait_team", {"run_id": run_id}))
        assert "plan_id" not in data and data["roster"] == [] and len(data["unfilled"]) == 5
        # vacant for other reasons than being offline (not granted to this person): not "start the experts"
        assert data["next"] == NO_ROSTER_STEPS and "say" not in data


@pytest.mark.parametrize("steps, error", [
    ([], "1～12 步"),
    ([{**STEPS[0], "key": f"s{i}"} for i in range(13)], "1～12 步"),
    ([{**STEPS[0], "key": "Profile"}], "不合规"),
    ([{**STEPS[0], "capability": "magic@1"}], "不在能力目录里"),
    ([{**STEPS[0], "depends_on": ["verify"]}, {**STEPS[4], "depends_on": ["profile"]}], "成环"),
])
async def test_explore_team_refuses_bad_steps(svc: SimpleNamespace, steps: list[dict[str, Any]], error: str):
    async with Client(build_mcp(svc)) as c:
        res = await c.call_tool("explore_team", {"goal": "x", "steps": steps})
    assert res.is_error and error in body(res)["error"] and svc.explore.calls == []


async def test_without_steps_the_six_stations_are_explored(svc: SimpleNamespace):
    async with Client(build_mcp(svc)) as c:
        assert not (await c.call_tool("explore_team", {"goal": "年报"})).is_error
    assert svc.explore.calls == [{"goal": "年报", "stations": None, "steps": None, "initiator": None,
                                  "initiator_token": None}]


async def test_a_saved_step_team_reports_what_changed(svc: SimpleNamespace):
    team = svc.teams.create("授信团", "授信调查", [], steps=credit())
    svc.checks.selected = credit(verify={"agent_id": "numeric-checker", "family": "numeric-checker",
                                         "version": "1.0.0", "display_name": "数值核验员", "avatar": "Team-6"})
    async with Client(build_mcp(svc)) as c:
        check_id = (await c.call_tool("check_team", {"team": "授信团", "goal": CREDIT_GOAL})).structured_content["check_id"]
        data = body(await c.call_tool("wait_check", {"check_id": check_id}))
    assert svc.checks.calls == [{"team": team["id"], "initiator": None, "initiator_token": None}]
    assert data["changes"] == [{"station": "数值核验", "step": "verify", "agent_id": "numeric-checker-v2",
                                "status": "replaced", "replacement": "numeric-checker"}]
    assert data["say"] == "全员就绪，编排图已出，确认后开工。" and data["plan_id"]


async def test_a_saved_step_team_with_no_step_filled_says_why(svc: SimpleNamespace):
    svc.teams.create("授信团", "授信调查", [], steps=credit())
    svc.checks.selected = [{**s, "chosen": None, "unfilled": "未开通：发起人的角色不能调用它"} for s in credit()]
    async with Client(build_mcp(svc)) as c:
        check_id = (await c.call_tool("check_team", {"team": "授信团"})).structured_content["check_id"]
        data = body(await c.call_tool("wait_check", {"check_id": check_id}))
    assert data["roster"] == [] and "plan_id" not in data and data["next"] == NO_ROSTER_STEPS
    assert data["unfilled"][0] == "查客户资料：未开通：发起人的角色不能调用它" and len(data["unfilled"]) == 5


def test_the_capability_table_carries_the_catalog_notes():
    from expertbus_service.mcp_app import capability_lines
    from expertbus_service.plan import load_capabilities as catalog_entries

    lines = capability_lines(catalog_entries()).splitlines()  # the platform catalog the leader reads
    assert "- report.metrics@1 查年报经营指标（数据）：上市银行年报里的经营指标，不含对公客户" in lines
    assert "- analysis.finance@1 财务分析（加工）" in lines  # no note, nothing after the kind


def http_client(app: Starlette, token: str | None) -> Client:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app), headers=headers)
    return Client(streamable_http_client("http://127.0.0.1:18500/mcp", http_client=http))


async def test_the_initiator_comes_from_the_authorization_header(svc: SimpleNamespace, initiator: list[str]):
    """Over streamable HTTP, as WorkSwarm's identity proxy calls it."""
    server = build_mcp(svc)
    app = Starlette(routes=mcp_routes(server, ["127.0.0.1:*"]))
    svc.teams.create("授信团", "授信调查", [], steps=credit())
    async with server.session_manager.run():
        async with http_client(app, "good-token") as c:
            assert not (await c.call_tool("explore_team", {"goal": CREDIT_GOAL, "steps": STEPS})).is_error
            assert not (await c.call_tool("check_team", {"team": "授信团"})).is_error
        call = svc.explore.calls[-1]
        assert call["initiator_token"] == "good-token" and call["initiator"].username == "wangmin"
        assert svc.checks.calls[-1]["initiator"].user_id == "u-1"
        async with http_client(app, "stale-token") as c:
            res = await c.call_tool("explore_team", {"goal": CREDIT_GOAL, "steps": STEPS})
            assert res.is_error and "重新登录" in body(res)["error"] and "token expired" in body(res)["error"]
            assert (await c.call_tool("check_team", {"team": "授信团"})).is_error
        assert len(svc.explore.calls) == 1 and len(svc.checks.calls) == 1
        async with http_client(app, None) as c:
            assert not (await c.call_tool("explore_team", {"goal": "年报"})).is_error
        assert svc.explore.calls[-1]["initiator"] is None and initiator == ["good-token", "good-token",
                                                                             "stale-token", "stale-token"]

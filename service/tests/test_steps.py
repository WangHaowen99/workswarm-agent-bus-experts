"""Step mode end to end through the service (contracts §9): explore, recruiter, initiator, check, acceptance."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI

from conftest import cap_card, card
from expertbus_service.app import create_app
from expertbus_service.explore import RecruiterExplorer

pytestmark = pytest.mark.anyio

STEPS = [{"key": "data", "title": "查经营指标", "capability": "report.metrics@1", "duty": "查齐指标"},
         {"key": "fin", "title": "财务分析", "capability": "analysis.finance@1", "depends_on": ["data"]},
         {"key": "risk", "title": "风险分析", "capability": "analysis.risk@1", "depends_on": ["data"]},
         {"key": "write", "title": "写报告", "capability": "report.write@1", "depends_on": ["fin", "risk"]},
         {"key": "num", "title": "数值核验", "capability": "check.numeric@1", "depends_on": ["write"]}]


def one(i: int) -> dict:
    """A single step of STEPS on its own (no dependencies)."""
    return {**STEPS[i], "depends_on": []}


SCORES = {"material": 60, "finance-analyst": 90, "fin-insight": 70, "risk-analyst": 80, "writer": 60,
          "numeric-checker": 95, "numeric-checker-v2": 75, "customer-data": 60}


def seed(rdc, services, scores=SCORES):
    rdc.add("material", cap_card("material", "资料专家", "Team-3", ["report.metrics@1"], owner="数据管理部"))
    rdc.add("customer-data", cap_card("customer-data", "客户资料专家", "Team-2",
                                      ["customer.overdue@1", "customer.profile@1"], owner="数据管理部"))
    rdc.add("finance-analyst", cap_card("finance-analyst", "财务分析专家", "Team-5", ["analysis.finance@1"]))
    rdc.add("fin-insight", cap_card("fin-insight", "财务洞察专家", "Team-4", ["analysis.finance@1"], owner="团队 B"))
    rdc.add("risk-analyst", cap_card("risk-analyst", "风险分析专家", "Team-6", ["analysis.risk@1"]))
    rdc.add("writer", cap_card("writer", "写作专家", "Team-3", ["report.write@1"]))
    rdc.add("numeric-checker", cap_card("numeric-checker", "数值核验员", "Team-6", ["check.numeric@1"], version="1.4.0"))
    rdc.add("numeric-checker-v2", cap_card("numeric-checker-v2", "数值核验员", "Team-6", ["check.numeric@1"],
                                           family="numeric-checker", version="2.0.0"))
    for a in ("material", "customer-data", "finance-analyst", "fin-insight", "risk-analyst", "writer",
              "numeric-checker", "numeric-checker-v2"):
        rdc.up(a, f"i-{a}-1")
    for a, sc in scores.items():
        services.selections.acceptance.put(a, {"score": sc, "at": "2026-11-24T00:00:00.000Z", "suite": "t"})


@pytest.fixture
def client(services):
    app = create_app(services.settings, services=services, poll=False)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:18300")


def step(run_or_view, key):
    view = run_or_view if isinstance(run_or_view, dict) else run_or_view.view()
    return next(s for s in view["steps"] if s["key"] == key)


async def test_builtin_explorer_runs_the_three_gates_per_step(services, rdc, events, client, tmp_path):
    seed(rdc, services)
    await services.registry.poll_once()
    run = await services.explore.start("工行年报解读", steps=STEPS)
    run = await services.explore.wait(run.run_id, timeout=10)
    assert run.state == "done" and run.explorer == "built-in"
    view = run.view()
    assert view["selection_id"] == run.run_id
    chosen = {s["key"]: (s["chosen"] or {}).get("agent_id") for s in view["steps"]}
    assert chosen == {"data": "material", "fin": "finance-analyst", "risk": "risk-analyst", "write": "writer",
                      "num": "numeric-checker-v2"}
    num = step(view, "num")
    assert num["chosen"] == {"agent_id": "numeric-checker-v2", "family": "numeric-checker", "version": "2.0.0",
                             "display_name": "数值核验员", "avatar": "Team-6"}
    v1 = next(c for c in num["candidates"] if c["agent_id"] == "numeric-checker")
    assert v1["decision"] == "superseded" and v1["rank"] is None  # 95 points, but an older version
    fin = step(view, "fin")
    assert [(c["agent_id"], c["rank"], c["decision"]) for c in fin["candidates"]] == [
        ("fin-insight", 2, "rejected"), ("finance-analyst", 1, "chosen")]
    assert fin["candidates"][1]["gates"] == {"granted": "unknown", "released": True, "online": True}
    assert fin["candidates"][1]["evidence"]["acceptance"]["score"] == 90
    assert fin["candidates"][1]["evidence"]["runs"] == {"calls": 0, "ok": 0, "avg_s": None, "check_pass": None}
    assert "验收 90 分对 70 分" in fin["candidates"][1]["reason"]
    assert step(view, "data")["candidates"][0]["reason"].startswith("数据类能力，由数据管理部指定")
    assert all(s["model_reason"] is None and s["model_overruled"] is False for s in view["steps"])
    roster = {r["step"]: r for r in run.roster}
    assert roster["num"] == {"station": "数值核验", "step": "num", "capability": "check.numeric@1",
                                  "version": "2.0.0", "agent_id": "numeric-checker-v2", "family": "numeric-checker",
                                  "display_name": "数值核验员", "avatar": "Team-6", "reason": roster["num"]["reason"]}

    ev = events.kinds("explore.event")
    types = [e["type"] for e in ev]
    assert types[0] == "run.start" and types[-1] == "run.done"
    assert not any(t.startswith("trial.") for t in types)
    assert types.count("station.start") == 5 and types.count("rank") == 5 and types.count("station.done") == 5
    assert types.count("evidence") == types.count("candidate") == 1 + 2 + 1 + 1 + 2
    start = next(e for e in ev if e["type"] == "station.start" and e["step"] == "fin")
    assert start["station"] == "财务分析" and start["capability"] == "analysis.finance@1"
    evd = next(e for e in ev if e["type"] == "evidence" and e["agent_id"] == "fin-insight")
    assert {"station", "step", "branch_id", "agent_id", "gates", "evidence"} <= set(evd)
    rank = next(e for e in ev if e["type"] == "rank" and e["step"] == "fin")
    assert rank["order"] == ["finance-analyst", "fin-insight"] and rank["chosen"] == "finance-analyst"
    data_dec = next(e for e in ev if e["type"] == "decision" and e["step"] == "data")
    assert "数据类能力，由数据管理部指定" in data_dec["reason"]
    done = next(e for e in ev if e["type"] == "station.done" and e["step"] == "num")
    assert done["chosen"] == ["numeric-checker-v2"] and done["station"] == "数值核验"
    # per branch: candidates and evidence come before rank, rank before decisions, then station.done
    fin_types = [e["type"] for e in ev if e.get("step") == "fin"]
    assert fin_types == ["station.start", "candidate", "candidate", "evidence", "evidence", "rank", "decision",
                         "decision", "station.done"]

    # the record is on disk, readable over HTTP, and replays to the same answer
    path = tmp_path / "state" / "selections" / f"{run.run_id}.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert rec["kind"] == "explore" and rec["catalog_version"] == "2026-11-24.1" and rec["initiator"] is None
    assert rec["require_initiator"] is False and any("unknown" in n for n in rec["notes"])
    got = (await client.get(f"/api/selections/{run.run_id}")).json()
    assert [s["key"] for s in got["steps"]] == ["data", "fin", "risk", "write", "num"]
    # cards print the catalog name of each step's capability, in the record and in both explore views
    names = ["查年报经营指标", "财务分析", "风险分析", "写报告", "数值核验"]
    assert [s["capability_name"] for s in got["steps"]] == names
    view = (await client.get(f"/api/explore/{run.run_id}")).json()
    assert [s["capability_name"] for s in view["steps"]] == [s["capability_name"] for s in view["stations"]] == names
    assert step(view, "data")["owner"] == "数据管理部" and step(view, "data")["kind"] == "data"
    assert ev[0]["steps"][0] == {"key": "data", "title": "查经营指标", "capability": "report.metrics@1",
                                 "capability_name": "查年报经营指标"}
    assert (await client.post(f"/api/selections/{run.run_id}/replay")).json() == {"same": True, "diff": []}
    assert (await client.get("/api/selections/run-nope")).status_code == 404
    # the explore view keeps the per-branch shape too
    assert (await client.get(f"/api/explore/{run.run_id}")).json()["stations"][1]["step"] == "fin"


async def test_load_does_not_move_the_ranking(services, rdc):
    seed(rdc, services, {**SCORES, "finance-analyst": 80, "fin-insight": 80})
    await services.registry.poll_once()
    services.registry.set_activity("i-fin-insight-1", True, "s", "busy")  # fully loaded
    run = await services.explore.wait((await services.explore.start("g", steps=[one(1)])).run_id, timeout=5)
    fin = step(run, "fin")
    assert fin["chosen"]["agent_id"] == "fin-insight"  # equal evidence: agent_id order, load ignored
    assert next(c for c in fin["candidates"] if c["agent_id"] == "fin-insight")["instances"]["load"] == 1.0


async def test_initiator_grants_come_from_rdc_and_the_token_is_not_stored(services, rdc, tmp_path):
    seed(rdc, services, {**SCORES, "fin-insight": 99})
    token = rdc.login("u-user-a", "user-a", ["customer-manager"],
                      {"material", "finance-analyst", "risk-analyst", "writer", "numeric-checker-v2"})
    await services.registry.poll_once()
    run = await services.explore.start("g", steps=STEPS[:2], initiator_token=token)
    run = await services.explore.wait(run.run_id, timeout=5)
    fin = step(run, "fin")
    gates = {c["agent_id"]: c["gates"]["granted"] for c in fin["candidates"]}
    assert gates == {"fin-insight": False, "finance-analyst": True}
    assert fin["chosen"]["agent_id"] == "finance-analyst"
    assert next(c for c in fin["candidates"] if c["agent_id"] == "fin-insight")["reason"].startswith(
        "没过资格：未开通")
    rec = services.selections.get(run.run_id)
    # no name in the token: the login name is what people read
    assert rec["initiator"] == {"user_id": "u-user-a", "username": "user-a", "display_name": "user-a",
                                "roles": ["customer-manager"]}
    assert not rec["notes"]
    assert sum(len(t) for t in rdc.checks) == 1 + 3  # one probe to verify, one batch per step's candidates
    assert set(rdc.operations) == {"select"}  # listed as 选人 in the bus audit
    for f in (tmp_path / "state").rglob("*"):
        if f.is_file():
            assert token not in f.read_text(encoding="utf-8")
    assert run._token is None and services.selections.active[run.run_id].token is None
    # an unknown token is refused before the run starts
    from expertbus_service.initiator import InitiatorError
    with pytest.raises(InitiatorError):
        await services.explore.start("g", steps=STEPS[:1], initiator_token="a.b.c")


async def test_the_initiator_is_shown_by_the_name_the_identity_provider_gives(services, rdc):
    from expertbus_service.initiator import person_name
    seed(rdc, services)
    token = rdc.login("u-1", "wangmin", ["customer-manager"], {"material"}, name="王敏")
    await services.registry.poll_once()
    run = await services.explore.wait((await services.explore.start("g", steps=[one(0)], initiator_token=token)).run_id,
                                      timeout=5)
    assert services.selections.get(run.run_id)["initiator"] == {"user_id": "u-1", "username": "wangmin",
                                                                "display_name": "王敏", "roles": ["customer-manager"]}
    assert person_name({"given_name": "敏", "family_name": "王"}) == "敏 王"
    assert person_name({"name": "  ", "preferred_username": "x"}) == ""


async def test_require_initiator(services, rdc):
    seed(rdc, services)
    await services.registry.poll_once()
    services.selections.require_initiator = True
    run = await services.explore.wait((await services.explore.start("g", steps=STEPS[:2])).run_id, timeout=5)
    assert run.roster == [] and all(s["chosen"] is None and s["unfilled"] for s in run.view()["steps"])
    assert "没有核验到发起人" in step(run, "fin")["unfilled"]
    rec = services.selections.get(run.run_id)
    assert rec["require_initiator"] is True and "require_initiator=true" in rec["notes"][0]
    # with a verified initiator the same platform setting lets admitted experts through
    token = rdc.login("u-1", "user-b", ["risk-manager"], {"material", "finance-analyst"})
    run = await services.explore.wait((await services.explore.start("g", steps=STEPS[:2],
                                                                    initiator_token=token)).run_id, timeout=5)
    assert [r["agent_id"] for r in run.roster] == ["material", "finance-analyst"]


async def test_unreviewed_or_untested_experts_are_never_chosen(services, rdc):
    seed(rdc, services, {k: v for k, v in SCORES.items() if k != "risk-analyst"})  # risk-analyst never tested
    rdc.add("risky", cap_card("risky", "无主专家", "Team-2", ["analysis.risk@1"], owner=""))  # review fails
    rdc.up("risky", "i-risky-1")
    services.selections.acceptance.put("risky", {"score": 100, "at": "t", "suite": "t"})
    await services.registry.poll_once()
    run = await services.explore.wait((await services.explore.start("g", steps=[one(2)])).run_id, timeout=5)
    risk = step(run, "risk")
    assert risk["chosen"] is None and "2 位候选都没过资格" in risk["unfilled"]
    why = {c["agent_id"]: c["reason"] for c in risk["candidates"]}
    assert "还没有验收成绩" in why["risk-analyst"] and "名片核对不过" in why["risky"]


async def test_experts_carry_the_platform_review(services, rdc, client):
    seed(rdc, services)
    rdc.add("chart", card("chart", "图表专家", "Team-5", [("bar", "柱状图", "图表")]))  # an old-style card
    await services.registry.poll_once()
    experts = {e["agent_id"]: e for e in (await client.get("/api/experts")).json()}
    assert experts["numeric-checker-v2"]["review"] == {"ok": True, "problems": []}
    assert experts["numeric-checker-v2"]["family"] == "numeric-checker"
    assert experts["numeric-checker-v2"]["version"] == "2.0.0"
    assert not experts["chart"]["review"]["ok"] and any("bar" in p for p in experts["chart"]["review"]["problems"])


def fake_recruiter(client: httpx.AsyncClient, overrule: str | None = None, steps_support: bool = True) -> FastAPI:
    """A recruiter that asks the service for each step's ranking and writes a reason; for ``overrule`` it
    names the runner-up instead of the rule's choice."""
    app = FastAPI()
    runs: dict[str, dict] = {}

    @app.get("/api/health")
    async def health():
        return {"ok": True, "steps": True} if steps_support else {"ok": True}

    async def work(rid: str, body: dict) -> None:
        sel = body["selection_id"]
        for st in body["steps"]:
            first = (await client.post(f"/api/selections/{sel}/steps/{st['key']}/rank", json={})).json()
            assert first["final"] is False and first["step"]["state"] == "ranked"
            order = first["order"]
            pick = order[1] if st["key"] == overrule and len(order) > 1 else first["chosen"]
            await client.post(f"/api/selections/{sel}/steps/{st['key']}/rank",
                              json={"choice": pick, "reason": f"模型理由：{pick} 最合适"})
        runs[rid]["state"] = "done"

    @app.post("/api/explore")
    async def start(body: dict):
        runs["lf-1"] = {"state": "running", "body": body}
        runs["lf-1"]["task"] = asyncio.ensure_future(work("lf-1", body))
        return {"run_id": "lf-1"}

    @app.get("/api/explore/{rid}")
    async def get(rid: str):
        await asyncio.sleep(0)
        return {"run_id": rid, "state": runs[rid]["state"]}

    return app


async def test_recruiter_writes_reasons_and_is_overruled_by_the_rule(services, rdc, client, events):
    seed(rdc, services)
    await services.registry.poll_once()
    services.explore.recruiter = RecruiterExplorer("http://lf", transport=httpx.ASGITransport(
        fake_recruiter(client, overrule="fin")), poll=0)
    run = await services.explore.start("g", steps=STEPS[:3])
    assert run.explorer == "loop-forest"
    run = await services.explore.wait(run.run_id, timeout=10)
    assert run.state == "done" and run.explorer == "loop-forest"
    fin, risk, data = step(run, "fin"), step(run, "risk"), step(run, "data")
    assert fin["chosen"]["agent_id"] == "finance-analyst"  # the rule stands
    assert fin["model_overruled"] is True and fin["model_reason"] == "模型理由：fin-insight 最合适"
    assert "验收 90 分" in next(c for c in fin["candidates"] if c["agent_id"] == "finance-analyst")["reason"]
    assert risk["model_overruled"] is False
    assert next(c for c in risk["candidates"] if c["agent_id"] == "risk-analyst")["reason"] == \
        "模型理由：risk-analyst 最合适"  # the model only writes the reason
    assert data["candidates"][0]["reason"].startswith("数据类能力，由数据管理部指定")  # data reasons stay fixed
    ev = events.kinds("explore.event")
    assert [e["type"] for e in ev].count("rank") == 3
    rank = next(e for e in ev if e["type"] == "rank" and e["step"] == "risk")
    assert rank["reason"] == "模型理由：risk-analyst 最合适"
    # after the run, the rank endpoint returns the recorded step read-only
    again = (await client.post(f"/api/selections/{run.run_id}/steps/fin/rank", json={"choice": "x"})).json()
    assert again["final"] is True and again["step"]["model_reason"] == "模型理由：fin-insight 最合适"
    assert (await client.post(f"/api/selections/{run.run_id}/steps/nope/rank", json={})).status_code == 404
    assert (await client.post(f"/api/selections/{run.run_id}/replay")).json()["same"] is True


async def test_recruiter_without_step_support_is_not_used(services, rdc, client):
    seed(rdc, services)
    await services.registry.poll_once()
    services.explore.recruiter = RecruiterExplorer("http://lf", transport=httpx.ASGITransport(
        fake_recruiter(client, steps_support=False)), poll=0)
    run = await services.explore.wait((await services.explore.start("g", steps=STEPS[:1])).run_id, timeout=5)
    assert run.explorer == "built-in" and run.roster[0]["agent_id"] == "material"


async def test_step_team_check_reselects_each_step(services, rdc, events):
    seed(rdc, services)
    await services.registry.poll_once()
    run = await services.explore.wait((await services.explore.start("年报", steps=STEPS)).run_id, timeout=10)
    team = services.save_team(run.run_id, "步骤团")
    assert [st["chosen"]["agent_id"] for st in team["steps"]] == [
        "material", "finance-analyst", "risk-analyst", "writer", "numeric-checker-v2"]
    assert team["steps"][4]["chosen"]["family"] == "numeric-checker"
    assert {s["station"] for s in team["stations"]} == {"查经营指标", "财务分析", "风险分析", "写报告", "数值核验"}
    rdc.drop("i-numeric-checker-v2-1")
    await services.registry.poll_once()
    check = await services.checks.wait(services.checks.start(team, "再来一次").check_id, timeout=10)
    status = {m.step: m.status for m in check.members}
    assert status == {"data": "ready", "fin": "ready", "risk": "ready", "write": "ready", "num": "replaced"}
    num = next(m for m in check.members if m.step == "num")
    assert num.replacement["agent_id"] == "numeric-checker" and num.replacement["family"] == "numeric-checker"
    view = check.view()
    assert view["selection_id"] == check.check_id and step(view, "num")["chosen"]["agent_id"] == "numeric-checker"
    assert services.checks.pending_decision(check)
    assert services.selections.get(check.check_id)["kind"] == "check"
    ev = events.kinds("check.event")
    types = [e["type"] for e in ev]
    assert types[0] == "check.start" and types[-1] == "check.done" and types.count("branch.start") == 5
    assert "trial.start" not in types and types.count("rank") == 5
    replaced = [e for e in ev if e["type"] == "member" and e.get("status") == "replaced"]
    assert replaced[0]["step"] == "num" and replaced[0]["replacement"]["agent_id"] == "numeric-checker"
    services.checks.apply(check.check_id, "update")
    stored = services.teams.get(team["id"])
    assert stored["steps"][4]["chosen"]["agent_id"] == "numeric-checker"
    assert next(s for s in stored["stations"] if s["station"] == "数值核验")["members"][0]["agent_id"] == "numeric-checker"


async def test_http_explore_with_steps_and_initiator(services, rdc, client):
    seed(rdc, services)
    await services.registry.poll_once()
    bad = await client.post("/api/explore", json={"goal": "g", "steps": [{"key": "x", "capability": "nope@1"}]})
    assert bad.status_code == 400 and "不在能力目录里" in bad.json()["detail"]
    r = await client.post("/api/explore", json={"goal": "g", "steps": STEPS[:1]},
                          headers={"Authorization": "Bearer a.b.c"})
    assert r.status_code == 401
    token = rdc.login("u-2", "user-a", ["customer-manager"], {"material"})
    r = await client.post("/api/explore", json={"goal": "g", "steps": STEPS[:1]},
                          headers={"Authorization": f"Bearer {token}"})
    run = await services.explore.wait(r.json()["run_id"], timeout=5)
    assert run.initiator.username == "user-a" and run.roster[0]["agent_id"] == "material"
    # without steps the old six-station flow still answers
    assert (await client.post("/api/explore", json={"goal": "g", "stations": ["图表"]})).status_code == 200


async def test_acceptance_scores_every_declared_capability(services, rdc, gateway, client, tmp_path):
    seed(rdc, services, {})
    rdc.add("all-rounder", cap_card("all-rounder", "全能专家", "Team-4", ["analysis.finance@1", "report.write@1"]))
    rdc.add("legacy", card("legacy", "旧专家", "Team-2", [("x", "x", "分析")]))
    await services.registry.poll_once()
    suite = tmp_path / "suite.json"
    suite.write_text(json.dumps({"acceptance": {
        "analysis.finance@1": [{"question": "净息差？", "expect": ["1.28", ["14个基点", "14bp"]]}],
        "report.write@1": []}}, ensure_ascii=False), encoding="utf-8")
    services.acceptance.trials_path = suite
    gateway.answers = {"finance-analyst": "1.28%，下降 14 个基点", "all-rounder": "1.28%"}
    r = await client.post("/api/acceptance/finance-analyst")
    assert r.status_code == 200
    rec = r.json()
    assert rec["score"] == 100 and rec["suite"].startswith("acceptance-") and rec["version"] == "1.0.0"
    assert rec["items"][0]["capability"] == "analysis.finance@1" and rec["items"][0]["questions"][0]["score"] == 100
    writer = (await client.post("/api/acceptance/writer")).json()
    assert writer["score"] == 60 and writer["items"][0]["note"] == "无标准答案"
    assert [a for a, _, _ in gateway.calls] == ["finance-analyst"]  # no question, no call
    both = (await client.post("/api/acceptance/all-rounder")).json()
    assert [i["score"] for i in both["items"]] == [50, 60] and both["score"] == 50  # the weakest capability
    listed = (await client.get("/api/acceptance")).json()
    assert set(listed) == {"finance-analyst", "writer", "all-rounder"}
    stored = json.loads((tmp_path / "state" / "acceptance.json").read_text(encoding="utf-8"))
    assert stored["finance-analyst"]["score"] == 100
    assert (await client.post("/api/acceptance/nobody")).status_code == 404
    assert (await client.post("/api/acceptance/legacy")).status_code == 400
    # the score is the "released" evidence of the next selection
    await services.registry.poll_once()
    run = await services.explore.wait((await services.explore.start("g", steps=[one(1)])).run_id, timeout=5)
    fin = step(run, "fin")
    assert fin["chosen"]["agent_id"] == "finance-analyst"
    assert next(c for c in fin["candidates"] if c["agent_id"] == "all-rounder")["gates"]["released"] is False


class RecordingPlans:
    """Stands in for runs.Plans to see what the service hands the graph builder."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def propose(self, *args, **kwargs):
        self.calls.append(("propose", args, kwargs))
        return {"plan_id": "gfake01"}

    def preview(self, *args, **kwargs):
        self.calls.append(("preview", args, kwargs))
        return {"rows": []}


async def test_graph_gets_the_steps_of_a_step_run_and_of_its_check(services, rdc):
    seed(rdc, services)
    await services.registry.poll_once()
    run = await services.explore.wait((await services.explore.start("年报", steps=STEPS[:2])).run_id, timeout=5)
    team = services.save_team(run.run_id, "两步团")
    assert [st["chosen"]["agent_id"] for st in team["steps"]] == ["material", "finance-analyst"]
    assert {s["station"] for s in team["stations"]} == {"查经营指标", "财务分析"}
    check = await services.checks.wait(services.checks.start(team, "再来").check_id, timeout=5)
    old = await services.explore.wait((await services.explore.start("年报", stations=["查数"])).run_id, timeout=5)
    services.plans = fake = RecordingPlans()
    services.plan_for(run.run_id)
    services.plan_for(check.check_id)
    services.plan_for(old.run_id)
    services.team_view(team)
    (_, a1, k1), (_, a2, k2), (_, a3, k3), (_, a4, k4) = fake.calls
    assert k1["selection_id"] == run.run_id and [s["key"] for s in k1["steps"]] == ["data", "fin"]
    assert k1["steps"][1]["chosen"]["agent_id"] == "finance-analyst"
    assert k2["selection_id"] == check.check_id and k2["team_id"] == team["id"] and len(k2["steps"]) == 2
    assert k3 == {}  # the six-station flow: the old call
    assert k4["steps"] == team["steps"]


def test_the_platform_suite_tells_a_full_analysis_from_a_current_year_digest():
    """service/trials.json: financial analysis has a question on the year-on-year change and one on the current
    year only, so an expert that only reads the current year (fin-insight) passes at 75, below a full one."""
    from expertbus_service.acceptance import load_suite
    from expertbus_service.config import SERVICE_ROOT
    from expertbus_service.gateway import Answer
    from expertbus_service.trials import score

    questions = load_suite(SERVICE_ROOT / "trials.json")["analysis.finance@1"]
    full = "净利息收益率 1.28%，比 2024 年下降 14 个基点；净利润 3,707.66 亿元，加权平均净资产收益率 9.45%。"
    digest = "2025 年：净利息收益率 1.28%；净利润 3,707.66 亿元；加权平均净资产收益率 9.45%。"
    mean = lambda text: round(sum(score(q, Answer(text=text))[0] for q in questions) / len(questions))  # noqa: E731
    assert len(questions) == 2 and mean(full) == 100 and mean(digest) == 75

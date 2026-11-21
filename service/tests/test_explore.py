from __future__ import annotations

import pytest

from conftest import card, seed_team_market
from expertbus_service.gateway import Answer
from expertbus_service.trials import Trial, score

pytestmark = pytest.mark.anyio

RIGHT = "2025 年净利润 3,658.6 亿元，同比增长 8.9%。"
WRONG = "净利润约 3500 亿元，同比增长 8.9%。"


def test_trial_scoring_is_deterministic():
    t = Trial("分析", "q", [["3658.6"], ["8.9%", "8.9％"]])
    assert score(t, Answer(text=RIGHT, seconds=1.2))[0] == 100
    s, note = score(t, Answer(text=WRONG))
    assert s == 50 and "3658.6" in note
    assert score(t, Answer(error="HTTP 403 not granted")) == (0, "HTTP 403 not granted")
    assert score(t, Answer(text="", state="TASK_STATE_REJECTED"))[0] == 0
    assert score(t, Answer(text="", result={"net_profit": "3658.6", "growth": "8.9%"}))[0] == 100


async def test_explore_picks_trial_winner_and_streams_events(services, rdc, gateway, events):
    seed_team_market(rdc)
    gateway.answers = {"finance-analyst": RIGHT, "fin-insight": WRONG}
    await services.registry.poll_once()
    run = await services.explore.start("工行 2025 年报解读")
    run = await services.explore.wait(run.run_id, timeout=10)
    assert run.state == "done"
    roster = {(r["station"], r["agent_id"]) for r in run.roster}
    assert roster == {("查数", "material"), ("分析", "finance-analyst"), ("分析", "risk-analyst"), ("图表", "chart"),
                      ("写作", "writer"), ("核验", "numeric-checker"), ("主编", "editor-in-chief")}
    analysis = next(b for b in run.view()["stations"] if b["station"] == "分析")
    cand = {c["agent_id"]: c for c in analysis["candidates"]}
    assert cand["finance-analyst"]["trial"]["score"] == 100 and cand["finance-analyst"]["decision"] == "chosen"
    assert cand["finance-analyst"]["online"] == 2
    assert cand["fin-insight"]["trial"]["score"] == 50 and cand["fin-insight"]["decision"] == "rejected"
    assert cand["risk-analyst"]["trial"] is None  # different seat, no trial
    chart = next(b for b in run.view()["stations"] if b["station"] == "图表")
    assert {c["agent_id"]: c["decision"] for c in chart["candidates"]} == {"chart": "chosen", "visualizer": "rejected"}
    assert "离线" in next(c for c in chart["candidates"] if c["agent_id"] == "visualizer")["reason"]
    # only the two rivals were asked, with the same question
    assert sorted(a for a, _, _ in gateway.calls) == ["fin-insight", "finance-analyst"]
    assert len({q for _, q, _ in gateway.calls}) == 1
    ev = events.kinds("explore.event")
    assert [e["seq"] for e in ev] == list(range(1, len(ev) + 1))
    types = [e["type"] for e in ev]
    assert types[0] == "run.start" and types[-1] == "run.done"
    assert types.count("station.start") == 6 and types.count("station.done") == 6
    assert types.count("trial.start") == 2 and types.count("trial.done") == 2
    first_trial = types.index("trial.start")
    assert types.index("candidate") < first_trial < types.index("run.done")
    done = [e for e in ev if e["type"] == "station.done"]
    assert next(e for e in done if e["station"] == "核验")["chosen"] == ["numeric-checker"]
    # trials mark the instance busy while they run and release it afterwards
    assert all(not i.busy for i in services.registry.instances.values())


async def test_empty_station_and_station_subset(services, rdc, gateway):
    rdc.add("chart", card("chart", "图表专家", "Team-6", [("chart", "出图", "图表")]))
    await services.registry.poll_once()
    run = await services.explore.start("只要图表", stations=["图表"])
    run = await services.explore.wait(run.run_id, timeout=5)
    assert [b["state"] for b in run.view()["stations"]] == ["empty"]
    assert run.roster == []


async def test_failed_trial_call_scores_zero(services, rdc, gateway):
    seed_team_market(rdc)
    gateway.answers = {"finance-analyst": RIGHT}  # fin-insight not granted -> 403
    await services.registry.poll_once()
    run = await services.explore.wait((await services.explore.start("x", ["分析"])).run_id, timeout=5)
    cand = {c["agent_id"]: c for c in run.view()["stations"][0]["candidates"]}
    assert cand["fin-insight"]["trial"]["score"] == 0 and "403" in cand["fin-insight"]["trial"]["note"]
    assert cand["finance-analyst"]["decision"] == "chosen"


async def test_recruiter_snapshot_is_mirrored_into_events(services, events):
    from expertbus_service.explore import RecruiterExplorer, Run, new_branches

    run = Run("run-x", "g", new_branches(["图表"]))
    emitted: list[tuple[str, dict]] = []

    def emit(t, **d):
        emitted.append((t, d))

    snap = {"state": "running", "stations": [{"station": "图表", "branch_id": "b1", "state": "scanning", "candidates": [
        {"agent_id": "chart", "display_name": "图表专家", "avatar": "Team-6", "online": 1, "total": 1, "load": 0,
         "trial": None, "decision": "pending", "reason": ""}]}], "roster": None}
    RecruiterExplorer.mirror(run, snap, emit)
    snap["stations"][0]["state"] = "done"
    snap["stations"][0]["candidates"][0].update(decision="chosen", reason="唯一在线")
    snap["roster"] = [{"station": "图表", "agent_id": "chart", "display_name": "图表专家", "reason": "唯一在线"}]
    RecruiterExplorer.mirror(run, snap, emit)
    assert [t for t, _ in emitted] == ["station.start", "candidate", "decision", "station.done"]
    assert run.roster[0]["agent_id"] == "chart"


def test_recruiter_trials_emit_start_before_done():
    from expertbus_service.explore import RecruiterExplorer, Run, new_branches

    run = Run("run-x", "g", new_branches(["分析"]))
    emitted: list[tuple[str, dict]] = []

    def emit(t, **d):
        emitted.append((t, d))

    def cand(aid, trial=None):
        return {"agent_id": aid, "display_name": aid, "avatar": "Team-3", "online": 1, "total": 1, "load": 0,
                "trial": trial, "decision": "pending", "reason": ""}

    snap = {"state": "running", "stations": [{"station": "分析", "branch_id": "b1", "state": "trial",
                                              "candidates": [cand("finance-analyst"), cand("fin-insight")]}],
            "trace": [{"branch_id": "b1", "kind": "trial", "text": "试答 finance-analyst：试答：净息差？"}]}
    RecruiterExplorer.mirror(run, snap, emit, {"分析": "试答：净息差和同比？"})
    RecruiterExplorer.mirror(run, snap, emit, {"分析": "试答：净息差和同比？"})
    starts = [d for t, d in emitted if t == "trial.start"]
    assert [d["agent_id"] for d in starts] == ["finance-analyst"] and starts[0]["question"] == "试答：净息差和同比？"
    # a result that arrives without a traced start still gets its trial.start first
    snap["stations"][0]["candidates"][1]["trial"] = {"score": 50, "note": "缺 14个基点", "instance": "i-2", "machine": "m"}
    RecruiterExplorer.mirror(run, snap, emit)
    types = [(t, d.get("agent_id")) for t, d in emitted]
    assert types.index(("trial.start", "fin-insight")) < types.index(("trial.done", "fin-insight"))
    done = next(d for t, d in emitted if t == "trial.done")
    assert done["instance"] == "i-2" and done["machine"] == "m"


async def test_seat_reexplore_sends_seat_and_exclude():
    import httpx
    from fastapi import FastAPI
    from expertbus_service.catalog import Profile
    from expertbus_service.explore import Branch, RecruiterExplorer

    app = FastAPI()
    seen: dict = {}

    @app.post("/api/explore")
    async def start(body: dict):
        seen.update(body)
        return {"run_id": "lf-seat"}

    @app.get("/api/explore/{rid}")
    async def get(rid: str):
        c = {"agent_id": "visualizer", "display_name": "可视化专家", "avatar": "Team-3", "online": 1, "total": 1,
             "load": 0, "trial": None, "decision": "chosen", "reason": "替补"}
        return {"run_id": rid, "state": "done", "stations": [{"station": "图表", "branch_id": "b1", "state": "done",
                                                              "candidates": [c]}]}

    rec = RecruiterExplorer("http://lf", transport=httpx.ASGITransport(app), poll=0)
    seat = Profile(agent_id="chart", display_name="图表专家", avatar="Team-6", category="", description="",
                   publisher="", stations=["图表"], tasks=[], digest="")
    chosen = await rec.explore_seat(Branch("图表", "r1"), lambda *a, **k: None, seat, {"writer", "material"})
    assert seen["seat"] == "chart" and seen["exclude"] == ["material", "writer"] and seen["stations"] == ["图表"]
    assert [c.agent_id for c in chosen] == ["visualizer"]


def fake_recruiter(fail: bool = False):
    from fastapi import FastAPI, HTTPException

    app = FastAPI()
    polls = {"n": 0}

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.post("/api/explore")
    async def start(body: dict):
        if fail:
            raise HTTPException(500, "boom")
        return {"run_id": "lf-1"}

    @app.get("/api/explore/{rid}")
    async def get(rid: str):
        polls["n"] += 1
        done = polls["n"] > 1
        cand = {"agent_id": "chart", "display_name": "图表专家", "avatar": "Team-6", "online": 1, "total": 1, "load": 0,
                "trial": None, "decision": "chosen" if done else "pending", "reason": "招募官选中" if done else ""}
        return {"run_id": rid, "state": "done" if done else "running",
                "stations": [{"station": "图表", "branch_id": "b1", "state": "done" if done else "scanning",
                              "candidates": [cand]}],
                "roster": [{"station": "图表", "agent_id": "chart", "display_name": "图表专家", "reason": "招募官选中"}]
                if done else None}

    return app


async def test_recruiter_is_used_when_it_answers(services, events):
    import httpx
    from expertbus_service.explore import RecruiterExplorer

    services.explore.recruiter = RecruiterExplorer("http://lf", transport=httpx.ASGITransport(fake_recruiter()), poll=0)
    run = await services.explore.wait((await services.explore.start("g", ["图表"])).run_id, timeout=5)
    assert run.explorer == "loop-forest" and run.state == "done"
    assert run.roster[0]["agent_id"] == "chart"
    types = [e["type"] for e in events.kinds("explore.event")]
    assert types == ["run.start", "station.start", "candidate", "decision", "station.done", "run.done"]


async def test_recruiter_failure_falls_back_to_builtin(services, rdc, events):
    import httpx
    from expertbus_service.explore import RecruiterExplorer

    rdc.add("chart", card("chart", "图表专家", "Team-6", [("chart", "出图", "图表")]))
    rdc.up("chart", "i-c")
    await services.registry.poll_once()
    services.explore.recruiter = RecruiterExplorer("http://lf", transport=httpx.ASGITransport(fake_recruiter(fail=True)))
    run = await services.explore.wait((await services.explore.start("g", ["图表"])).run_id, timeout=5)
    assert run.state == "done" and run.explorer == "built-in"
    assert [r["agent_id"] for r in run.roster] == ["chart"]
    assert "explorer.fallback" in [e["type"] for e in events.kinds("explore.event")]

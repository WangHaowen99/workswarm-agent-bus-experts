from __future__ import annotations

import json

import pytest

from conftest import seed_team_market

pytestmark = pytest.mark.anyio


async def saved_team(services, rdc, gateway):
    seed_team_market(rdc)
    gateway.answers = {"finance-analyst": "3658.6 亿元，8.9%", "fin-insight": "不知道"}
    await services.registry.poll_once()
    run = await services.explore.wait((await services.explore.start("年报")).run_id, timeout=10)
    return services.save_team(run.run_id, "年报解读团")


async def test_check_all_ready(services, rdc, gateway, events):
    team = await saved_team(services, rdc, gateway)
    assert events.kinds("team.saved")[0]["team"]["id"] == team["id"]
    assert all(m["card_digest"].startswith("sha256:") for s in team["stations"] for m in s["members"])
    check = await services.checks.wait(services.checks.start(team).check_id, timeout=5)
    assert {m.status for m in check.members} == {"ready"}
    assert [r["agent_id"] for r in check.roster][:2] == ["material", "finance-analyst"]
    assert not services.checks.pending_decision(check)


async def test_offline_chart_is_replaced_by_visualizer_and_update_rewrites_team(services, rdc, gateway, events):
    team = await saved_team(services, rdc, gateway)
    rdc.drop("i-chart-1")
    rdc.up("visualizer", "i-visualizer-1", machine="gpu-1")
    changed = json.loads(rdc.cards["writer"])
    changed["description"] = "改过的职责"
    rdc.cards["writer"] = json.dumps(changed, ensure_ascii=False)
    await services.registry.poll_once()
    check = await services.checks.wait(services.checks.start(team).check_id, timeout=5)
    status = {m.agent_id: m.status for m in check.members}
    assert status["chart"] == "replaced" and status["writer"] == "changed" and status["material"] == "ready"
    chart = next(m for m in check.members if m.agent_id == "chart")
    assert chart.replacement["agent_id"] == "visualizer" and chart.replacement["machine"] == "gpu-1"
    assert ("图表", "visualizer") in {(r["station"], r["agent_id"]) for r in check.roster}
    assert "chart" not in {r["agent_id"] for r in check.roster}
    assert services.checks.pending_decision(check)
    view = check.view()
    assert view["branches"][0]["station"] == "图表"
    assert {s["station"] for s in view["stations"]} >= {"查数", "图表"}
    ev = [e["type"] for e in events.kinds("check.event")]
    assert ev[0] == "check.start" and "branch.start" in ev and ev[-1] == "check.done"

    out = services.checks.apply(check.check_id, "update")
    assert out["ok"] and out["mode"] == "update"
    stored = services.teams.get(team["id"])
    chart_station = next(s for s in stored["stations"] if s["station"] == "图表")
    assert [m["agent_id"] for m in chart_station["members"]] == ["visualizer"]
    writer = next(m for s in stored["stations"] for m in s["members"] if m["agent_id"] == "writer")
    assert writer["card_digest"] == services.registry.profile("writer").digest
    assert events.kinds("team.saved")[-1]["team"]["id"] == team["id"]
    # a second check of the updated team is clean again
    again = await services.checks.wait(services.checks.start(stored).check_id, timeout=5)
    assert {m.status for m in again.members} == {"ready"}


async def test_apply_once_leaves_team_untouched(services, rdc, gateway):
    team = await saved_team(services, rdc, gateway)
    before = json.dumps(services.teams.get(team["id"]), sort_keys=True)
    rdc.drop("i-chart-1")
    rdc.up("visualizer", "i-visualizer-1")
    await services.registry.poll_once()
    check = await services.checks.wait(services.checks.start(team).check_id, timeout=5)
    services.checks.apply(check.check_id, "once")
    assert json.dumps(services.teams.get(team["id"]), sort_keys=True) == before
    assert check.view()["applied"] == "once"


async def test_offline_without_substitute_stays_offline(services, rdc, gateway):
    team = await saved_team(services, rdc, gateway)
    rdc.drop("i-editor-in-chief-1")
    await services.registry.poll_once()
    check = await services.checks.wait(services.checks.start(team).check_id, timeout=5)
    m = next(m for m in check.members if m.agent_id == "editor-in-chief")
    assert m.status == "offline" and m.replacement is None
    assert "editor-in-chief" not in {r["agent_id"] for r in check.roster}


async def test_teams_persist(services, rdc, gateway, tmp_path):
    team = await saved_team(services, rdc, gateway)
    from expertbus_service.teams import TeamStore
    again = TeamStore(tmp_path / "state" / "teams.json")
    assert again.get("年报解读团")["id"] == team["id"]
    assert again.get(team["id"])["source"] == "loop-forest"


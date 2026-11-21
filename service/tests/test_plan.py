import pytest

from expertbus_service.catalog import parse_card
from expertbus_service.plan import build_plan

ROSTER = [{"station": s, "agent_id": a, "display_name": n} for s, a, n in [
    ("查数", "material", "资料专家"), ("分析", "finance-analyst", "财务分析专家"), ("分析", "risk-analyst", "风险分析专家"),
    ("图表", "visualizer", "可视化专家"), ("写作", "writer", "写作专家"), ("核验", "numeric-checker", "数值核验员"),
    ("核验", "citation-checker", "引用核验员"), ("主编", "editor-in-chief", "主编")]]


def test_plan_is_the_six_station_pipeline():
    plan = build_plan(ROSTER, "编制工行 2025 年报的「经营分析」章节", {"material": parse_card("material", None)})
    deps = {t["task_id"]: t["depends_on"] for t in plan["tasks"]}
    assert deps == {
        "data-material": [],
        "ana-finance-analyst": ["data-material"], "ana-risk-analyst": ["data-material"],
        "chart-visualizer": ["ana-finance-analyst", "ana-risk-analyst"],
        "draft-writer": ["ana-finance-analyst", "ana-risk-analyst", "chart-visualizer"],
        "check-numeric-checker": ["draft-writer"], "check-citation-checker": ["draft-writer"],
        "final-editor-in-chief": ["check-numeric-checker", "check-citation-checker"],
    }
    assert all(t["assignee"] == t["task_id"].split("-", 1)[1] for t in plan["tasks"])
    assert plan["tasks"][1]["title"] == "分析：盈利能力与净息差" and "经营分析" in plan["tasks"][0]["content"]
    assert [s["member_name"] for s in plan["spawn"]] == [r["agent_id"] for r in ROSTER]
    assert {s["cli_agent"] for s in plan["spawn"]} == {"agentbus"}


@pytest.mark.anyio
async def test_saved_teams_are_named_in_the_tool_descriptions():
    from expertbus_service.app import build_services
    from expertbus_service.config import Settings
    from expertbus_service.mcp_app import build_mcp

    s = build_services(Settings(caller={}, state_dir=None), use_recruiter=False)
    server = build_mcp(s)

    async def desc(name: str) -> str:
        return next(t.description for t in await server.list_tools() if t.name == name)

    assert "还没有保存的专家团" in await desc("check_team")
    team = s.teams.create("年报经营分析团", "银行年报经营分析章节", [])
    assert f"eb-{team['id']}" in await desc("check_team") and "第一个工具调用就是本工具" in await desc("check_team")
    assert "只有没有合适的已保存专家团时才调用" in await desc("explore_team")
    assert s.teams.get(f"eb-{team['id']}") is team
    s.teams.delete(team["id"])
    assert "还没有保存的专家团" in await desc("check_team")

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

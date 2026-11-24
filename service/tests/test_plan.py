import pytest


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


# ---- steps (contracts §9.6) ------------------------------------------------------------------------

from expertbus_service.plan import check_steps, order_steps  # noqa: E402
from expertbus_service.teams import TeamStore  # noqa: E402

CAPS = [{"id": "customer.profile@1", "kind": "data"}, {"id": "analysis.finance@1", "kind": "process"},
        {"id": "analysis.risk@1", "kind": "process"}, {"id": "report.write@1", "kind": "process"},
        {"id": "check.numeric@1", "kind": "process", "check": True}]


def st(key, cap="analysis.finance@1", deps=None, duty="交付结论", title="步骤"):
    return {"key": key, "title": title, "capability": cap, "depends_on": [] if deps is None else deps, "duty": duty}


def test_steps_are_normalized_and_ordered():
    steps = check_steps([st("write", "report.write@1", ["fin", "risk", "fin"]), st("fin", deps=["data"]),
                         st("risk", "analysis.risk@1", ["data"]), st("data", "customer.profile@1", duty=" 客户资料 ")],
                        CAPS)
    assert steps[0]["depends_on"] == ["fin", "risk"] and steps[3]["duty"] == "客户资料"
    assert check_steps([st("data", "customer.profile@1"), st("fin", deps="data")], CAPS)[1]["depends_on"] == ["data"]
    assert [s["key"] for s in order_steps(steps)] == ["data", "fin", "risk", "write"]


@pytest.mark.parametrize("steps, error", [
    ([], "1～12 步"),
    ([st(f"s{i}") for i in range(13)], "1～12 步"),
    ([st("Fin")], "不合规"),
    ([st("1a")], "不合规"),
    ([st("a_b")], "不合规"),
    ([st("a" * 25)], "不合规"),
    ([st("review")], "保留字"),
    ([st("a"), st("a")], "重复"),
    ([st("a", duty="")], "缺 duty"),
    ([st("a", cap="analysis.magic@1")], "不在能力目录里"),
    ([st("a", deps=["b"])], "不存在"),
    ([st("a", deps=["a"])], "依赖自己"),
    ([st("a", deps={"b": 1})], "key 的列表"),
    (["a"], "每一项是一个对象"),
    ([st("a", deps=["b"]), st("b", deps=["c"]), st("c", deps=["a"])], "成环"),
])
def test_bad_steps_say_what_to_fix(steps, error):
    with pytest.raises(ValueError, match=error):
        check_steps(steps, CAPS)


def test_without_a_catalog_there_are_no_steps():
    with pytest.raises(ValueError, match="能力目录读不到"):
        check_steps([st("a")], [])


def test_a_saved_team_keeps_its_steps_without_the_candidates():
    store = TeamStore(None)
    chosen = {"agent_id": "numeric-checker-v2", "family": "numeric-checker", "version": "2.0.0",
              "display_name": "数值核验员", "avatar": "Team-6"}
    team = store.create("授信团", "授信调查", [], steps=[
        {**st("verify", "check.numeric@1"), "kind": "process", "chosen": chosen,
         "candidates": [{"agent_id": "numeric-checker", "evidence": {}}], "model_reason": "x"},
        {**st("risk", "analysis.risk@1"), "kind": "process", "chosen": None, "unfilled": "没有在线专家"}])
    assert team["steps"] == [
        {"key": "verify", "title": "步骤", "capability": "check.numeric@1", "kind": "process", "depends_on": [],
         "duty": "交付结论", "chosen": chosen},
        {"key": "risk", "title": "步骤", "capability": "analysis.risk@1", "kind": "process", "depends_on": [],
         "duty": "交付结论", "chosen": None}]
    assert "steps" not in store.create("年报团", "", [])

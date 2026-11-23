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

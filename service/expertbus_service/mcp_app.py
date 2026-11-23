"""MCP tools for the team leader (contracts §6), served at /mcp (streamable HTTP).

Tools that open a card carry `_meta.ui.resourceUri`; the cards are MCP Apps
(`text/html;profile=mcp-app`) read from service/cards/ on every resources/read,
so a rebuilt card is picked up without a restart. Card buttons call save_team /
apply_check, which are visible to both the model and the app.
"""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mcp.server.apps import APP_MIME_TYPE, Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.resources import Resource
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, TextContent, ToolAnnotations

from .plan import NEXT, WAIT_CONFIRM
from .runs import PlanError

if TYPE_CHECKING:
    from .app import Services

EXPLORE_URI = "ui://expert-bus/explore"
READINESS_URI = "ui://expert-bus/readiness"
BUTTON = {"ui": {"visibility": ["model", "app"]}}
EXPLORE_DESC = ("首次组队：为用户的任务在 Agent Bus 上按六个工位（查数→分析→图表→写作→核验→主编）探索在线专家，"
                "同一工位有竞争者时试答择优。专家自带数据和工具（如工商银行 2025 年度报告全文与逐页索引），不用先自己查资料。"
                "立即返回 run_id，探索过程以卡片实时显示在对话里；接着调用 wait_team 拿到名单和派工方案。")
CHECK_DESC = ("用已保存的专家团组队：检查这个专家团（team 填团 id、eb-<团 id> 或团名）是否就绪，逐个成员核对在线实例与能力卡片，"
              "离线的工位局部重探找替补。goal 填用户的任务原话。立即返回 check_id，过程以卡片显示；接着调用 wait_check 拿到名单和派工方案。")

PLACEHOLDER = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font:13px -apple-system,"PingFang SC",sans-serif;color:#52525b;margin:16px}}</style></head>
<body><div id="s">{title}：卡片尚未构建（service/cards/{file}）。</div>
<script>
const base = document.querySelector('meta[name="expert-bus-base"]')?.content || '';
window.addEventListener('message', (e) => {{
  const r = e.data && e.data.params && e.data.params.structuredContent;
  const id = r && (r.run_id || r.check_id);
  if (id) document.getElementById('s').textContent = '{title}：' + id + '（' + base + '）';
}});
</script></body></html>"""


GRAPH_MARK = "<!--graph-part-->"


class CardResource(Resource):
    """A ui:// card read from disk on every request; a placeholder while it is not built yet.

    Both cards end in the confirmed graph: the graph-part marker is replaced by graph.part.html."""

    path: Path
    base_url: str
    title: str

    async def read(self) -> str:
        if self.path.exists():
            doc = self.path.read_text(encoding="utf-8")
        else:
            doc = PLACEHOLDER.format(title=html.escape(self.title), file=self.path.name)
        if GRAPH_MARK in doc:
            part = self.path.with_name("graph.part.html")
            doc = doc.replace(GRAPH_MARK, part.read_text(encoding="utf-8") if part.exists() else "", 1)
        meta = f'<meta name="expert-bus-base" content="{html.escape(self.base_url)}">'
        if '<meta name="expert-bus-base"' not in doc:
            doc = doc.replace("<head>", "<head>" + meta, 1) if "<head>" in doc else meta + doc
        return doc


def _result(data: dict[str, Any], structured: dict[str, Any] | None = None, card: str | None = None,
            error: bool = False) -> CallToolResult:
    res = CallToolResult(content=[TextContent(text=json.dumps(data, ensure_ascii=False))],
                         structured_content=structured if structured is not None else data, is_error=error)
    if card:
        res.meta = {"ui": {"resourceUri": card}}
    return res


def _fail(message: str) -> CallToolResult:
    return _result({"error": message}, error=True)


def build_mcp(s: "Services") -> MCPServer:
    origin = s.settings.public_url.rstrip("/")
    apps = Apps()
    csp_meta = {"ui": {"csp": {"connectDomains": [origin], "resourceDomains": [origin]}}}
    for uri, file, title in ((EXPLORE_URI, "explore.html", "组队探索"), (READINESS_URI, "readiness.html", "就绪检查")):
        apps.add_resource(CardResource(uri=uri, name=uri.rsplit("/", 1)[-1], title=title, mime_type=APP_MIME_TYPE,
                                       meta=csp_meta, path=s.settings.cards_dir / file, base_url=origin))

    @apps.tool(resource_uri=EXPLORE_URI, name="explore_team", description=EXPLORE_DESC)
    async def explore_team(goal: str, stations: list[str] | None = None) -> CallToolResult:
        run = await s.explore.start(goal, stations)
        return _result({"run_id": run.run_id, "explorer": run.explorer,
                        "next": "探索过程已作为卡片显示，不要复述候选。调用 wait_team(run_id) 等待名单。"},
                       structured={"run_id": run.run_id}, card=EXPLORE_URI)

    async def wait_team(run_id: str) -> CallToolResult:
        if run_id not in s.explore.runs:
            return _fail(f"unknown run {run_id}")
        run = await s.explore.wait(run_id)
        roster = [{k: r[k] for k in ("station", "agent_id", "display_name", "reason")} for r in run.roster or []]
        empty = [b.station for b in run.branches if b.state == "empty"]
        data: dict[str, Any] = {"run_id": run_id, "state": run.state, "roster": roster}
        if empty:
            data["unfilled"] = empty
        if not roster:
            data["next"] = "没有在线专家可用：先在专家管理页启动专家，再重新 explore_team。"
        else:
            data["plan_id"] = s.plan_for(run_id)["plan_id"]
            data["say"] = "编排图已出，确认后开工。"
            data["next"] = WAIT_CONFIRM
        return _result(data, structured={"run_id": run_id, "state": run.state, "roster": roster,
                                         "plan_id": data.get("plan_id")})

    async def save_team(run_id: str, name: str, description: str = "") -> CallToolResult:
        try:
            team = s.save_team(run_id, name, description)
        except (KeyError, ValueError) as exc:
            return _fail(str(exc))
        return _result({"team_id": team["id"]})

    @apps.tool(resource_uri=READINESS_URI, name="check_team", description=CHECK_DESC)
    async def check_team(team: str, goal: str = "") -> CallToolResult:
        found = s.teams.get(team)
        if found is None:
            names = "、".join(t["name"] for t in s.teams.list()[:10]) or "（还没有保存的专家团）"
            return _fail(f"找不到专家团 {team}；已有：{names}")
        check = s.checks.start(found, goal)
        return _result({"check_id": check.check_id, "team_id": found["id"],
                        "next": "就绪检查以卡片显示。调用 wait_check(check_id) 拿到本次名单。"},
                       structured={"check_id": check.check_id}, card=READINESS_URI)

    async def wait_check(check_id: str) -> CallToolResult:
        if check_id not in s.checks.checks:
            return _fail(f"unknown check {check_id}")
        check = await s.checks.wait(check_id)
        roster = [{k: r[k] for k in ("station", "agent_id", "display_name", "reason")} for r in check.roster or []]
        changes = [{"station": m.station, "agent_id": m.agent_id, "status": m.status,
                    "replacement": (m.replacement or {}).get("agent_id")}
                   for m in check.members if m.status != "ready"]
        data: dict[str, Any] = {"check_id": check_id, "state": check.state, "roster": roster, "changes": changes}
        if roster:
            data["plan_id"] = s.plan_for(check_id)["plan_id"]
            data["say"] = "全员就绪，编排图已出，确认后开工。"
            data["next"] = WAIT_CONFIRM
            if s.checks.pending_decision(check):
                data["next"] += "有成员被替补：本次按 roster 组队，是否写回专家团由用户在卡片上选，不用你处理。"
        return _result(data, structured={"check_id": check_id, "state": check.state, "roster": roster,
                                         "plan_id": data.get("plan_id")})

    async def start_plan(plan_id: str) -> CallToolResult:
        try:
            data = s.plans.start_tasks(plan_id)
        except PlanError as exc:
            return _fail(str(exc))
        data["say"] = f"已确认开工，{len(data['spawn'])} 位专家按编排图推进。"
        data["next"] = NEXT
        return _result(data, structured={"plan_id": plan_id, "tasks": len(data["tasks"])})

    async def apply_check(check_id: str, mode: str) -> CallToolResult:
        try:
            out = s.checks.apply(check_id, mode)
        except KeyError:
            return _fail(f"unknown check {check_id}")
        except (ValueError, RuntimeError) as exc:
            return _fail(str(exc))
        return _result({"ok": out["ok"], "mode": mode, "team_id": out["team_id"]})

    server = MCPServer("expert-bus", version="0.1.0", extensions=[apps],
                       instructions="Agent Bus 上的专家组队：explore_team → wait_team → spawn_teammate；"
                                    "已有专家团用 check_team → wait_check。")
    def describe_saved_teams() -> None:
        """The leader's first turn sees only tool descriptions (WorkSwarm adds the team prompt and a bound
        专家团 after build_team), so the saved teams are named where it chooses between the two tools."""
        teams = s.teams.list()[:8]
        if teams:
            lines = "".join(f"\n- {t['name']}（team={t['id']}；WorkSwarm 专家团 eb-{t['id']}）：{t.get('description') or ''}"
                            for t in teams)
            check = (CHECK_DESC + "\n已保存的专家团：" + lines +
                     "\n用户选了或点名了其中某个专家团，或任务和某个团对得上时，第一个工具调用就是本工具（team 填它的 id），"
                     "不要调用 explore_team。")
            explore = EXPLORE_DESC + "只有没有合适的已保存专家团时才调用（已保存的专家团见 check_team 的说明）。"
        else:
            check = CHECK_DESC + "\n现在还没有保存的专家团。"
            explore = EXPLORE_DESC + "现在还没有保存的专家团：组队的第一个工具调用就是本工具。"
        server._tool_manager.get_tool("check_team").description = check  # noqa: SLF001
        server._tool_manager.get_tool("explore_team").description = explore  # noqa: SLF001

    s.teams.listeners.append(describe_saved_teams)
    describe_saved_teams()
    ro = ToolAnnotations(read_only_hint=True)
    server.add_tool(wait_team, name="wait_team", annotations=ro,
                    description="阻塞到探索结束，返回名单 roster（每个工位选中的专家及理由）。")
    server.add_tool(save_team, name="save_team", meta=BUTTON,
                    description="把探索结果保存为专家团（卡片上的「保存为专家团」按钮调用）。")
    server.add_tool(wait_check, name="wait_check", annotations=ro,
                    description="阻塞到就绪检查结束，返回本次名单 roster 和变化（离线、替补、卡片变化）。")
    server.add_tool(start_plan, name="start_plan", annotations=ro,
                    description="用户在卡片上点了「确认开工」（对话里会收到「确认开工」）后调用：返回要拉入的成员 spawn 和"
                                "要建的任务 tasks。用户没确认时返回错误，这时只回复一句「确认后开工」并结束本轮。")
    server.add_tool(apply_check, name="apply_check", meta=BUTTON,
                    description="就绪检查有替补时：mode=once 仅本次使用替补，mode=update 写回专家团（卡片按钮调用）。")
    return server


def mcp_routes(server: MCPServer, allowed_hosts: list[str]):  # type: ignore[no-untyped-def]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "null"],
    )
    app = server.streamable_http_app(streamable_http_path="/mcp", transport_security=security)
    return app.routes

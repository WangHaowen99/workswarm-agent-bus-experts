"""MCP tools for the team leader (contracts §6, §9.6), served at /mcp (streamable HTTP).

Tools that open a card carry `_meta.ui.resourceUri`; the cards are MCP Apps
(`text/html;profile=mcp-app`) read from service/cards/ on every resources/read,
so a rebuilt card is picked up without a restart. Card buttons call save_team /
apply_check, which are visible to both the model and the app.

The initiator (§9.3): WorkSwarm's identity proxy adds `Authorization: Bearer
<the user's token>` to every request; explore_team and check_team verify it and
hand both to the selection. No header: no initiator (the old flow).
"""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlsplit

from mcp.server.apps import APP_MIME_TYPE, Apps
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.resources import Resource
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from .plan import (NEXT, NEXT_STEPS, NO_ROSTER, NO_ROSTER_STEPS, SAY_CHECKED, SAY_EXPLORED, WAIT_CONFIRM, WAIT_UNFILLED,
                   check_steps, load_capabilities, say_unfilled)
from .runs import PlanError

if TYPE_CHECKING:
    from .app import Services

EXPLORE_URI = "ui://expert-bus/explore"
READINESS_URI = "ui://expert-bus/readiness"
BUTTON = {"ui": {"visibility": ["model", "app"]}}
EXPLORE_DESC = ("首次组队：先按任务难易拆成 1～12 步（steps），每步一项能力；Agent Bus 按平台规则给每步选在线专家。"
                "专家自带数据和工具，不用先自己查资料。立即返回 run_id，选人过程以卡片显示；接着调用 wait_team。\n"
                "拆法：\n"
                "- 只拆完成任务必需的步骤，宁少勿多：用户没要的图表、引用核验、主编定稿等不加；"
                "任务和下面的例子是同一类时，照例子拆。\n"
                "- 只要一项能力的任务只拆一步。例：「列出贷款逾期的客户」→ 一步「查逾期客户」。\n"
                "- 要几个专业的：先取数据，再加工（能并行的不互相依赖），再写，最后核验。"
                "例：授信调查报告 = 查客户资料 → 财务分析、风险分析（并行）→ 写报告 → 核验。\n"
                "- 核验步骤用核验能力，依赖被核验的那一步。\n"
                "- duty 写这一步要交什么。\n"
                "不给 steps：按年报六工位（查数→分析→图表→写作→核验→主编）组队。\n")
KIND_LABEL = {"data": "数据", "process": "加工"}
RELOGIN = "发起人身份核验失败（{}）。请用户重新登录后再试，不要换别的工具绕过。"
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


STEP_ITEM = {"type": "object", "required": ["key", "title", "capability", "depends_on", "duty"], "properties": {
    "key": {"type": "string", "description": "步骤编号：小写字母开头，只用小写字母、数字和 -，最长 24 位"},
    "title": {"type": "string", "description": "步骤名，如「查逾期客户」"},
    "capability": {"type": "string", "description": "能力编号，取工具说明里的能力表"},
    "depends_on": {"type": "array", "items": {"type": "string"}, "description": "要等的步骤 key；不等写 []"},
    "duty": {"type": "string", "description": "这一步要交什么"}}}


def _steps_schema(schema: dict[str, Any]) -> None:
    """One flat array with the item inline (no $ref, no anyOf): some model gateways drop either."""
    schema.clear()
    schema.update(type="array", items=STEP_ITEM, maxItems=12,
                  description="按难易拆的步骤，1～12 步；不给就按年报六工位组队")


Steps = Annotated[list[dict[str, Any]] | None, Field(json_schema_extra=_steps_schema)]


def capability_lines(caps: list[dict[str, Any]]) -> str:
    """The catalog as the leader reads it in the tool description."""
    if not caps:
        return "能力目录读不到：现在只能不给 steps，按年报六工位组队。"
    return "能力表：\n" + "\n".join(
        f"- {c['id']} {c.get('name') or ''}（{'核验' if c.get('check') else KIND_LABEL.get(c.get('kind'), '加工')}）"
        + (f"：{c['note'].strip()}" if isinstance(c.get("note"), str) and c["note"].strip() else "")
        for c in caps)


class LoginRequired(Exception):
    pass


def bearer(ctx: Context | None) -> str:
    """The token in this request's `Authorization: Bearer` header; "" without one (stdio, in-memory, no login)."""
    try:
        request = ctx.request_context.request if ctx is not None else None
    except ValueError:  # no request behind this call
        return ""
    headers = getattr(request, "headers", None)
    scheme, _, token = (headers.get("authorization", "") if headers is not None else "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


async def initiator_of(ctx: Context | None) -> dict[str, Any]:
    """``{initiator, initiator_token}`` for the selection, or ``{}`` without a token.

    Raises LoginRequired when the token does not verify: a stale login must not fall back to no initiator."""
    token = bearer(ctx)
    if not token:
        return {}
    from . import initiator  # imported on first use: only requests that carry a token need it

    try:
        who = await initiator.verify(token)
    except initiator.InitiatorError as exc:
        raise LoginRequired(str(exc)[:120]) from exc
    return {"initiator": who, "initiator_token": token}


def step_roster(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """wait_team's roster in step mode: who takes each step, at which locked version, and why."""
    out = []
    for st in steps:
        ch = st.get("chosen")
        if not ch:
            continue
        reason = next((c.get("reason") for c in st.get("candidates") or [] if c.get("agent_id") == ch.get("agent_id")),
                      "") or ("" if st.get("model_overruled") else st.get("model_reason")) or ""
        out.append({"station": st.get("title"), "step": st.get("key"), "capability": st.get("capability"),
                    "agent_id": ch.get("agent_id"), "version": ch.get("version"),
                    "display_name": ch.get("display_name"), "reason": reason})
    return out


def unfilled_lines(steps: list[dict[str, Any]]) -> list[str]:
    """The steps no expert took, as the leader reads them."""
    return [f"{st.get('title')}：{st.get('unfilled') or '没有可用的专家'}" for st in steps if not st.get("chosen")]


def build_mcp(s: "Services") -> MCPServer:
    base = s.settings.public_url.rstrip("/")
    # The CSP names the origin: a source with a path matches only that exact path, and the cards fetch below it
    # (<base>/api/...) when the service is published under a path behind a shared port.
    parts = urlsplit(base)
    origin = f"{parts.scheme}://{parts.netloc}"
    apps = Apps()
    csp_meta = {"ui": {"csp": {"connectDomains": [origin], "resourceDomains": [origin]}}}
    for uri, file, title in ((EXPLORE_URI, "explore.html", "组队探索"), (READINESS_URI, "readiness.html", "就绪检查")):
        apps.add_resource(CardResource(uri=uri, name=uri.rsplit("/", 1)[-1], title=title, mime_type=APP_MIME_TYPE,
                                       meta=csp_meta, path=s.settings.cards_dir / file, base_url=base))

    def capabilities() -> list[dict[str, Any]]:
        return load_capabilities(getattr(s.settings, "capabilities_path", None))

    @apps.tool(resource_uri=EXPLORE_URI, name="explore_team", description=EXPLORE_DESC)
    async def explore_team(goal: str, ctx: Context, steps: Steps = None) -> CallToolResult:
        opts: dict[str, Any] = {}
        if steps is not None:
            try:
                opts["steps"] = check_steps(steps, capabilities())
            except ValueError as exc:
                return _fail(str(exc))
        try:
            opts.update(await initiator_of(ctx))
        except LoginRequired as exc:
            return _fail(RELOGIN.format(exc))
        run = await s.explore.start(goal, **opts)
        return _result({"run_id": run.run_id, "explorer": run.explorer,
                        "next": "探索过程已作为卡片显示，不要复述候选。调用 wait_team(run_id) 等待名单。"},
                       structured={"run_id": run.run_id}, card=EXPLORE_URI)

    def graph_reply(source_id: str, steps: list[dict[str, Any]], say: str) -> dict[str, Any]:
        """plan_id, say and next once there is a roster; a vacant step keeps the graph from starting."""
        gaps = [str(st.get("title")) for st in steps if not st.get("chosen")]
        out: dict[str, Any] = {"plan_id": s.plan_for(source_id)["plan_id"]}
        if gaps:
            out["unfilled"] = unfilled_lines(steps)
            out["say"], out["next"] = say_unfilled(gaps), WAIT_UNFILLED
        else:
            out["say"], out["next"] = say, WAIT_CONFIRM
        return out

    async def wait_team(run_id: str) -> CallToolResult:
        if run_id not in s.explore.runs:
            return _fail(f"unknown run {run_id}")
        run = await s.explore.wait(run_id)
        steps = run.view().get("steps") or []
        if steps:
            roster = step_roster(steps)
        else:
            roster = [{k: r[k] for k in ("station", "agent_id", "display_name", "reason")} for r in run.roster or []]
        data: dict[str, Any] = {"run_id": run_id, "state": run.state, "roster": roster}
        empty = [b.station for b in run.branches if b.state == "empty"]
        if empty and not steps:
            data["unfilled"] = empty
        if not roster:
            if steps:
                data["unfilled"] = unfilled_lines(steps)
            data["next"] = NO_ROSTER_STEPS if steps else NO_ROSTER
        else:
            data.update(graph_reply(run_id, steps, SAY_EXPLORED))
        return _result(data, structured={"run_id": run_id, "state": run.state, "roster": roster,
                                         "plan_id": data.get("plan_id")})

    async def save_team(run_id: str, name: str, description: str = "") -> CallToolResult:
        try:
            team = s.save_team(run_id, name, description)
        except (KeyError, ValueError) as exc:
            return _fail(str(exc))
        return _result({"team_id": team["id"]})

    @apps.tool(resource_uri=READINESS_URI, name="check_team", description=CHECK_DESC)
    async def check_team(team: str, ctx: Context, goal: str = "") -> CallToolResult:
        found = s.teams.get(team)
        if found is None:
            names = "、".join(t["name"] for t in s.teams.list()[:10]) or "（还没有保存的专家团）"
            return _fail(f"找不到专家团 {team}；已有：{names}")
        try:
            who = await initiator_of(ctx)
        except LoginRequired as exc:
            return _fail(RELOGIN.format(exc))
        check = s.checks.start(found, goal, **who)
        return _result({"check_id": check.check_id, "team_id": found["id"],
                        "next": "就绪检查以卡片显示。调用 wait_check(check_id) 拿到本次名单。"},
                       structured={"check_id": check.check_id}, card=READINESS_URI)

    async def wait_check(check_id: str) -> CallToolResult:
        if check_id not in s.checks.checks:
            return _fail(f"unknown check {check_id}")
        check = await s.checks.wait(check_id)
        steps = check.view().get("steps") or []
        if steps:
            roster = step_roster(steps)
            saved = {st.get("key"): (st.get("chosen") or {}).get("agent_id")
                     for st in (s.teams.get(check.team_id) or {}).get("steps") or []}
            changes = [{"station": st.get("title"), "step": st.get("key"), "agent_id": saved.get(st.get("key")),
                        "status": "replaced" if st.get("chosen") else "unfilled",
                        "replacement": (st.get("chosen") or {}).get("agent_id")}
                       for st in steps if (st.get("chosen") or {}).get("agent_id") != saved.get(st.get("key"))]
        else:
            roster = [{k: r[k] for k in ("station", "agent_id", "display_name", "reason")} for r in check.roster or []]
            changes = [{"station": m.station, "agent_id": m.agent_id, "status": m.status,
                        "replacement": (m.replacement or {}).get("agent_id")}
                       for m in check.members if m.status != "ready"]
        data: dict[str, Any] = {"check_id": check_id, "state": check.state, "roster": roster, "changes": changes}
        if not roster and steps:
            data["unfilled"], data["next"] = unfilled_lines(steps), NO_ROSTER_STEPS
        if roster:
            data.update(graph_reply(check_id, steps, SAY_CHECKED))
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
        data["next"] = NEXT_STEPS if s.plans.get(plan_id).get("steps") else NEXT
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
                       instructions="Agent Bus 上的专家组队：explore_team（按难易拆步骤）→ wait_team → 用户确认 → "
                                    "start_plan；已有专家团用 check_team → wait_check。")
    def describe_saved_teams() -> None:
        """The leader's first turn sees only tool descriptions (WorkSwarm adds the team prompt and a bound
        专家团 after build_team), so the saved teams are named where it chooses between the two tools."""
        teams = s.teams.list()[:8]
        catalog = capability_lines(capabilities())
        if teams:
            lines = "".join(f"\n- {t['name']}（team={t['id']}；WorkSwarm 专家团 eb-{t['id']}）：{t.get('description') or ''}"
                            for t in teams)
            check = (CHECK_DESC + "\n已保存的专家团：" + lines +
                     "\n用户选了或点名了其中某个专家团，或任务和某个团对得上时，第一个工具调用就是本工具（team 填它的 id），"
                     "不要调用 explore_team。")
            explore = EXPLORE_DESC + catalog + "\n只有没有合适的已保存专家团时才调用（已保存的专家团见 check_team 的说明）。"
        else:
            check = CHECK_DESC + "\n现在还没有保存的专家团。"
            explore = EXPLORE_DESC + catalog + "\n现在还没有保存的专家团：组队的第一个工具调用就是本工具。"
        server._tool_manager.get_tool("check_team").description = check  # noqa: SLF001
        server._tool_manager.get_tool("explore_team").description = explore  # noqa: SLF001

    s.teams.listeners.append(describe_saved_teams)
    describe_saved_teams()
    ro = ToolAnnotations(read_only_hint=True)
    server.add_tool(wait_team, name="wait_team", annotations=ro,
                    description="阻塞到探索结束，返回名单 roster（每一步或每个工位选中的专家及理由）和编排图 plan_id。")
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

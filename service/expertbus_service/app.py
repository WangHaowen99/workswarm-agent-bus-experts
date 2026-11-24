"""FastAPI app: HTTP API + SSE (contracts §4, §5) and MCP (§6) on one port."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx
import uvicorn
from fastapi import APIRouter, Body, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse

from . import initiator as initiators
from .acceptance import AcceptanceService, AcceptanceStore
from .catalog import STATIONS, load_capabilities
from .checks import CheckService
from .config import Settings
from .connect import Connector
from .events import EventBus
from .explore import BuiltinExplorer, ExploreService, RecruiterExplorer
from .gateway import GatewayClient
from .initiator import Initiator, InitiatorError, InitiatorVerifier
from .mcp_app import CardResource, build_mcp, mcp_routes
from .nodes import Nodes
from .registry import RdcClient, Registry
from .runs import PlanError, Plans
from .selection import SelectionService
from .teams import TeamStore

LOG = logging.getLogger("expertbus.service")


@dataclass
class Services:
    settings: Settings
    bus: EventBus
    registry: Registry
    nodes: Nodes
    gateway: GatewayClient | None
    explore: ExploreService
    checks: CheckService
    teams: TeamStore
    connector: Connector
    plans: Plans
    # contracts §9: selection records, acceptance, initiator verification
    selections: SelectionService | None = None
    acceptance: AcceptanceService | None = None
    initiators: InitiatorVerifier | None = None

    def plan_for(self, source_id: str) -> dict[str, Any]:
        """The graph of a finished exploration or readiness check (built on first ask)."""
        run = self.explore.runs.get(source_id)
        if run is not None:
            if run.state != "done" or not run.roster:
                raise PlanError(f"exploration {source_id} is {run.state}")
            return self.plans.propose("explore", source_id, run.goal, run.roster)
        check = self.checks.checks.get(source_id)
        if check is not None:
            if check.state == "running" or not check.roster:
                raise PlanError(f"readiness check {source_id} is {check.state}")
            team = self.teams.get(check.team_id) or {}
            return self.plans.propose("check", source_id, check.goal or str(team.get("description") or ""),
                                      check.roster, team_id=check.team_id)
        raise PlanError(f"unknown exploration or check {source_id}", 404)

    def team_view(self, team: dict[str, Any]) -> dict[str, Any]:
        """A saved team plus the graph its roster gets (saving the roster saves the graph)."""
        roster = [{"station": st["station"], **m} for st in team.get("stations") or [] for m in st.get("members") or []]
        return {**team, "graph": self.plans.preview(roster, str(team.get("description") or ""))}

    def save_team(self, run_id: str, name: str, description: str = "") -> dict[str, Any]:
        run = self.explore.runs[run_id]
        if run.state != "done":
            raise ValueError(f"run {run_id} is {run.state}; wait for it to finish")
        if not name.strip():
            raise ValueError("name required")
        stations: list[dict[str, Any]] = []
        for r in run.roster or []:
            entry = next((s for s in stations if s["station"] == r["station"]), None)
            if entry is None:
                entry = {"station": r["station"], "members": []}
                stations.append(entry)
            p = self.registry.profile(r["agent_id"])
            entry["members"].append({"agent_id": r["agent_id"], "display_name": r.get("display_name") or p.display_name,
                                     "avatar": r.get("avatar") or p.avatar, "reason": r.get("reason") or "",
                                     "card_digest": p.digest})
        stations.sort(key=lambda s: STATIONS.index(s["station"]) if s["station"] in STATIONS else 99)
        extra: dict[str, Any] = {}
        if run.steps is not None:  # §9.6: a step team keeps its steps; check_team re-selects them step by step
            extra["steps"] = self.saved_steps(run)
        team = self.teams.create(name.strip(), description or run.goal, stations, run_id=run_id, explorer=run.explorer,
                                 **extra)
        self.bus.publish("team.saved", {"team": team})
        return team

    def saved_steps(self, run: Any) -> list[dict[str, Any]]:
        """The steps of a finished step run with the member each step got (None when it stayed unfilled)."""
        roster = {r["step"]: r for r in run.roster or [] if r.get("step")}
        out = []
        for st in run.steps or []:
            r = roster.get(st["key"])
            member = None
            if r is not None:
                member = {"agent_id": r["agent_id"], "family": r.get("family") or r["agent_id"],
                          "version": r.get("version") or "", "display_name": r.get("display_name") or "",
                          "avatar": r.get("avatar") or "", "reason": r.get("reason") or "",
                          "card_digest": self.registry.profile(r["agent_id"]).digest}
            out.append({**{k: st.get(k) for k in ("key", "title", "capability", "depends_on", "duty")},
                        "member": member})
        return out

    async def initiator_from(self, authorization: str | None) -> tuple[Initiator | None, str | None]:
        """``Authorization: Bearer <initiator token>`` of an HTTP request → (verified initiator, token)."""
        token = (authorization or "").strip()
        if not token.lower().startswith("bearer "):
            return None, None
        token = token[7:].strip()
        if not token:
            return None, None
        return await initiators.verify(token, self.initiators), token

    def overview(self) -> dict[str, Any]:
        reg = self.registry
        now = time.time()
        online = [i for i in reg.instances.values() if i.online]
        machines = [m for m in self.nodes.machines() if m["connected"] or m["instances"]]
        return {"bus": {"status": reg.status, "heartbeat_interval_s": self.settings.heartbeat_interval},
                "machines": len(machines), "instances_online": len(online),
                "expert_types_online": len({i.agent_id for i in online}),
                "heartbeat": reg.heartbeat_series(now)}


def build_services(settings: Settings, rdc_transport: httpx.AsyncBaseTransport | None = None,
                   gateway_transport: httpx.AsyncBaseTransport | None = None,
                   recruiter_transport: httpx.AsyncBaseTransport | None = None,
                   use_recruiter: bool = True) -> Services:
    c = settings.caller
    bus = EventBus()
    catalog = load_capabilities(settings.capabilities_path)
    registry = Registry(RdcClient(c.get("rdc_url", "http://127.0.0.1:18092"), c.get("registry_token", ""),
                                  c.get("tenant", ""), transport=rdc_transport), bus, settings.state_dir, catalog=catalog)
    gateway = GatewayClient(c, transport=gateway_transport) if c.get("gateway_url") else None
    builtin = BuiltinExplorer(registry, gateway, settings.trials_path, pace=settings.pace)
    recruiter = (RecruiterExplorer(settings.recruiter_url, transport=recruiter_transport,
                                   trials_path=settings.trials_path) if use_recruiter else None)
    plans = Plans(bus, registry, settings.state_dir)
    verifier = InitiatorVerifier(c.get("rdc_url", "http://127.0.0.1:18092"), c.get("tenant", ""), transport=rdc_transport)
    initiators.configure(verifier)
    store = AcceptanceStore(settings.state_dir / "acceptance.json" if settings.state_dir else None)
    selections = SelectionService(registry, catalog, store, plans, verifier, settings.state_dir,
                                  require_initiator=settings.require_initiator, pace=settings.pace)
    explore = ExploreService(bus, builtin, recruiter, selections)
    teams = TeamStore(settings.state_dir / "teams.json" if settings.state_dir else None)
    return Services(settings=settings, bus=bus, registry=registry, nodes=Nodes(bus, registry, settings.node_timeout),
                    gateway=gateway, explore=explore, checks=CheckService(bus, registry, teams, explore), teams=teams,
                    connector=Connector(c, registry, settings.experts_dir, interval=settings.heartbeat_interval),
                    plans=plans, selections=selections,
                    acceptance=AcceptanceService(registry, catalog, gateway, settings.trials_path, store),
                    initiators=verifier)


def api_router(s: Services) -> APIRouter:
    r = APIRouter(prefix="/api")

    def need(value: Any, what: str) -> Any:
        if value is None:
            raise HTTPException(404, f"{what} not found")
        return value

    @r.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "bus": s.registry.status}

    @r.get("/overview")
    async def overview() -> dict[str, Any]:
        return s.overview()

    @r.get("/machines")
    async def machines() -> list[dict[str, Any]]:
        return s.nodes.machines()

    @r.get("/experts")
    async def experts() -> list[dict[str, Any]]:
        return s.registry.experts()

    @r.get("/experts/{agent_id}")
    async def expert(agent_id: str) -> dict[str, Any]:
        return need(s.registry.expert(agent_id), "expert")

    @r.get("/resolve/{agent_id}")
    async def resolve(agent_id: str) -> dict[str, Any]:
        e = s.registry.expert(agent_id)
        insts = [i for i in (e or {}).get("instances", []) if i["online"]]
        return {"online": len(insts), "instances": insts}

    @r.get("/presence")
    async def presence() -> list[dict[str, Any]]:
        return s.registry.presence()

    @r.post("/activity")
    async def activity(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Member plugins report which instance is busy with which task (feeds busy/current/load)."""
        ok = s.registry.set_activity(str(body.get("instance_id") or ""), bool(body.get("busy")),
                                     str(body.get("session_id") or ""), str(body.get("task_title") or ""))
        return {"ok": ok}

    # ---- machines and launches ------------------------------------------------------------------
    @r.post("/launch")
    async def launch(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            job = s.nodes.launch(str(body.get("agent_id") or ""), str(body.get("machine_id") or ""),
                                 int(body.get("count") or 1))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"job_id": job.job_id}

    @r.get("/launch/{job_id}")
    async def launch_job(job_id: str) -> dict[str, Any]:
        return need(s.nodes.jobs.get(job_id), "job").view()

    @r.post("/stop")
    async def stop(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            cmd = s.nodes.stop(str(body.get("agent_id") or ""), str(body.get("machine_id") or ""),
                               str(body.get("instance_id") or ""), body.get("port"))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"command_id": cmd}

    @r.post("/connect")
    async def connect(body: dict[str, Any] = Body(...)) -> dict[str, str]:
        try:
            return await s.connector.connect(str(body.get("url") or ""), str(body.get("machine") or ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"{type(exc).__name__}: {exc}"[:200]) from exc

    @r.post("/nodes/heartbeat")
    async def node_heartbeat(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return {"commands": s.nodes.heartbeat(body)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @r.post("/nodes/{node_id}/jobs/{job_id}/events")
    async def node_job_event(node_id: str, job_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            job = s.nodes.job_event(node_id, job_id, str(body.get("phase") or ""), str(body.get("detail") or ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if body.get("agent_id") and not job.agent_id:
            job.agent_id = str(body["agent_id"])
        return {"ok": True}

    # ---- events ---------------------------------------------------------------------------------
    @r.get("/events")
    async def events(kinds: str = "") -> StreamingResponse:
        wanted = {k for k in kinds.split(",") if k} or None
        return StreamingResponse(s.bus.sse(wanted), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---- teams, explore, check ------------------------------------------------------------------
    @r.get("/teams")
    async def teams() -> list[dict[str, Any]]:
        return [s.team_view(t) for t in s.teams.list()]

    @r.get("/teams/{team_id}")
    async def team(team_id: str) -> dict[str, Any]:
        return s.team_view(need(s.teams.get(team_id), "team"))

    @r.post("/teams")
    async def create_team(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            if body.get("run_id"):
                t = s.save_team(str(body["run_id"]), str(body.get("name") or ""), str(body.get("description") or ""))
            elif isinstance(body.get("stations"), list) and body.get("name"):
                t = s.teams.create(str(body["name"]), str(body.get("description") or ""), body["stations"])
                s.bus.publish("team.saved", {"team": t})
            else:
                raise ValueError("give run_id + name, or name + stations")
        except KeyError as exc:
            raise HTTPException(404, f"unknown run {exc}") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return t

    @r.delete("/teams/{team_id}")
    async def delete_team(team_id: str) -> dict[str, Any]:
        need(s.teams.delete(team_id) or None, "team")
        s.bus.publish("team.deleted", {"team_id": team_id})
        return {"ok": True}

    @r.post("/explore")
    async def explore(body: dict[str, Any] = Body(...),
                      authorization: str | None = Header(default=None)) -> dict[str, str]:
        stations = body.get("stations")
        steps = body.get("steps")
        try:
            who, token = await s.initiator_from(authorization)
            run = await s.explore.start(str(body.get("goal") or ""), stations if isinstance(stations, list) else None,
                                        steps=steps if steps is not None else None, initiator=who,
                                        initiator_token=token)
        except InitiatorError as exc:
            raise HTTPException(401, f"{exc.code}: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"run_id": run.run_id}

    @r.get("/explore/{run_id}")
    async def explore_run(run_id: str) -> dict[str, Any]:
        return need(s.explore.runs.get(run_id), "run").view()

    @r.post("/teams/{team_id}/check")
    async def check(team_id: str, authorization: str | None = Header(default=None)) -> dict[str, str]:
        t = need(s.teams.get(team_id), "team")
        try:
            who, token = await s.initiator_from(authorization)
        except InitiatorError as exc:
            raise HTTPException(401, f"{exc.code}: {exc}") from exc
        return {"check_id": s.checks.start(t, initiator=who, initiator_token=token).check_id}

    @r.get("/checks/{check_id}")
    async def check_view(check_id: str) -> dict[str, Any]:
        return need(s.checks.checks.get(check_id), "check").view()

    @r.post("/checks/{check_id}/apply")
    async def apply(check_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        need(s.checks.checks.get(check_id), "check")
        try:
            return s.checks.apply(check_id, str(body.get("mode") or ""))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    # ---- confirmed graphs and formal results (contracts §4.2) -----------------------------------
    def plan_call(fn, *args: Any) -> Any:  # type: ignore[no-untyped-def]
        try:
            return fn(*args)
        except PlanError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @r.get("/plans/source/{source_id}")
    async def plan_of_source(source_id: str) -> dict[str, Any]:
        p = plan_call(s.plan_for, source_id)
        return s.plans.view(p["plan_id"])

    @r.get("/plans/{plan_id}")
    async def plan_view(plan_id: str) -> dict[str, Any]:
        return plan_call(s.plans.view, plan_id)

    @r.post("/plans/{plan_id}/{action}")
    async def plan_action(plan_id: str, action: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        acts = {"confirm": lambda: s.plans.confirm(plan_id),
                "pause": lambda: s.plans.set_paused(plan_id, True),
                "resume": lambda: s.plans.set_paused(plan_id, False),
                "review": lambda: s.plans.decide_review(plan_id, str(body.get("decision") or "")),
                "approve": lambda: s.plans.approve(plan_id),
                "swap": lambda: s.plans.swap(plan_id, str(body.get("node_id") or ""), str(body.get("agent_id") or ""))}
        if action not in acts:
            raise HTTPException(404, "unknown action")
        plan_call(acts[action])
        return s.plans.view(plan_id)

    @r.get("/plans/{plan_id}/report")
    async def plan_report(plan_id: str) -> PlainTextResponse:
        text = plan_call(s.plans.report_text, plan_id)
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{plan_id}.md"'})

    @r.post("/claims")
    async def claim(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """A member asks before it calls an expert for a board task (run / reuse / query / wait / reject)."""
        wait_s = min(float(body.get("wait_s") or 20.0), 25.0)
        return await s.plans.claim(str(body.get("task_id") or ""), str(body.get("member") or ""), wait_s)

    @r.post("/calls/{call_id}/{action}")
    async def call_action(call_id: str, action: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        if action == "remote":
            return plan_call(s.plans.remote, call_id, str(body.get("remote_task_id") or ""),
                             str(body.get("instance") or ""), str(body.get("machine") or ""))
        if action == "querying":
            return plan_call(s.plans.querying, call_id)
        if action == "lost":
            return plan_call(s.plans.lost, call_id, str(body.get("reason") or "unknown"))
        if action == "commit":
            result = body.get("result") if isinstance(body.get("result"), dict) else None
            elapsed = body.get("elapsed_s")
            return plan_call(s.plans.commit, call_id, str(body.get("text") or ""), result,
                             str(body.get("instance") or ""), str(body.get("machine") or ""),
                             str(body.get("model") or ""), float(elapsed) if elapsed is not None else None)
        raise HTTPException(404, "unknown action")

    # ---- selection records and acceptance (contracts §9.4, §9.5) -----------------------------------

    @r.get("/selections/{selection_id}")
    async def selection(selection_id: str) -> dict[str, Any]:
        assert s.selections is not None
        return need(s.selections.get(selection_id), "selection")

    @r.post("/selections/{selection_id}/replay")
    async def selection_replay(selection_id: str) -> dict[str, Any]:
        assert s.selections is not None
        try:
            return s.selections.replay(selection_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @r.post("/selections/{run_id}/steps/{key}/rank")
    async def selection_rank(run_id: str, key: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """The recruiter's branch: candidates, gates, evidence and the rule's ranking of one step; with
        ``{choice, reason}`` (or ``{final: true}``) it closes the step. The rule decides; the model's reason
        is recorded, and a different choice is marked ``model_overruled``."""
        assert s.selections is not None
        try:
            return await s.selections.rank_request(run_id, key, body if isinstance(body, dict) else {})
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @r.post("/acceptance/{agent_id}")
    async def acceptance_run(agent_id: str) -> dict[str, Any]:
        assert s.acceptance is not None
        try:
            return await s.acceptance.run(agent_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @r.get("/acceptance")
    async def acceptance_list() -> dict[str, Any]:
        assert s.acceptance is not None
        return s.acceptance.list()

    @r.get("/cards/{name}", response_class=HTMLResponse)
    async def card(name: str) -> str:
        """The MCP App cards for a plain browser (development preview)."""
        if name not in ("explore", "readiness"):
            raise HTTPException(404, "card not found")
        res = CardResource(uri=f"ui://expert-bus/{name}", name=name, title=name, base_url=s.settings.public_url,
                           path=s.settings.cards_dir / f"{name}.html")
        return await res.read()

    return r


def create_app(settings: Settings | None = None, services: Services | None = None, poll: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()
    s = services or build_services(settings)
    mcp = build_mcp(s)
    routes = mcp_routes(mcp, [f"{h}:*" for h in ("127.0.0.1", "localhost", "[::1]", "host.docker.internal")])

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
        tasks = []
        if poll:
            tasks.append(asyncio.create_task(s.registry.run(settings.poll_interval)))
            tasks.append(asyncio.create_task(_sweep(s)))
        async with mcp.session_manager.run():
            yield
        for t in tasks:
            t.cancel()
        await s.connector.close()
        await s.registry.rdc.close()
        if s.gateway:
            await s.gateway.close()
        if s.initiators:
            await s.initiators.close()

    app = FastAPI(title="expert-bus", lifespan=lifespan)
    app.state.services = s
    # Cards run in sandboxed iframes (opaque origin) and read /api directly.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Content-Type"])
    app.include_router(api_router(s))
    app.router.routes.extend(routes)
    return app


async def _sweep(s: Services) -> None:
    while True:
        await asyncio.sleep(2.0)
        s.nodes.sweep()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    if not settings.caller:
        LOG.warning("no caller.json; RDC polling and trials will fail until `busctl.py clients` has run")
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="warning")

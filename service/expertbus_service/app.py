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
from fastapi import APIRouter, Body, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse

from .catalog import STATIONS
from .checks import CheckService
from .config import Settings
from .connect import Connector
from .events import EventBus
from .explore import BuiltinExplorer, ExploreService, RecruiterExplorer
from .gateway import GatewayClient
from .mcp_app import CardResource, build_mcp, mcp_routes
from .nodes import Nodes
from .registry import RdcClient, Registry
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
        team = self.teams.create(name.strip(), description or run.goal, stations, run_id=run_id, explorer=run.explorer)
        self.bus.publish("team.saved", {"team": team})
        return team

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
    registry = Registry(RdcClient(c.get("rdc_url", "http://127.0.0.1:18092"), c.get("registry_token", ""),
                                  c.get("tenant", ""), transport=rdc_transport), bus, settings.state_dir)
    gateway = GatewayClient(c, transport=gateway_transport) if c.get("gateway_url") else None
    builtin = BuiltinExplorer(registry, gateway, settings.trials_path, pace=settings.pace)
    recruiter = (RecruiterExplorer(settings.recruiter_url, transport=recruiter_transport,
                                   trials_path=settings.trials_path) if use_recruiter else None)
    explore = ExploreService(bus, builtin, recruiter)
    teams = TeamStore(settings.state_dir / "teams.json" if settings.state_dir else None)
    return Services(settings=settings, bus=bus, registry=registry, nodes=Nodes(bus, registry, settings.node_timeout),
                    gateway=gateway, explore=explore, checks=CheckService(bus, registry, teams, explore), teams=teams,
                    connector=Connector(c, registry, settings.experts_dir, interval=settings.heartbeat_interval))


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
        return s.teams.list()

    @r.get("/teams/{team_id}")
    async def team(team_id: str) -> dict[str, Any]:
        return need(s.teams.get(team_id), "team")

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
    async def explore(body: dict[str, Any] = Body(...)) -> dict[str, str]:
        stations = body.get("stations")
        run = await s.explore.start(str(body.get("goal") or ""), stations if isinstance(stations, list) else None)
        return {"run_id": run.run_id}

    @r.get("/explore/{run_id}")
    async def explore_run(run_id: str) -> dict[str, Any]:
        return need(s.explore.runs.get(run_id), "run").view()

    @r.post("/teams/{team_id}/check")
    async def check(team_id: str) -> dict[str, str]:
        t = need(s.teams.get(team_id), "team")
        return {"check_id": s.checks.start(t).check_id}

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

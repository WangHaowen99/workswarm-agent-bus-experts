"""expert-bus application plugin: the 在线专家 / 专家团 page and member presence.

Runs inside the WorkSwarm Gateway process. Plugins have no HTTP routes, so the
page talks to the expert-bus service (contracts §4) only through the WS methods
registered here (`plugin.expert_bus.*`), and two background tasks push changes:

- the service's /api/events (SSE) is relayed as WS event `expert_bus.event`
  `{kind, data}` for the kinds the page draws;
- /api/presence is polled and every change is broadcast as WS event
  `team.member.presence` `{member_name, online, instances, machine}` (contracts §7);
  a client that connects later gets the current snapshot on its own connection.

Saved teams are mirrored as native 专家团 (agent_group packages, native_groups.py)
through the Agent Server's agent_groups.* requests: at start and on every
`team.saved` / `team.deleted` event.

The service is local and unauthenticated; requests bypass proxies
(trust_env=False). Inputs from the page are validated before they become paths.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import tempfile
import weakref
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from jiuwenswarm.extensions.sdk import ApplicationPluginExtension, FrontendContribution

# Under the Gateway's own logger namespace so the lines land in its log.
LOG = logging.getLogger("agent_gateway.extensions.expert_bus")
HERE = Path(__file__).resolve().parent


def _load_sibling(name: str):  # the Gateway imports this file by path, not as a package
    spec = importlib.util.spec_from_file_location(f"expert_bus_plugin_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native_groups = _load_sibling("native_groups")

PLUGIN_ID = "expert-bus"
METHOD_PREFIX = "plugin.expert_bus."
EVENT = "expert_bus.event"
PRESENCE_EVENT = "team.member.presence"
API = os.environ.get("EXPERT_BUS_API", "http://127.0.0.1:18300/api").rstrip("/")
PRESENCE_POLL_S = 2.0
GROUP_SYNC_DEBOUNCE_S = 1.0
RELAYED = frozenset({"instance.online", "instance.offline", "instance.heartbeat", "launch.phase",
                     "machine.update", "team.saved", "team.deleted"})

AGENT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
REF_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}")
MAX_LAUNCH = 8


class ServiceError(Exception):
    def __init__(self, message: str, code: str = "UPSTREAM") -> None:
        super().__init__(message)
        self.code = code


def _ref(params: dict, key: str, pattern: re.Pattern = REF_ID) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ServiceError(f"缺少或不合法的 {key}", "BAD_REQUEST")
    return value


def normalize_presence(raw: Any) -> dict[str, dict[str, Any]]:
    """Map /api/presence (or /api/experts as fallback) to member_name -> presence."""
    if isinstance(raw, dict):
        raw = raw.get("members") or raw.get("presence") or raw.get("items") or [
            {"member_name": k, **v} for k, v in raw.items() if isinstance(v, dict)]
    out: dict[str, dict[str, Any]] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = item.get("member_name") or item.get("agent_id")
        if not isinstance(name, str) or not name:
            continue
        insts, online = item.get("instances"), item.get("online")
        machine = item.get("machine") or ""
        if isinstance(insts, list):  # /experts shape
            live = [i for i in insts if isinstance(i, dict) and i.get("online", True)]
            count = len(live) if not isinstance(online, int) or isinstance(online, bool) else online
            machine = machine or next((i.get("machine") or "" for i in live), "")
        elif isinstance(insts, (int, float)) and not isinstance(insts, bool):
            count = int(insts)
        elif isinstance(online, (int, float)) and not isinstance(online, bool):
            count = int(online)
        else:
            count = 1 if online else 0
        is_online = bool(online) if isinstance(online, bool) else count > 0
        out[name] = {"member_name": name, "online": is_online, "instances": count if is_online else 0,
                     "machine": str(machine) if is_online else ""}
    return out


class ExpertBusPlugin(ApplicationPluginExtension):
    plugin_id = PLUGIN_ID

    def __init__(self) -> None:
        self._channel: Any = None
        self._http: httpx.AsyncClient | None = None
        self._tasks: list[asyncio.Task] = []
        self._presence: dict[str, dict[str, Any]] = {}
        self._presence_kick = asyncio.Event()
        self._greeted: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._services: Any = None
        self._groups_kick = asyncio.Event()

    async def initialize(self, config: Any) -> None:
        del config
        self._ensure_tasks()

    async def shutdown(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def frontend_contributions(self) -> tuple[FrontendContribution, ...]:
        # A tab inside 专家管理 (WorkSwarm patch: nav_key prefix `agent-management:`); no nav-rail page.
        return (
            FrontendContribution(id=f"{PLUGIN_ID}-tab", nav_key=f"agent-management:{PLUGIN_ID}", title="在线专家",
                                 render_mode="iframe", entrypoint="index.html?embed=1", position=40),
        )

    # ---- service access ---------------------------------------------------------------------
    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(base_url=API, trust_env=False,
                                           timeout=httpx.Timeout(15.0, connect=3.0))
        return self._http

    async def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        try:
            resp = await self._client().request(method, path, json=body)
        except httpx.HTTPError:
            raise ServiceError("expert-bus 服务连不上", "UNAVAILABLE") from None
        if resp.status_code >= 400:
            try:
                detail = resp.json()
                detail = detail.get("detail") or detail.get("error") or detail
            except ValueError:
                detail = resp.text
            message = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
            raise ServiceError(message[:300] or f"服务返回 {resp.status_code}", f"HTTP_{resp.status_code}")
        return resp.json() if resp.content else None

    async def snapshot(self, _: dict) -> dict:
        overview, machines, experts = await asyncio.gather(
            self._request("GET", "/overview"), self._request("GET", "/machines"), self._request("GET", "/experts"))
        return {"overview": overview, "machines": machines, "experts": experts}

    async def expert(self, p: dict) -> dict:
        return {"expert": await self._request("GET", f"/experts/{_ref(p, 'agent_id', AGENT_ID)}")}

    async def launch(self, p: dict) -> dict:
        count = p.get("count", 1)
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_LAUNCH:
            raise ServiceError(f"实例数要在 1 到 {MAX_LAUNCH} 之间", "BAD_REQUEST")
        body = {"agent_id": _ref(p, "agent_id", AGENT_ID), "machine_id": _ref(p, "machine_id"), "count": count}
        return await self._request("POST", "/launch", body)

    async def launch_status(self, p: dict) -> dict:
        return await self._request("GET", f"/launch/{_ref(p, 'job_id')}")

    async def connect(self, p: dict) -> dict:
        url = p.get("url")
        parts = urlsplit(url) if isinstance(url, str) and len(url) <= 500 else None
        if parts is None or parts.scheme not in ("http", "https") or not parts.netloc:
            raise ServiceError("地址要以 http:// 或 https:// 开头", "BAD_REQUEST")
        return await self._request("POST", "/connect", {"url": url})

    async def teams(self, _: dict) -> dict:
        return {"teams": await self._request("GET", "/teams")}

    async def team(self, p: dict) -> dict:
        return {"team": await self._request("GET", f"/teams/{_ref(p, 'team_id')}")}

    async def delete_team(self, p: dict) -> dict:
        await self._request("DELETE", f"/teams/{_ref(p, 'team_id')}")
        return {"ok": True}

    async def explore(self, p: dict) -> dict:
        goal = p.get("goal")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 2000:
            raise ServiceError("缺少探索目标", "BAD_REQUEST")
        stations = p.get("stations")
        body: dict[str, Any] = {"goal": goal.strip()}
        if isinstance(stations, list) and all(isinstance(s, str) and 0 < len(s) <= 20 for s in stations):
            body["stations"] = stations[:12]
        return await self._request("POST", "/explore", body)

    async def presence(self, _: dict) -> dict:
        if not self._presence:
            await self._poll_presence(broadcast=False)
        return {"members": list(self._presence.values())}

    # ---- WS binding -------------------------------------------------------------------------
    def bind_web_channel(self, channel: Any, services: Any) -> None:
        self._channel = channel
        self._services = services
        methods: dict[str, Callable[[dict], Awaitable[dict]]] = {
            "snapshot": self.snapshot, "expert": self.expert, "launch": self.launch,
            "launch_status": self.launch_status, "connect": self.connect, "teams": self.teams,
            "team": self.team, "delete_team": self.delete_team, "explore": self.explore,
            "presence": self.presence, "sync_groups": self.sync_groups_method,
        }
        for name, fn in methods.items():
            channel.register_method(METHOD_PREFIX + name, self._handler(fn), local_only=True)
        self._ensure_tasks()

    def _handler(self, fn: Callable[[dict], Awaitable[dict]]):
        async def handler(ws, req_id, params, session_id):  # noqa: ANN001
            del session_id
            self._ensure_tasks()
            try:
                payload = await fn(params if isinstance(params, dict) else {})
            except ServiceError as exc:
                await self._channel.send_response(ws, req_id, ok=False, error=str(exc), code=exc.code)
                return
            except Exception:  # never leak internals to the page
                LOG.exception("expert-bus method failed")
                await self._channel.send_response(ws, req_id, ok=False, error="插件暂不可用", code="INTERNAL")
                return
            await self._channel.send_response(ws, req_id, ok=True, payload=payload)
        return handler

    # ---- background: SSE relay + presence ----------------------------------------------------
    def _ensure_tasks(self) -> None:
        """Start (or restart) the background tasks on the running loop; idempotent."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        alive = [t for t in self._tasks if not t.done() and t.get_loop() is loop]
        if len(alive) == 3:
            return
        for t in self._tasks:
            t.cancel()
        if self._http is not None and getattr(self, "_http_loop", None) is not loop:
            self._http = None  # a client is bound to the loop it was created on
        self._http_loop = loop
        self._presence_kick = asyncio.Event()
        self._groups_kick = asyncio.Event()
        self._groups_kick.set()  # first sync at start
        self._tasks = [loop.create_task(self._relay_events()), loop.create_task(self._presence_loop()),
                       loop.create_task(self._group_loop())]

    async def _broadcast(self, event: str, payload: dict) -> None:
        if self._channel is None:
            return
        try:
            await self._channel.broadcast_event(event, payload)
        except Exception:
            LOG.debug("broadcast %s failed", event, exc_info=True)

    async def _relay_events(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with self._client().stream("GET", "/events", headers={"Accept": "text/event-stream"},
                                                 timeout=httpx.Timeout(None, connect=3.0)) as resp:
                    resp.raise_for_status()
                    backoff = 1.0
                    kind, data = "", []
                    async for line in resp.aiter_lines():
                        if line.startswith("event:"):
                            kind = line[6:].strip()
                        elif line.startswith("data:"):
                            data.append(line[5:].strip())
                        elif not line:
                            if kind in RELAYED and data:
                                await self._on_event(kind, "\n".join(data))
                            kind, data = "", []
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.debug("expert-bus events stream dropped", exc_info=True)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 10.0)

    async def _on_event(self, kind: str, raw: str) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        await self._broadcast(EVENT, {"kind": kind, "data": data})
        if kind in ("instance.online", "instance.offline"):
            self._presence_kick.set()
        if kind in ("team.saved", "team.deleted"):
            self._groups_kick.set()

    async def _presence_loop(self) -> None:
        while True:
            try:
                await self._poll_presence(broadcast=True)
                await self._greet_new_clients()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.debug("presence poll failed", exc_info=True)
            self._presence_kick.clear()
            try:
                await asyncio.wait_for(self._presence_kick.wait(), timeout=PRESENCE_POLL_S)
            except asyncio.TimeoutError:
                pass

    async def _greet_new_clients(self) -> None:
        """Send the current presence snapshot to connections that arrived since the last poll."""
        clients = getattr(self._channel, "clients", None)
        if not clients or not hasattr(self._channel, "send_event"):
            return
        for ws in list(clients):
            if ws in self._greeted:
                continue
            self._greeted.add(ws)
            for item in self._presence.values():
                try:
                    await self._channel.send_event(ws, PRESENCE_EVENT, item)
                except Exception:
                    LOG.debug("presence snapshot to a new client failed", exc_info=True)
                    break

    async def _poll_presence(self, *, broadcast: bool) -> None:
        try:
            raw = await self._request("GET", "/presence")
        except ServiceError as exc:
            if exc.code != "HTTP_404":
                raise
            raw = await self._request("GET", "/experts")
        current = normalize_presence(raw)
        changed = [v for k, v in current.items() if self._presence.get(k) != v]
        gone = [k for k in self._presence if k not in current]
        self._presence = current
        if not broadcast:
            return
        for item in changed:
            await self._broadcast(PRESENCE_EVENT, item)
        for name in gone:
            await self._broadcast(PRESENCE_EVENT, {"member_name": name, "online": False, "instances": 0, "machine": ""})

    # ---- background: saved teams -> native 专家团 ------------------------------------------------
    async def _group_loop(self) -> None:
        while True:
            await self._groups_kick.wait()
            await asyncio.sleep(GROUP_SYNC_DEBOUNCE_S)
            self._groups_kick.clear()
            try:
                await self.sync_groups()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.warning("native 专家团 sync failed", exc_info=True)
                await asyncio.sleep(10.0)
                self._groups_kick.set()

    async def _agent_server(self, method: Any, params: dict) -> dict:
        from agent_gateway.routing.e2a_proxy import fetch_agent_unary

        ok, payload = await fetch_agent_unary(
            agent_client=self._services.agent_client, req_method=method, params=params, session_id=None,
            user_id=None, channel_id=getattr(self._channel, "channel_id", "web"), label="expert_bus.groups",
            timeout_seconds=60)
        if not ok:
            raise ServiceError(str(payload.get("error") or payload)[:300], str(payload.get("code") or "AGENT_SERVER"))
        return payload

    async def sync_groups_method(self, _: dict) -> dict:
        """WS plugin.expert_bus.sync_groups: resync the native 专家团 now and report what changed."""
        return await self.sync_groups()

    async def sync_groups(self) -> dict[str, list[str]]:
        """Install/refresh one agent_group per saved team and drop the ones whose team is gone."""
        if self._services is None or getattr(self._services, "agent_client", None) is None:
            return {}
        from e2a.message import ReqMethod

        teams, experts = await asyncio.gather(self._request("GET", "/teams"), self._request("GET", "/experts"))
        teams = [t for t in teams or [] if isinstance(t, dict) and t.get("id")]
        by_agent = {e["agent_id"]: e for e in experts or [] if isinstance(e, dict) and e.get("agent_id")}
        data_dir = os.environ.get("JIUWENSWARM_DATA_DIR") or str(Path.home() / ".jiuwenswarm")
        have = native_groups.installed(Path(data_dir) / ".agent_teams" / "agent_groups" / "local")
        names = native_groups.display_names(teams)
        done: dict[str, list[str]] = {"installed": [], "removed": [], "kept": []}
        wanted = {native_groups.package_id(t["id"]) for t in teams}
        for pid in sorted(set(have) - wanted):
            await self._agent_server(ReqMethod.AGENT_GROUPS_UNINSTALL, {"id": pid})
            done["removed"].append(pid)
        img_dir = HERE / "avatars"
        with tempfile.TemporaryDirectory(prefix="expert-bus-groups-") as tmp:
            for team in teams:
                pkg, digest = native_groups.build(team, by_agent, img_dir, Path(tmp), names[team["id"]])
                pid = pkg.name
                if have.get(pid, ("", ""))[1] == digest:
                    done["kept"].append(pid)
                    continue
                if pid in have:
                    await self._agent_server(ReqMethod.AGENT_GROUPS_UNINSTALL, {"id": pid})
                await self._agent_server(ReqMethod.AGENT_GROUPS_IMPORT_LOCAL, {"path": str(pkg)})
                done["installed"].append(pid)
        if done["installed"] or done["removed"]:
            LOG.info("native 专家团: %s", done)
        return done


async def register_extensions(registry: Any) -> list[ExpertBusPlugin]:
    plugin = ExpertBusPlugin()
    registry.register_application_plugin(plugin)
    return [plugin]

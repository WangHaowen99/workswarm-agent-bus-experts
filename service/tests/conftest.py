"""Fakes for RDC and the Agent Gateway, wired into the service through httpx ASGI transports."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from expertbus_service.app import Services, build_services  # noqa: E402
from expertbus_service.config import Settings  # noqa: E402

PROFILE = "urn:expert-bus:profile:v1"


def card(agent_id: str, name: str, avatar: str, skills: list[tuple[str, str, str]], port: int = 19101,
         description: str = "职责", publisher: str = "团队 A") -> str:
    """skills: (id, chip name, station)."""
    body = {
        "name": agent_id, "description": description, "version": "1.0.0",
        "supportedInterfaces": [{"url": f"http://host.docker.internal:{port}/a2a/jsonrpc/", "protocolBinding": "JSONRPC"}],
        "capabilities": {"streaming": True, "extensions": [{"uri": PROFILE, "params": {
            "display_name": name, "avatar": avatar, "category": "金融", "stream_profile": "expert-bus/stream/v1",
            "publisher": publisher}}]},
        "skills": [{"id": sid, "name": chip, "description": chip, "tags": [f"station:{st}"]} for sid, chip, st in skills],
    }
    return json.dumps(body, ensure_ascii=False)


def cap_card(agent_id: str, name: str, avatar: str, capabilities: list[str], family: str | None = None,
             version: str = "1.0.0", owner: str = "团队 A", station: str | None = None) -> str:
    """A §9.2 card: skills[].id are capability ids; family/owner in the profile params."""
    params: dict[str, Any] = {"display_name": name, "avatar": avatar, "category": "金融",
                              "stream_profile": "expert-bus/stream/v1", "publisher": owner}
    if owner:
        params["owner"] = owner
    if family:
        params["family"] = family
    body = {"name": agent_id, "description": "职责", "version": version,
            "capabilities": {"streaming": True, "extensions": [{"uri": PROFILE, "params": params}]},
            "skills": [{"id": c, "name": c, "description": c, "tags": [f"station:{station}"] if station else []}
                       for c in capabilities]}
    return json.dumps(body, ensure_ascii=False)


def user_token(sub: str, username: str, **claims: Any) -> str:
    """A JWT-shaped login token (the fake RDC knows it by its exact text); ``claims`` such as ``name``."""
    def b64(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj, ensure_ascii=False).encode()).decode().rstrip("=")
    return f"{b64({'alg': 'none'})}.{b64({'sub': sub, 'preferred_username': username, **claims})}.sig"


class FakeRdc:
    def __init__(self) -> None:
        self.cards: dict[str, str] = {}
        self.instances: dict[str, list[dict[str, Any]]] = {}
        self.app = FastAPI()
        self.down = False
        # login token -> {"user_id", "roles", "allowed": set of agent ids}; RDC's invocations:check
        self.users: dict[str, dict[str, Any]] = {}
        self.checks: list[list[str]] = []
        self.operations: list[str] = []

        @self.app.post("/v2/authorization/invocations:check")
        async def check(request: Request) -> JSONResponse:
            body = await request.json()
            token = request.headers.get("x-origin-authorization", "").removeprefix("Bearer ").strip()
            user = self.users.get(token)
            if user is None:
                return JSONResponse({"code": "AUTH_INVALID", "message": "token is not valid"}, 401)
            if request.headers.get("x-user-id") != user["user_id"]:
                return JSONResponse({"code": "AUTH_INVALID", "message": "token subject does not match"}, 401)
            targets = body.get("targetAgentIds") or []
            if not 1 <= len(targets) <= 64:
                return JSONResponse({"code": "INVALID_ARGUMENT"}, 400)
            self.checks.append(list(targets))
            self.operations.append(str(body.get("operation")))
            return JSONResponse({"userId": user["user_id"], "roles": user["roles"], "results": [
                {"agentId": a, "allowed": a in user["allowed"]} for a in targets]})

        @self.app.get("/v2/agents")
        async def agents() -> dict[str, Any]:
            if self.down:
                raise HTTPException(503)
            return {"agents": [{"agentId": a, "card": {"name": a, "rawJson": c}} for a, c in self.cards.items()],
                    "continuationToken": None}

        @self.app.get("/v2/agents/{agent_id}/instances")
        async def instances(agent_id: str) -> dict[str, Any]:
            if agent_id not in self.cards:
                raise HTTPException(404)
            return {"agentId": agent_id, "instances": self.instances.get(agent_id, [])}

    def add(self, agent_id: str, raw: str) -> None:
        self.cards[agent_id] = raw
        self.instances.setdefault(agent_id, [])

    def login(self, sub: str, username: str, roles: list[str], allowed: set[str], **claims: Any) -> str:
        token = user_token(sub, username, **claims)
        self.users[token] = {"user_id": sub, "roles": roles, "allowed": set(allowed)}
        return token

    def up(self, agent_id: str, iid: str, machine: str = "mac-local") -> None:
        self.instances.setdefault(agent_id, []).append(
            {"instanceId": iid, "serviceId": agent_id, "health": "ONLINE", "maxConcurrency": 1, "region": machine})

    def drop(self, iid: str) -> None:
        for items in self.instances.values():
            items[:] = [i for i in items if i["instanceId"] != iid]


class FakeGateway:
    """Token endpoint + /a2a/agents/{id} answering SendStreamingMessage with the stream profile."""

    def __init__(self) -> None:
        self.answers: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.app = FastAPI()

        @self.app.post("/token")
        async def token() -> dict[str, Any]:
            return {"access_token": "tok", "expires_in": 300}

        @self.app.post("/a2a/agents/{agent_id}")
        async def call(agent_id: str, body: dict[str, Any]) -> StreamingResponse:
            text = body["params"]["message"]["parts"][0]["text"]
            self.calls.append((agent_id, text, {}))
            if agent_id not in self.answers:
                raise HTTPException(403, "not granted")
            answer = self.answers[agent_id]

            def frame(result: dict[str, Any]) -> str:
                return "data: " + json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}, ensure_ascii=False) + "\n\n"

            def status(data: dict[str, Any]) -> dict[str, Any]:
                return {"statusUpdate": {"status": {"state": "TASK_STATE_WORKING",
                                                    "message": {"parts": [{"data": data}]}}}}

            async def gen():  # type: ignore[no-untyped-def]
                yield frame(status({"type": "phase", "name": "start", "instance": f"i-{agent_id}", "machine": "mac-local"}))
                yield frame(status({"type": "text", "delta": answer}))
                yield frame({"artifactUpdate": {"artifact": {"name": "answer", "parts": [{"text": answer}]}}})
                yield frame({"statusUpdate": {"status": {"state": "TASK_STATE_COMPLETED"}}})

            return StreamingResponse(gen(), media_type="text/event-stream")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def rdc() -> FakeRdc:
    return FakeRdc()


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def services(tmp_path: Path, rdc: FakeRdc, gateway: FakeGateway) -> Services:
    trials = tmp_path / "trials.json"
    trials.write_text(json.dumps({"分析": {"question": "2025 年净利润多少亿元？", "expect": ["3658.6", ["8.9%", "8.9％"]]}},
                                 ensure_ascii=False), encoding="utf-8")
    caller = {"rdc_url": "http://rdc", "registry_token": "t", "tenant": "expert-bus", "gateway_url": "http://gw",
              "token_url": "http://gw/token", "client_id": "c", "client_secret": "s", "subject": "sub"}
    settings = Settings(caller=caller, state_dir=tmp_path / "state", trials_path=trials, pace=0.0,
                        cards_dir=tmp_path / "cards")
    return build_services(settings, rdc_transport=httpx.ASGITransport(rdc.app),
                          gateway_transport=httpx.ASGITransport(gateway.app), use_recruiter=False)


class Recorder:
    """Collect everything published on the event bus."""

    def __init__(self, s: Services) -> None:
        self.items: list[tuple[str, dict[str, Any]]] = []
        original = s.bus.publish

        def publish(kind: str, data: dict[str, Any]) -> None:
            self.items.append((kind, data))
            original(kind, data)

        s.bus.publish = publish  # type: ignore[method-assign]

    def kinds(self, kind: str) -> list[dict[str, Any]]:
        return [d for k, d in self.items if k == kind]


@pytest.fixture
def events(services: Services) -> Recorder:
    return Recorder(services)


def seed_team_market(rdc: FakeRdc) -> None:
    """The §1 directory, minus a few: two rivals on 分析, chart online, visualizer registered but offline."""
    rdc.add("material", card("material", "资料专家", "Team-2", [("query", "指标查询", "查数")]))
    rdc.add("finance-analyst", card("finance-analyst", "财务分析专家", "Team-3", [("fin-analysis", "财务分析", "分析")]))
    rdc.add("fin-insight", card("fin-insight", "财务洞察专家", "Team-4", [("fin-analysis", "财务分析", "分析")],
                                publisher="团队 B"))
    rdc.add("risk-analyst", card("risk-analyst", "风险分析专家", "Team-4", [("risk", "风险分析", "分析")]))
    rdc.add("chart", card("chart", "图表专家", "Team-6", [("chart", "出图", "图表")]))
    rdc.add("visualizer", card("visualizer", "可视化专家", "Team-3", [("viz", "可视化", "图表")]))
    rdc.add("writer", card("writer", "写作专家", "Team-2", [("write", "撰写", "写作")]))
    rdc.add("numeric-checker", card("numeric-checker", "数值核验员", "Team-3", [("num", "数值核验", "核验")]))
    rdc.add("editor-in-chief", card("editor-in-chief", "主编", "Team-6", [("edit", "统稿", "主编")]))
    for agent in ("material", "finance-analyst", "fin-insight", "risk-analyst", "chart", "writer",
                  "numeric-checker", "editor-in-chief"):
        rdc.up(agent, f"i-{agent}-1")
    rdc.up("finance-analyst", "i-finance-analyst-2", machine="gpu-1")

"""The MCP identity proxy (workswarm/env/mcp_auth_proxy.py) between WorkSwarm and a fake expert-bus service."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from fake_bus import user_jwt

PROXY_FILE = Path(__file__).resolve().parents[2] / "env" / "mcp_auth_proxy.py"


def load_proxy() -> Any:
    spec = importlib.util.spec_from_file_location("mcp_auth_proxy", PROXY_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["mcp_auth_proxy"] = module
    spec.loader.exec_module(module)
    return module


proxy_mod = load_proxy()


class Upstream:
    """A stand-in for the service's /mcp (streamable HTTP) and the identity provider's token endpoint."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []
        self.gate = asyncio.Event()  # the second SSE event of a tool call waits for it
        self.token_calls = 0

    async def mcp(self, request: Request) -> Response:
        body = await request.body()
        self.seen.append({"method": request.method, "path": request.url.path, "query": request.url.query,
                          "headers": dict(request.headers), "body": body})
        if request.method == "DELETE":
            return Response(status_code=200)
        if request.method == "GET":
            async def notices() -> AsyncIterator[bytes]:
                yield b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/x"}\n\n'
            return StreamingResponse(notices(), media_type="text/event-stream", headers={"mcp-session-id": "s-1"})
        message = json.loads(body)
        if "id" not in message:
            return Response(status_code=202)
        if message["method"] == "initialize":
            return JSONResponse({"jsonrpc": "2.0", "id": message["id"], "result": {"protocolVersion": "2025-06-18"}},
                                headers={"mcp-session-id": "s-1"})

        async def events() -> AsyncIterator[bytes]:
            yield b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
            await self.gate.wait()
            done = {"jsonrpc": "2.0", "id": message["id"], "result": {"ok": True}}
            yield f"event: message\ndata: {json.dumps(done, separators=(',', ':'))}\n\n".encode()
        return StreamingResponse(events(), media_type="text/event-stream", headers={"mcp-session-id": "s-1"})

    async def token(self, request: Request) -> Response:
        form = dict((await request.form()).items())
        self.token_calls += 1
        if form.get("refresh_token") == "dead":
            return JSONResponse({"error": "invalid_grant"}, 400)
        return JSONResponse({"access_token": user_jwt("u-wangmin", self.token_calls),
                             "refresh_token": f"rt-{self.token_calls}", "expires_in": 3600})

    def app(self) -> Starlette:
        return Starlette(routes=[Route("/mcp", self.mcp, methods=["GET", "POST", "DELETE"]),
                                 Route("/token", self.token, methods=["POST"])])


@contextlib.asynccontextmanager
async def serving(app: Any) -> AsyncIterator[str]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@contextlib.asynccontextmanager
async def stack(tmp_path: Path, refresh_token: str | None = "rt-0") -> AsyncIterator[tuple[Upstream, str, Path]]:
    up = Upstream()
    async with serving(up.app()) as up_url:
        login = tmp_path / "login.json"
        if refresh_token is not None:
            login.write_text(json.dumps({"token_url": up_url + "/token", "client_id": "expert-bus-login",
                                         "refresh_token": refresh_token, "username": "wangmin",
                                         "user_id": "u-wangmin"}), encoding="utf-8")
        proxy = proxy_mod.AuthProxy(up_url + "/mcp", str(login) if refresh_token is not None else "")
        async with serving(proxy_mod.build_app(proxy)) as proxy_url:
            yield up, proxy_url, login


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, timeout=5)


async def test_requests_and_responses_pass_through_with_the_users_token(tmp_path: Path) -> None:
    async with stack(tmp_path) as (up, url, login), client() as c:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
        r = await c.post(url + "/mcp?x=1", json=init, headers={"Accept": "application/json, text/event-stream",
                                                                "Authorization": "Bearer forged"})
        assert r.status_code == 200 and r.headers["mcp-session-id"] == "s-1"
        assert r.json() == {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
        r = await c.post(url + "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                         headers={"mcp-session-id": "s-1", "mcp-protocol-version": "2025-06-18"})
        assert r.status_code == 202
        r = await c.delete(url + "/mcp", headers={"mcp-session-id": "s-1"})
        assert r.status_code == 200

    first, note, end = up.seen
    assert first["query"] == "x=1" and json.loads(first["body"]) == init
    assert first["headers"]["authorization"] == "Bearer " + user_jwt("u-wangmin", 1)  # replaced, not appended
    assert first["headers"]["accept"] == "application/json, text/event-stream"
    assert note["headers"]["mcp-session-id"] == "s-1" and note["headers"]["mcp-protocol-version"] == "2025-06-18"
    assert end["method"] == "DELETE" and end["headers"]["mcp-session-id"] == "s-1"
    assert up.token_calls == 1  # cached between requests
    assert json.loads(login.read_text())["refresh_token"] == "rt-1"  # rotated token written back


async def test_sse_events_are_relayed_as_they_arrive(tmp_path: Path) -> None:
    async with stack(tmp_path) as (up, url, _), client() as c:
        call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "wait_team"}}
        async with c.stream("POST", url + "/mcp", json=call,
                            headers={"Accept": "application/json, text/event-stream"}) as r:
            assert r.headers["content-type"].startswith("text/event-stream") and r.headers["mcp-session-id"] == "s-1"
            lines = r.aiter_lines()
            got = [await asyncio.wait_for(lines.__anext__(), 2) for _ in range(2)]
            assert got == ["event: message", 'data: {"jsonrpc":"2.0","method":"notifications/progress"}']
            assert not up.gate.is_set()  # the first event arrived while the upstream still held the second
            up.gate.set()
            rest = [line async for line in lines]
        assert 'data: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}' in rest
        async with c.stream("GET", url + "/mcp", headers={"Accept": "text/event-stream",
                                                          "mcp-session-id": "s-1"}) as r:
            assert "notifications/x" in (await r.aread()).decode()


async def test_without_a_login_nothing_is_added(tmp_path: Path) -> None:
    async with stack(tmp_path, refresh_token=None) as (up, url, _), client() as c:
        r = await c.post(url + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert r.status_code == 200
    assert "authorization" not in up.seen[0]["headers"] and up.token_calls == 0


async def test_an_ended_login_is_reported_not_dropped(tmp_path: Path) -> None:
    async with stack(tmp_path, refresh_token="dead") as (up, url, _), client() as c:
        r = await c.post(url + "/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call"})
        assert r.status_code == 200 and r.json()["id"] == 3
        assert r.json()["error"]["message"].startswith("LOGIN_EXPIRED") and "busctl.py login wangmin" in \
            r.json()["error"]["message"]
        r = await c.get(url + "/mcp", headers={"Accept": "text/event-stream"})
        assert r.status_code == 401 and r.json()["error"] == "LOGIN_EXPIRED"
    assert up.seen == []  # nothing reached the service without the person's identity


async def test_only_the_mcp_path_is_forwarded_and_only_on_loopback(tmp_path: Path) -> None:
    async with stack(tmp_path) as (up, url, _), client() as c:
        r = await c.get(url + "/api/plans/g1")
        assert r.status_code == 404
        r = await c.post(url + "/token", data={"refresh_token": "x"})
        assert r.status_code == 404
    assert up.seen == [] and up.token_calls == 0
    assert proxy_mod.LISTEN_HOST == "127.0.0.1"
    with pytest.raises(ValueError):
        proxy_mod.AuthProxy("ftp://x/mcp")

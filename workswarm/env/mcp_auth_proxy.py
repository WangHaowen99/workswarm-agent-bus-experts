"""Local MCP identity proxy: WorkSwarm -> this proxy -> expert-bus service /mcp (contracts §9.3).

WorkSwarm's expert-bus MCP server URL points here. Requests and responses pass
through unchanged -- streamable HTTP JSON and SSE bodies, ``Mcp-Session-Id``
and the other headers, GET streams, DELETE -- except for one header added
upstream: ``Authorization: Bearer <login token of the person using this
WorkSwarm>``, so the service knows who starts a task and can check what that
person may use. The token comes from the same login file and refresh logic as
the agentbus member provider (``AGENTBUS_USER_LOGIN``, written by
``busctl.py login <user>``). Without a login file nothing is added. An ended
login is an error, never a silent call without identity.

    python workswarm/env/mcp_auth_proxy.py --port 27105 --upstream http://127.0.0.1:18300/mcp

Only the upstream's MCP path is forwarded, and only on 127.0.0.1: whoever can
reach the port acts as the logged-in person.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import logging
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

import anyio
import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

LOG = logging.getLogger("mcp_auth_proxy")
LISTEN_HOST = "127.0.0.1"
PROVIDER_A2A = Path(__file__).resolve().parents[1] / "provider" / "agentbus_harness" / "a2a.py"
# Hop-by-hop headers (RFC 9110 §7.6.1) and the ones the HTTP client sets itself.
HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
                        "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length"})
METHODS = ["GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS", "HEAD"]


def load_provider_a2a() -> ModuleType:
    """The member provider's a2a module (UserTokenCache), loaded by path: its package imports openJiuwen."""
    name = "agentbus_harness_a2a"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PROVIDER_A2A)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


a2a = load_provider_a2a()


class AuthProxy:
    def __init__(self, upstream: str, login: str = "") -> None:
        parts = urlsplit(upstream)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"upstream must be an http(s) URL: {upstream!r}")
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.path = (parts.path or "/").rstrip("/") or "/"
        # Read timeout off: SSE streams stay open, and leader tools such as wait_team block for minutes.
        self.http = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(10.0, read=None, pool=None))
        self.tokens = a2a.UserTokenCache.shared(login) if login else None

    def serves(self, path: str) -> bool:
        return path == self.path or path.startswith(self.path.rstrip("/") + "/")

    async def aclose(self) -> None:
        await self.http.aclose()

    async def handle(self, request: Request) -> Response:
        if not self.serves(request.url.path):
            return JSONResponse({"error": "NOT_FOUND", "message": f"only {self.path} is forwarded"}, 404)
        body = await request.body()
        headers = [(k, v) for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP]
        if self.tokens is not None:
            try:
                token = await self.tokens.get(self.http)
            except a2a.GatewayError as exc:
                return self.login_failed(request.method, body, exc)
            headers = [(k, v) for k, v in headers if k.lower() != "authorization"]
            headers.append(("authorization", "Bearer " + token))
        url = self.origin + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        upstream = self.http.build_request(request.method, url, headers=headers, content=body)
        try:
            response = await self.http.send(upstream, stream=True)
        except httpx.HTTPError as exc:
            LOG.warning("upstream %s unreachable: %s", self.origin, type(exc).__name__)
            return JSONResponse({"error": "UPSTREAM_UNAVAILABLE",
                                 "message": f"expert-bus service unreachable: {type(exc).__name__}"}, 502)

        async def relay() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_raw():  # as received: SSE events go out one by one
                    yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await response.aclose()

        out = StreamingResponse(relay(), status_code=response.status_code)
        out.raw_headers = [(k, v) for k, v in response.headers.raw
                           if k.decode("latin-1").lower() not in HOP_BY_HOP - {"content-length"}]
        return out

    def login_failed(self, method: str, body: bytes, exc: Any) -> Response:
        """The login cannot give a token: tell the caller why instead of calling without identity."""
        who = self.tokens.username if self.tokens is not None else ""
        if exc.code == "LOGIN_EXPIRED":
            text = (f"LOGIN_EXPIRED: 发起人 {who} 的 Agent Bus 登录已失效，"
                    f"请重新运行 busctl.py login {who or '<用户名>'}")
        else:
            text = f"{exc.code}: 暂时取不到发起人 {who} 的登录令牌，请稍后再试"
        LOG.warning("no token for %s: %s", who or "the login", exc.code)
        if method == "POST":
            try:
                message = json.loads(body)
            except ValueError:
                message = None
            if isinstance(message, dict) and "id" in message and "method" in message:
                # a JSON-RPC request: answer it, so the MCP client shows the reason to the leader
                return JSONResponse({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32001, "message": text}})
        return JSONResponse({"error": exc.code, "message": text}, 401 if exc.code == "LOGIN_EXPIRED" else 503)


def build_app(proxy: AuthProxy) -> Starlette:
    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        yield
        await proxy.aclose()

    return Starlette(routes=[Route("/{path:path}", proxy.handle, methods=METHODS)], lifespan=lifespan)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--upstream", default=os.environ.get("EXPERT_BUS_MCP_UPSTREAM", "http://127.0.0.1:18300/mcp"),
                   help="the expert-bus service's MCP URL")
    p.add_argument("--login", default=os.environ.get("AGENTBUS_USER_LOGIN", ""),
                   help="login file from busctl.py login (default AGENTBUS_USER_LOGIN; empty = add nothing)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.login and not Path(args.login).expanduser().is_file():
        raise SystemExit(f"login file {args.login} not found; run busctl.py login <user> or unset AGENTBUS_USER_LOGIN")
    proxy = AuthProxy(args.upstream, args.login)
    LOG.info("MCP %s%s via %s:%d, as %s", proxy.origin, proxy.path, LISTEN_HOST, args.port,
             proxy.tokens.username if proxy.tokens is not None else "no login (no Authorization added)")
    uvicorn.run(build_app(proxy), host=LISTEN_HOST, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

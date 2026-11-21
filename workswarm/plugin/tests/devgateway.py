"""A stand-in for the WorkSwarm Gateway, enough to run the plugin page for real.

Loads extension.py the way the Gateway does (register_extensions, initialize,
bind_web_channel), serves frontend/dist and a /ws speaking the Gateway frame
protocol ({type:"req"} → {type:"res"}, broadcasts as {type:"event"}). With the
expert-bus service on 127.0.0.1:18300 this shows the page on live data:

    .venv/bin/python workswarm/plugin/tests/devgateway.py --port 18397
    open http://127.0.0.1:18397/index.html          (add ?embed=1 for the tab)

Needs starlette, uvicorn, websockets, httpx. When the WorkSwarm SDK is not
importable a minimal stub of jiuwenswarm.extensions.sdk is installed.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PLUGIN = Path(__file__).resolve().parents[1]


def install_sdk_stub() -> None:
    try:
        import jiuwenswarm.extensions.sdk  # noqa: F401
        return
    except ImportError:
        pass

    @dataclass(frozen=True)
    class FrontendContribution:
        id: str
        nav_key: str
        title: str
        title_i18n_key: str = ""
        render_mode: str = "iframe"
        component: str = ""
        entrypoint: str = ""
        position: int = 100

    class ApplicationPluginExtension:
        plugin_id = ""

    sdk = types.ModuleType("jiuwenswarm.extensions.sdk")
    sdk.FrontendContribution = FrontendContribution
    sdk.ApplicationPluginExtension = ApplicationPluginExtension
    for name in ("jiuwenswarm", "jiuwenswarm.extensions"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["jiuwenswarm.extensions.sdk"] = sdk


def load_extension() -> Any:
    install_sdk_stub()
    spec = importlib.util.spec_from_file_location("expert_bus_extension", PLUGIN / "extension.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Channel:
    """The parts of the Gateway web channel a plugin uses."""

    def __init__(self) -> None:
        self.methods: dict[str, Any] = {}
        self.clients: set[Any] = set()
        self.events: list[tuple[str, dict]] = []

    def register_method(self, method: str, handler: Any, *, local_only: bool = False) -> None:
        del local_only
        self.methods[method] = handler

    async def send_response(self, ws: Any, req_id: str, *, ok: bool, payload: Any = None, error: str | None = None,
                            code: str | None = None) -> None:
        frame = {"type": "res", "id": req_id, "ok": ok, "payload": payload or {}}
        if not ok:
            frame.update(error=error or "request failed", code=code)
        await ws.send_text(json.dumps(frame, ensure_ascii=False))

    async def send_event(self, ws: Any, event: str, payload: dict, **_: Any) -> None:
        await ws.send_text(json.dumps({"type": "event", "event": event, "payload": payload}, ensure_ascii=False))

    async def broadcast_event(self, event: str, payload: dict, **_: Any) -> None:
        self.events.append((event, payload))
        frame = json.dumps({"type": "event", "event": event, "payload": payload}, ensure_ascii=False)
        for ws in list(self.clients):
            try:
                await ws.send_text(frame)
            except Exception:
                self.clients.discard(ws)


def build_app(channel: Channel, plugin: Any):
    from starlette.applications import Starlette
    from starlette.routing import Mount, WebSocketRoute
    from starlette.staticfiles import StaticFiles
    from starlette.websockets import WebSocket, WebSocketDisconnect

    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        channel.clients.add(ws)
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                handler = channel.methods.get(msg.get("method"))
                if msg.get("type") != "req" or handler is None:
                    await channel.send_response(ws, msg.get("id", ""), ok=False, error="unknown method", code="NOT_FOUND")
                    continue
                asyncio.create_task(handler(ws, msg["id"], msg.get("params") or {}, None))
        except WebSocketDisconnect:
            pass
        finally:
            channel.clients.discard(ws)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Any):
        await plugin.initialize({})
        plugin.bind_web_channel(channel, None)
        yield
        await plugin.shutdown()

    return Starlette(routes=[WebSocketRoute("/ws", ws_endpoint),
                             Mount("/", StaticFiles(directory=PLUGIN / "frontend" / "dist", html=True))],
                     lifespan=lifespan)


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18397)
    args = ap.parse_args()
    module = load_extension()
    plugins = asyncio.run(module.register_extensions(types.SimpleNamespace(register_application_plugin=lambda p: None)))
    uvicorn.run(build_app(Channel(), plugins[0]), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

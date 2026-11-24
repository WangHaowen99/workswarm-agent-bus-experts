"""A real local HTTP server standing in for Keycloak, the Gateway, the expert-bus service and RDC.

Each Gateway call pops the next script; a script is a list of steps:

    ("frame", dict)          one SSE frame (``event: jsonrpc``)
    ("sleep", seconds)
    ("break",)               drop the TCP connection mid-stream
    ("hold",)                keep the stream open until the client goes away
    ("reply", status, dict)  a plain JSON body instead of a stream
"""

from __future__ import annotations

import asyncio
import base64
import json
import urllib.parse
from typing import Any

COMPLETED = "TASK_STATE_COMPLETED"


def user_jwt(sub: str, n: int) -> str:
    """An unsigned JWT-shaped user token (the provider only reads its subject)."""
    def seg(d: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'none'})}.{seg({'sub': sub, 'preferred_username': 'wangmin', 'n': n})}.x"


def status(event: dict[str, Any] | None = None, state: str = "TASK_STATE_WORKING", text: str = "") -> dict[str, Any]:
    st: dict[str, Any] = {"state": state}
    parts = [{"data": event}] if event else ([{"text": text}] if text else [])
    if parts:
        st["message"] = {"messageId": "m", "role": "ROLE_AGENT", "parts": parts}
    return {"jsonrpc": "2.0", "id": "1", "result": {"statusUpdate": {"taskId": "rt-1", "contextId": "c", "status": st}}}


def artifact(text: str, result: dict[str, Any] | None = None) -> dict[str, Any]:
    parts: list[dict[str, Any]] = [{"text": text}]
    if result is not None:
        parts.append({"data": {"type": "result", **result}})
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "result": {
            "artifactUpdate": {
                "taskId": "rt-1",
                "artifact": {"artifactId": "a1", "name": "answer", "parts": parts},
                "lastChunk": True,
            }
        },
    }


def submitted() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "result": {"task": {"id": "rt-1", "status": {"state": "TASK_STATE_SUBMITTED"}}},
    }


def start(instance: str | None = "i-a", machine: str = "m1") -> tuple[str, dict[str, Any]]:
    event = {"type": "phase", "name": "start", "machine": machine}
    if instance:
        event["instance"] = instance
    return ("frame", status(event))


def run(
    instance: str | None = "i-a",
    answer: tuple[str, ...] = ("收到：", "你好", "。"),
    result: dict[str, Any] | None = None,
    tool_result: str = "你好",
) -> list[tuple[Any, ...]]:
    """A complete expert stream in the shape the demo expert produces."""
    steps: list[tuple[Any, ...]] = [("frame", submitted()), ("frame", status()), start(instance)]
    steps += [("frame", status({"type": "reasoning", "delta": d})) for d in ("先确认问题，", "再查数据。")]
    steps += [
        ("frame", status({"type": "tool_start", "id": "t1", "name": "echo", "args": {"q": "你好"}})),
        ("frame", status({"type": "tool_end", "id": "t1", "name": "echo", "ok": True, "result": tool_result})),
        ("frame", status({"type": "unknown_kind", "x": 1})),
    ]
    steps += [("frame", status({"type": "text", "delta": d})) for d in answer]
    steps += [("frame", artifact("".join(answer), result)), ("frame", status(state=COMPLETED))]
    return steps


class FakeBus:
    def __init__(self) -> None:
        self.scripts: list[list[tuple[Any, ...]]] = []
        self.calls: list[dict[str, Any]] = []
        self.token_calls = 0
        self.token_forms: list[dict[str, str]] = []
        # Successive answers of the presence probe; the last one sticks.
        self.online: list[list[str]] = [["i-a"]]
        self.resolve_calls = 0
        self.activity: list[dict[str, Any]] = []
        self.client_gone = asyncio.Event()
        self.held = asyncio.Event()
        self.url = ""
        self._server: asyncio.AbstractServer | None = None
        # expert-bus service rulings (contracts §4.2): scripted claim answers, then "run" with a fresh call id
        self.rulings: list[dict[str, Any]] = []
        self.control: list[tuple[str, dict[str, Any]]] = []  # (path, body) of every claim / call report
        self.commit_reply: dict[str, Any] = {"ok": True, "board": []}
        self.control_down = False
        self._calls = 0
        # GetTask answers, in order; the last one sticks. Default: the Gateway cannot find the owner.
        self.get_tasks: list[tuple[int, dict[str, Any]]] = []
        self.get_task_calls: list[dict[str, Any]] = []

    async def __aenter__(self) -> FakeBus:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_: Any) -> None:
        assert self._server is not None
        self._server.close()

    def caller(self) -> dict[str, str]:
        return {
            "gateway_url": self.url,
            "token_url": self.url + "/token",
            "client_id": "c",
            "client_secret": "s3cret",
            "subject": "user-1",
            "rdc_url": self.url,
            "registry_token": "r",
            "tenant": "t",
        }

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
            body = await reader.readexactly(int(headers.get("content-length") or 0))
            await self._route(method, path, headers, body, reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            if not writer.transport.is_closing():
                writer.close()

    async def _json(self, writer: asyncio.StreamWriter, status_code: int, payload: Any) -> None:
        raw = json.dumps(payload).encode()
        writer.write(
            f"HTTP/1.1 {status_code} X\r\nContent-Type: application/json\r\nContent-Length: {len(raw)}\r\n"
            f"Connection: close\r\n\r\n".encode()
            + raw
        )
        await writer.drain()

    async def _route(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if path == "/token":
            self.token_calls += 1
            form = dict(urllib.parse.parse_qsl(body.decode()))
            self.token_forms.append(form)
            if form.get("grant_type") == "refresh_token":
                # A user login: "dead" is a refresh token the identity provider no longer accepts.
                if form.get("refresh_token") == "dead":
                    await self._json(writer, 400, {"error": "invalid_grant"})
                    return
                await self._json(writer, 200, {"access_token": user_jwt("u-wangmin", self.token_calls),
                                               "refresh_token": f"rt-{self.token_calls}", "expires_in": 3600})
                return
            await self._json(writer, 200, {"access_token": f"tok-{self.token_calls}", "expires_in": 3600})
            return
        if path == "/api/activity":
            self.activity.append(json.loads(body))
            await self._json(writer, 200, {"ok": True})
            return
        if path.startswith("/api/resolve/"):
            self.resolve_calls += 1
            ids = self.online[0] if len(self.online) == 1 else self.online.pop(0)
            # "i-x!" lists i-x as known but offline, the way the service keeps dropped instances.
            instances = [{"instance_id": i.rstrip("!"), "online": not i.endswith("!")} for i in ids]
            await self._json(writer, 200, {"online": sum(x["online"] for x in instances), "instances": instances})
            return
        if path.startswith("/api/claims") or path.startswith("/api/calls/"):
            await self._control(path, json.loads(body or b"{}"), writer)
            return
        if path.startswith("/a2a/agents/") and json.loads(body or b"{}").get("method") == "GetTask":
            self.get_task_calls.append({"path": path, "body": json.loads(body)})
            code, payload = (self.get_tasks[0] if len(self.get_tasks) == 1 else self.get_tasks.pop(0)) if self.get_tasks \
                else (200, {"jsonrpc": "2.0", "id": "1", "error": {"code": -32001, "message": "cannot establish the owner of task rt-1"}})
            await self._json(writer, code, payload)
            return
        if path.startswith("/a2a/agents/"):
            self.calls.append({"path": path, "headers": headers, "body": json.loads(body or b"{}")})
            await self._stream(self.scripts.pop(0), reader, writer)
            return
        await self._json(writer, 404, {"error": "not found"})

    def ruling(self, **extra: Any) -> dict[str, Any]:
        self._calls += 1
        return {"plan_id": "g1a2b3c", "node_id": "data-material", "decision": "run", "call_id": f"c-{self._calls}",
                "attempt": self._calls, "brief": f"# 应收账款分析\n\n（服务给的说明 {self._calls}）", **extra}

    async def _control(self, path: str, body: dict[str, Any], writer: asyncio.StreamWriter) -> None:
        if self.control_down:
            await self._json(writer, 503, {"detail": "down"})
            return
        self.control.append((path, body))
        if path == "/api/claims":
            await self._json(writer, 200, self.rulings.pop(0) if self.rulings else self.ruling())
        elif path.endswith("/commit"):
            await self._json(writer, 200, self.commit_reply)
        elif path.endswith("/lost"):
            if body.get("reason") == "unknown":
                await self._json(writer, 200, {"decision": "stop", "reason": "unknown", "message": "结果不明，不重发。"})
            else:
                await self._json(writer, 200, self.ruling())
        else:
            await self._json(writer, 200, {"ok": True})

    def reports(self, kind: str) -> list[tuple[str, dict[str, Any]]]:
        return [(p, b) for p, b in self.control if p.endswith("/" + kind) or (kind == "claims" and p == "/api/claims")]

    async def _stream(
        self, script: list[tuple[Any, ...]], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if script and script[0][0] == "reply":
            await self._json(writer, script[0][1], script[0][2])
            return
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream;charset=UTF-8\r\n"
            b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
        )
        for step in script:
            if step[0] == "frame":
                chunk = f"event: jsonrpc\ndata: {json.dumps(step[1], ensure_ascii=False)}\n\n".encode()
                writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                await writer.drain()
            elif step[0] == "sleep":
                await asyncio.sleep(step[1])
            elif step[0] == "break":
                writer.transport.abort()
                return
            elif step[0] == "hold":
                self.held.set()
                try:
                    while await reader.read(1024):
                        pass
                except ConnectionError:
                    pass  # unread data in the client's buffer turns its close into a reset
                self.client_gone.set()
                return
        writer.write(b"0\r\n\r\n")
        await writer.drain()

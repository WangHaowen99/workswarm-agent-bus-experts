"""Run one streaming A2A expert and keep it registered on the Agent Bus.

    python -m expertbus_expert.host --role material --port 19111 \
        --bus .local/bus/expert.json --advertise-host host.docker.internal --machine mac-local

The role produces stream-profile events (see stream_profile.py); this module
turns them into A2A status updates and a final "answer" artifact, enforces the
instance's max concurrency, and runs the registrar next to the server.

stdout carries one JSON line per lifecycle step, read by the node agent:
starting → loading → serving → registered → heartbeat (… deregistered).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
from pathlib import Path
from typing import Any, Callable

import uvicorn
from a2a.helpers.proto_helpers import new_message, new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import TaskUpdater
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import (AgentCapabilities, AgentCard, AgentExtension, AgentInterface, AgentSkill, Part,
                       TaskState)
from fastapi import FastAPI

from .caller import Caller, CallerRejected, CallerVerifier
from .registrar import Registration
from .roles import Role, load_role
from .stream_profile import PROFILE, PROFILE_EXTENSION, to_value

LOG = logging.getLogger("expertbus.host")
RPC_PATH = "/a2a/jsonrpc/"


class ExpertExecutor(AgentExecutor):
    """Bridge a Role's event stream onto the A2A event queue."""

    def __init__(self, role: Role, max_concurrency: int, machine: str = "",
                 instance: Callable[[], str | None] = lambda: None,
                 verifier: CallerVerifier | None = None) -> None:
        self.role = role
        self.slots = asyncio.Semaphore(max_concurrency)
        self.machine = machine
        self.instance = instance
        self.verifier = verifier

    async def _caller(self, context: RequestContext) -> Caller | None:
        """The verified caller for roles that need one (raises CallerRejected), else None."""
        if not self.role.requires_caller:
            return None
        if self.verifier is None:
            raise CallerRejected("IDENTITY_UNCONFIGURED", "本专家没有配置身份核验")
        state = context.call_context.state if context.call_context is not None else {}
        # The A2A contextId names the caller's conversation (expert-bus: the graph node, contracts §9.7);
        # passing it on ties this check's audit record to the Gateway's record of the same call.
        return await self.verifier.verify((state or {}).get("headers") or {},
                                          conversation_id=getattr(context, "context_id", None) or "")

    async def _emit(self, updater: TaskUpdater, task: Any, event: dict[str, Any]) -> None:
        await updater.update_status(
            TaskState.TASK_STATE_WORKING,
            message=new_message([Part(data=to_value(event))], task_id=task.id, context_id=task.context_id),
            metadata={"profile": PROFILE},
        )

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        try:
            caller = await self._caller(context)
        except CallerRejected as exc:
            LOG.info("task %s rejected: %s", task.id, exc.code)
            await updater.reject(new_message([Part(text=f"{exc.code}: {exc}")]))
            return
        if self.slots.locked():
            LOG.info("task %s rejected: busy", task.id)
            await updater.reject(new_message([Part(text="BUSY: all slots of this instance are in use")]))
            return
        async with self.slots:
            started = asyncio.get_running_loop().time()
            LOG.info("task %s start: %s", task.id, context.get_user_input()[:60].replace("\n", " "))
            await updater.start_work()
            model = getattr(self.role, "model_name", lambda: "")()
            await self._emit(updater, task, {"type": "phase", "name": "start", "instance": self.instance() or "",
                                             "machine": self.machine, "model": model})
            text: list[str] = []
            result: dict[str, Any] | None = None
            try:
                kwargs = {"caller": caller} if self.role.requires_caller else {}
                async for event in self.role.run(context.get_user_input(), context.metadata, **kwargs):
                    kind = event.get("type")
                    if kind == "final":
                        result = event.get("result")
                        if event.get("text") is not None:
                            text = [event["text"]]
                        continue
                    if kind == "phase" and event.get("name") == "start":
                        continue  # the host already sent it
                    if kind == "text":
                        text.append(event.get("delta", ""))
                    await self._emit(updater, task, event)
            except Exception as exc:  # report, don't hang the caller
                LOG.exception("role %s failed", self.role.agent_id)
                await updater.failed(new_message([Part(text=f"{type(exc).__name__}: {str(exc)[:300]}")],
                                                 task_id=task.id, context_id=task.context_id))
                return
            parts = [Part(text="".join(text))]
            if result is not None:
                parts.append(Part(data=to_value({"type": "result", **result})))
            await updater.add_artifact(parts, name="answer", last_chunk=True)
            await updater.complete()
            LOG.info("task %s done in %.1fs", task.id, asyncio.get_running_loop().time() - started)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task is not None:
            await TaskUpdater(event_queue, context.current_task.id, context.current_task.context_id).cancel()


def profile_params(role: Role, max_concurrency: int) -> dict[str, Any]:
    """The profile extension's params (contracts §2, §9.2): display, owning team, family, capacity."""
    return {"display_name": role.display_name, "avatar": role.avatar, "category": role.category,
            "stream_profile": PROFILE, "publisher": role.publisher, "owner": role.publisher,
            "family": role.family, "contact": role.contact, "max_concurrency": max_concurrency}


def build_card(role: Role, url: str, max_concurrency: int = 1) -> AgentCard:
    # RDC requires card.name == agentId; the human-facing profile rides in an extension.
    from google.protobuf import struct_pb2
    params = struct_pb2.Struct()
    params.update(profile_params(role, max_concurrency))
    return AgentCard(
        name=role.agent_id,
        description=role.description,
        version=role.version,
        supported_interfaces=[AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=True, push_notifications=False, extensions=[
            AgentExtension(uri=PROFILE_EXTENSION, description="expert-bus display profile", params=params)]),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[AgentSkill(id=s["id"], name=s["name"], description=s["description"], tags=s.get("tags", []))
                for s in role.skills],
    )


def card_json(card: AgentCard) -> dict[str, Any]:
    from google.protobuf import json_format
    return json_format.MessageToDict(card)


def build_app(role: Role, card: AgentCard, max_concurrency: int, machine: str = "",
              instance: Callable[[], str | None] = lambda: None,
              verifier: CallerVerifier | None = None) -> FastAPI:
    handler = DefaultRequestHandler(agent_executor=ExpertExecutor(role, max_concurrency, machine, instance, verifier),
                                    task_store=InMemoryTaskStore(), agent_card=card)
    app = FastAPI()

    @app.middleware("http")
    async def default_a2a_version(request, call_next):  # type: ignore[no-untyped-def]
        # The Agent Gateway forwards only its own header allow-list, so the
        # caller's A2A-Version never arrives; a missing header would make the
        # SDK treat the call as 0.3. Gateway method names are 1.0 (SendStreamingMessage).
        if request.url.path.startswith("/a2a") and "a2a-version" not in request.headers:
            request.scope["headers"] = [*request.scope["headers"], (b"a2a-version", b"1.0")]
        return await call_next(request)

    app.router.routes.extend(create_agent_card_routes(agent_card=card, card_url="/.well-known/agent-card.json"))
    app.router.routes.extend(create_jsonrpc_routes(request_handler=handler, rpc_url=RPC_PATH))

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "agent": role.agent_id}

    return app


async def main_async(args: argparse.Namespace) -> None:
    bus = json.loads(Path(args.bus).read_text(encoding="utf-8"))
    role = load_role(args.role, args.config, model=args.model, index=args.index)
    stop = asyncio.Event()

    def report(state: str, info: dict[str, Any]) -> None:
        line = {"agent": role.agent_id, "state": state, **info}
        print(json.dumps(line, ensure_ascii=False), flush=True)

    report("starting", {"port": args.port, "machine": args.machine})
    report("loading", {})
    started = asyncio.get_running_loop().time()
    await role.load()
    load_seconds = round(asyncio.get_running_loop().time() - started, 2)
    url = f"http://{args.advertise_host}:{args.port}{RPC_PATH}"
    card = build_card(role, url, args.max_concurrency)
    reg_box: dict[str, Registration] = {}
    verifier = (CallerVerifier(bus["rdc_url"], bus["tenant"], role.agent_id) if role.requires_caller else None)
    app = build_app(role, card, args.max_concurrency, args.machine,
                    lambda: reg_box["reg"].instance_id if "reg" in reg_box else None, verifier)

    reg = Registration(rdc_url=bus["rdc_url"], registry_token=bus["registry_token"], tenant=bus["tenant"],
                       agent_id=role.agent_id, address=args.advertise_host, port=args.port, endpoint_path=RPC_PATH,
                       card=card_json(card), max_concurrency=args.max_concurrency, region=args.machine,
                       on_state=report)
    reg_box["reg"] = reg
    server = uvicorn.Server(uvicorn.Config(app, host=args.bind, port=args.port, log_level="warning"))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def serve() -> None:
        await server.serve()
        stop.set()

    serving = asyncio.create_task(serve())
    while not server.started and not serving.done():
        await asyncio.sleep(0.05)
    report("serving", {"url": url, "load_seconds": load_seconds})
    registrar = asyncio.create_task(reg.run(stop))
    await stop.wait()
    server.should_exit = True
    await asyncio.gather(serving, registrar, return_exceptions=True)
    if verifier is not None:
        await verifier.aclose()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--role", required=True)
    p.add_argument("--config", help="role config JSON (optional)")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--advertise-host", default="host.docker.internal",
                   help="address the Gateway uses to reach this instance")
    p.add_argument("--machine", default="local", help="machine label reported to RDC as region")
    p.add_argument("--max-concurrency", type=int, default=1)
    p.add_argument("--model", help="model name (default: EXPERT_MODEL, then MODEL_NAME in models.env)")
    p.add_argument("--index", help="page index JSON (default ~/.cache/expert-bus/data/icbc-2025/pages.json)")
    p.add_argument("--bus", required=True, help="bus client config JSON (rdc_url, registry_token, tenant)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per heartbeat is noise
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()

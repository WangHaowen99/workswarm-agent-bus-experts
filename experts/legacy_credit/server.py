"""信贷记录专家 (credit-records): the credit approval system behind its own thin A2A interface.

This is not an expert-bus expert host. It stands for an existing system that a
team puts on the bus by adding an A2A layer (a2a-sdk) in front of it. It does
not register itself: expert-bus connects it (``POST /api/connect`` with its
card URL), registers it in RDC and keeps it alive while the card answers.

    cd experts && python -m legacy_credit --port 19310 --bus ../.local/bus/expert.json \\
        --advertise-host host.docker.internal

Every call is verified like any per-user expert (contracts §8): the headers the
Agent Gateway forwards are checked with RDC, and the answer only covers the
caller's scope (ledger.py). No model is involved.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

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
from google.protobuf import json_format, struct_pb2

from expertbus_expert.caller import CallerRejected, CallerVerifier
from expertbus_expert.stream_profile import PROFILE, PROFILE_EXTENSION, to_value

from .ledger import CreditLedger, Scope

LOG = logging.getLogger("legacy_credit")
AGENT_ID = "credit-records"
RPC_PATH = "/a2a/jsonrpc/"
OWNER = "信贷管理部"
# The capability this system offers, as named in the platform catalog (contracts §9.1).
CAPABILITY = ("credit.history@1", "查历史审批记录")
HISTORY_COLUMNS = ("日期", "业务", "金额（万元）", "期限（月）", "担保方式", "结论", "审批层级", "条件与说明")
SUMMARY_COLUMNS = ("客户", "经办", "首次授信", "最近一次", "最近结论", "审批次数", "否决次数")


def build_card(url: str, max_concurrency: int = 4) -> AgentCard:
    params = struct_pb2.Struct()
    params.update({"display_name": "信贷记录专家", "avatar": "Team-3", "category": "查数",
                   "stream_profile": PROFILE, "publisher": OWNER, "owner": OWNER, "family": AGENT_ID,
                   "contact": "credit-desk@example.com", "max_concurrency": max_concurrency})
    return AgentCard(
        name=AGENT_ID,
        description="信贷管理部授信审批系统：按调用者的数据范围查对公客户历年的授信审批记录。",
        version="1.0.0",
        supported_interfaces=[AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=True, push_notifications=False, extensions=[
            AgentExtension(uri=PROFILE_EXTENSION, description="expert-bus display profile", params=params)]),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        skills=[AgentSkill(id=CAPABILITY[0], name=CAPABILITY[1],
                           description="按客户查历年授信审批：金额、期限、担保、结论与条件", tags=[])],
    )


def _table(columns: tuple[str, ...], rows: list[tuple[Any, ...]]) -> str:
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def render(ledger: CreditLedger, scope: Scope, asked: str, customers: list[dict[str, Any]]) -> str:
    records = sum(len(c.get("approvals", [])) for c in customers)
    head = (f"数据范围：{scope.who}（{scope.label}），{ledger.system} {ledger.as_of}，"
            f"{asked}共 {len(customers)} 户、{records} 条审批记录。")
    if not customers:
        return head + ("\n\n查不到这个客户的审批记录，或者它不在你的数据范围内。" if asked == "指定客户" else "")
    if asked == "全部客户":
        rows = []
        for c in customers:
            a = c.get("approvals", [])
            rows.append((c["name"], ledger.staff_name(c.get("manager", "")), a[0]["date"] if a else "",
                         a[-1]["date"] if a else "", a[-1]["decision"] if a else "", len(a),
                         sum(1 for x in a if x["decision"] == "否决")))
        return head + "\n\n" + _table(SUMMARY_COLUMNS, rows)
    parts = [head]
    for c in customers:
        rows = [(a["date"], a["kind"], f"{a['amount']:,}", a["term_months"], a["guarantee"], a["decision"],
                 a["level"], a.get("note") or "—") for a in c.get("approvals", [])]
        parts.append(f"### {c['name']}（经办：{ledger.staff_name(c.get('manager', ''))}）\n\n"
                     + _table(HISTORY_COLUMNS, rows))
    return "\n\n".join(parts)


class CreditExecutor(AgentExecutor):
    def __init__(self, ledger: CreditLedger, verifier: CallerVerifier | None, machine: str = "",
                 max_concurrency: int = 4) -> None:
        self.ledger = ledger
        self.verifier = verifier
        self.machine = machine
        self.slots = asyncio.Semaphore(max_concurrency)

    async def _emit(self, updater: TaskUpdater, task: Any, event: dict[str, Any]) -> None:
        await updater.update_status(
            TaskState.TASK_STATE_WORKING,
            message=new_message([Part(data=to_value(event))], task_id=task.id, context_id=task.context_id),
            metadata={"profile": PROFILE})

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        try:
            if self.verifier is None:
                raise CallerRejected("IDENTITY_UNCONFIGURED", "本专家没有配置身份核验")
            state = context.call_context.state if context.call_context is not None else {}
            caller = await self.verifier.verify((state or {}).get("headers") or {},
                                                conversation_id=getattr(context, "context_id", None) or "")
        except CallerRejected as exc:
            LOG.info("task %s rejected: %s", task.id, exc.code)
            await updater.reject(new_message([Part(text=f"{exc.code}: {exc}")]))
            return
        if self.slots.locked():
            await updater.reject(new_message([Part(text="BUSY: all slots of this instance are in use")]))
            return
        async with self.slots:
            await updater.start_work()
            await self._emit(updater, task, {"type": "phase", "name": "start", "instance": "",
                                             "machine": self.machine, "model": ""})
            question = context.get_user_input()
            scope = self.ledger.scope(caller.username, caller.user_id, caller.roles)
            asked, customers = self.ledger.history(question, scope)
            records = [{"customer": c["name"], **{k: a[k] for k in ("date", "kind", "amount", "decision")}}
                       for c in customers for a in c.get("approvals", [])]
            cid = "call_" + uuid.uuid4().hex[:12]
            await self._emit(updater, task, {"type": "tool_start", "id": cid, "name": "query_credit_system",
                                             "args": {"query": asked, "caller": scope.who, "scope": scope.label}})
            await self._emit(updater, task, {"type": "tool_end", "id": cid, "name": "query_credit_system",
                                             "ok": True, "result": f"{scope.label}：{len(customers)} 户、"
                                                                   f"{len(records)} 条审批记录"})
            text = render(self.ledger, scope, asked, customers)
            await self._emit(updater, task, {"type": "text", "delta": text})
            result = {"type": "result", "role": AGENT_ID, "station": "查数", "query": asked, "scope": scope.label,
                      "caller": scope.who, "as_of": self.ledger.as_of,
                      "customers": [c["name"] for c in customers], "records": records}
            await updater.add_artifact([Part(text=text), Part(data=to_value(result))], name="answer",
                                       last_chunk=True)
            await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task is not None:
            await TaskUpdater(event_queue, context.current_task.id, context.current_task.context_id).cancel()


def build_app(card: AgentCard, executor: CreditExecutor) -> FastAPI:
    handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=card)
    app = FastAPI()

    @app.middleware("http")
    async def default_a2a_version(request, call_next):  # type: ignore[no-untyped-def]
        # The Agent Gateway does not forward A2A-Version; without it the SDK would assume 0.3.
        if request.url.path.startswith("/a2a") and "a2a-version" not in request.headers:
            request.scope["headers"] = [*request.scope["headers"], (b"a2a-version", b"1.0")]
        return await call_next(request)

    app.router.routes.extend(create_agent_card_routes(agent_card=card, card_url="/.well-known/agent-card.json"))
    app.router.routes.extend(create_jsonrpc_routes(request_handler=handler, rpc_url=RPC_PATH))

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "agent": AGENT_ID}

    return app


def card_json(card: AgentCard) -> dict[str, Any]:
    return json_format.MessageToDict(card)


async def main_async(args: argparse.Namespace) -> None:
    bus = json.loads(Path(args.bus).read_text(encoding="utf-8"))
    ledger = CreditLedger.load(args.data)
    card = build_card(f"http://{args.advertise_host}:{args.port}{RPC_PATH}", args.max_concurrency)
    verifier = CallerVerifier(bus["rdc_url"], bus["tenant"], AGENT_ID)
    app = build_app(card, CreditExecutor(ledger, verifier, args.machine, args.max_concurrency))
    server = uvicorn.Server(uvicorn.Config(app, host=args.bind, port=args.port, log_level="warning"))
    LOG.info("credit-records serving on :%d (card %s)", args.port, f"http://127.0.0.1:{args.port}/")
    try:
        await server.serve()
    finally:
        await verifier.aclose()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--advertise-host", default="host.docker.internal",
                   help="address the Gateway uses to reach this system (goes into the card)")
    p.add_argument("--machine", default="credit-system", help="label reported in the first stream event")
    p.add_argument("--max-concurrency", type=int, default=4)
    p.add_argument("--data", help="approval records JSON (default: records.json next to this file)")
    p.add_argument("--bus", required=True, help="bus config JSON (rdc_url, tenant) for caller verification")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()

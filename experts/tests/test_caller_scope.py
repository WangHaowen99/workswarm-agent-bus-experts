"""Caller identity (caller.py) and the customer-data expert's scope rules."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from a2a.types import Task
from google.protobuf import json_format

from expertbus_expert.caller import Caller, CallerRejected, CallerVerifier, token_claims
from expertbus_expert.host import ExpertExecutor
from expertbus_expert.roles import load_role

WANGMIN, LIQIANG = "u-wangmin", "u-liqiang"


def jwt(**claims: Any) -> str:
    def seg(d: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'RS256'})}.{seg(claims)}.sig"


def rdc(roles_of: dict[str, list[str]], admitted: set[str], seen: list[dict[str, Any]] | None = None,
        status: int = 200) -> httpx.MockTransport:
    """A fake RDC invocations:check: token sub must equal x-user-id, like the real one."""
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if seen is not None:
            seen.append({"url": str(req.url), "headers": dict(req.headers), "body": body})
        if status != 200:
            return httpx.Response(status, json={"code": "AUTH_INVALID", "message": "token is not valid"})
        user = req.headers["x-user-id"]
        sub = token_claims(req.headers["x-origin-authorization"]).get("sub")
        if sub != user:
            return httpx.Response(401, json={"code": "AUTH_INVALID", "message": "token subject does not match x-user-id"})
        return httpx.Response(200, json={"userId": user, "roles": roles_of.get(user, []), "results": [
            {"agentId": a, "allowed": user in admitted} for a in body["targetAgentIds"]]})
    return httpx.MockTransport(handler)


def headers_for(user: str, username: str, sub: str | None = None) -> dict[str, str]:
    return {"X-User-Id": user, "x-origin-authorization": "Bearer " + jwt(sub=sub or user, preferred_username=username)}


def verify(transport: httpx.MockTransport, headers: dict[str, str]) -> Caller:
    async def go() -> Caller:
        v = CallerVerifier("http://rdc:8092/", "expert-bus", "customer-data", transport=transport)
        try:
            return await v.verify(headers)
        finally:
            await v.aclose()
    return asyncio.run(go())


def test_verify_asks_rdc_with_the_forwarded_token_and_returns_roles():
    seen: list[dict[str, Any]] = []
    t = rdc({WANGMIN: ["customer-manager"]}, {WANGMIN}, seen)
    c = verify(t, headers_for(WANGMIN, "wangmin"))
    assert c == Caller(user_id=WANGMIN, username="wangmin", roles=("customer-manager",))
    req = seen[0]
    assert req["url"] == "http://rdc:8092/v2/authorization/invocations:check"
    assert req["headers"]["x-tenant-id"] == "expert-bus" and req["body"]["targetAgentIds"] == ["customer-data"]
    assert "authorization" not in req["headers"]          # the expert needs no credential of its own


@pytest.mark.parametrize("headers, code", [
    ({}, "IDENTITY_MISSING"),                                             # called without the Gateway
    ({"x-user-id": WANGMIN}, "IDENTITY_MISSING"),                         # a bare user id proves nothing
    (headers_for(LIQIANG, "wangmin", sub=WANGMIN), "AUTH_INVALID"),       # wangmin's token claiming liqiang
])
def test_verify_rejects_calls_that_do_not_prove_who_they_are_for(headers, code):
    with pytest.raises(CallerRejected) as e:
        verify(rdc({WANGMIN: ["customer-manager"]}, {WANGMIN}), headers)
    assert e.value.code == code


def test_verify_rejects_a_user_rdc_does_not_admit_and_a_dead_rdc():
    with pytest.raises(CallerRejected) as e:
        verify(rdc({"u-intern": ["intern"]}, set()), headers_for("u-intern", "intern"))
    assert e.value.code == "NOT_ADMITTED"

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)
    with pytest.raises(CallerRejected) as e:
        verify(httpx.MockTransport(down), headers_for(WANGMIN, "wangmin"))
    assert e.value.code == "IAM_UNAVAILABLE"


def run_customer(question: str, caller: Caller | None) -> list[dict[str, Any]]:
    role = load_role("customer-data")

    async def go():
        await role.load()
        return [ev async for ev in role.run(question, {}, caller=caller)]
    return asyncio.run(go())


def final(events: list[dict[str, Any]]) -> dict[str, Any]:
    return next(e for e in events if e["type"] == "final")


def test_same_question_gives_each_caller_only_their_scope():
    q = "列出贷款逾期的客户"
    mine = final(run_customer(q, Caller(WANGMIN, "wangmin", ("customer-manager",))))
    branch = final(run_customer(q, Caller(LIQIANG, "liqiang", ("risk-manager",))))
    assert mine["result"]["rows"] == 3 and mine["result"]["customers"] == ["C 公司", "A 公司", "B 公司"]
    assert branch["result"]["rows"] == 12 and set(mine["result"]["customers"]) < set(branch["result"]["customers"])
    assert "王敏 · 客户经理（本人管户）" in mine["text"] and "李强 · 风险经理（全分行）" in branch["text"]
    assert "G 公司" not in mine["text"]                     # another manager's customer never appears
    report = final(run_customer(q, Caller("u-cj", "chenjing", ("annual-report",))))
    assert report["result"]["rows"] == 12 and "陈静 · 年报编制（全分行（年报统计））" in report["text"]


def test_named_customer_outside_the_scope_is_not_revealed():
    out = final(run_customer("查一下 H 公司的贷款情况", Caller(WANGMIN, "wangmin", ("customer-manager",))))
    assert out["result"]["rows"] == 0 and "H 公司" not in out["text"].split("\n\n", 1)[-1].replace("查不到", "")
    own = final(run_customer("给 A 公司写一份授信调查报告", Caller(WANGMIN, "wangmin", ("customer-manager",))))
    assert own["result"]["customers"] == ["A 公司"]


def test_a_role_without_a_scope_rule_sees_nothing_and_no_caller_is_refused():
    out = final(run_customer("列出全部客户", Caller("u-x", "intern", ("intern",))))
    assert out["result"]["rows"] == 0
    with pytest.raises(PermissionError):
        run_customer("列出全部客户", None)


def states(q) -> list[tuple[str, str]]:
    out = []
    for ev in q.events:
        d = json_format.MessageToDict(ev)
        if "status" in d:
            parts = d["status"].get("message", {}).get("parts", [])
            out.append((d["status"]["state"], parts[0].get("text", "") if parts else ""))
    return out


class Queue:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def enqueue_event(self, event: Any) -> None:
        self.events.append(event)


def execute(executor: ExpertExecutor, headers: dict[str, str]) -> Queue:
    ctx = SimpleNamespace(current_task=Task(id="t1", context_id="c"), message=None, metadata={},
                          get_user_input=lambda: "列出贷款逾期的客户",
                          call_context=SimpleNamespace(state={"headers": headers}))
    q = Queue()
    asyncio.run(executor.execute(ctx, q))
    return q


def test_executor_verifies_before_running_and_rejects_without_identity():
    role = load_role("customer-data")
    t = rdc({WANGMIN: ["customer-manager"]}, {WANGMIN})
    ok = execute(ExpertExecutor(role, 1, verifier=CallerVerifier("http://rdc", "expert-bus", "customer-data",
                                                                 transport=t)), headers_for(WANGMIN, "wangmin"))
    assert states(ok)[-1][0] == "TASK_STATE_COMPLETED"
    bare = execute(ExpertExecutor(role, 1, verifier=CallerVerifier("http://rdc", "expert-bus", "customer-data",
                                                                   transport=t)), {"x-user-id": WANGMIN})
    (state, text), = states(bare)
    assert state == "TASK_STATE_REJECTED" and text.startswith("IDENTITY_MISSING") and "BUSY" not in text
    unconfigured = execute(ExpertExecutor(role, 1), headers_for(WANGMIN, "wangmin"))
    assert states(unconfigured)[-1] == ("TASK_STATE_REJECTED", "IDENTITY_UNCONFIGURED: 本专家没有配置身份核验")


def test_verify_passes_the_conversation_on_so_both_audit_records_name_the_same_node():
    seen: list[dict[str, Any]] = []
    t = rdc({WANGMIN: ["customer-manager"]}, {WANGMIN}, seen)

    async def go() -> None:
        v = CallerVerifier("http://rdc", "expert-bus", "customer-data", transport=t)
        try:
            await v.verify(headers_for(WANGMIN, "wangmin"), conversation_id="eb-g1a2b3c-data-customer-data-1")
            await v.verify(headers_for(WANGMIN, "wangmin"))
        finally:
            await v.aclose()
    asyncio.run(go())
    assert seen[0]["body"]["conversationId"] == "eb-g1a2b3c-data-customer-data-1"
    assert "conversationId" not in seen[1]["body"]

"""信贷记录专家 (legacy_credit): the old system's scope rules, its card and its A2A layer."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from expertbus_expert.caller import Caller, CallerRejected
from expertbus_expert.roles import CAPABILITIES
from expertbus_expert.stream_profile import PROFILE_EXTENSION
from legacy_credit.ledger import CreditLedger
from legacy_credit.server import AGENT_ID, CreditExecutor, build_app, build_card, card_json, render

CUSTOMER_BOOK = __import__("pathlib").Path(__file__).resolve().parents[1] / "data" / "customers.json"
WANGMIN = Caller("u-wangmin", "wangmin", ("customer-manager",))
LIQIANG = Caller("u-liqiang", "liqiang", ("risk-manager",))
INTERN = Caller("u-intern", "intern", ("intern",))


@pytest.fixture(scope="module")
def ledger() -> CreditLedger:
    return CreditLedger.load()


def history(ledger: CreditLedger, caller: Caller, question: str) -> tuple[str, list[str]]:
    scope = ledger.scope(caller.username, caller.user_id, caller.roles)
    asked, customers = ledger.history(question, scope)
    return asked, [c["name"] for c in customers]


def test_records_name_the_same_customers_and_managers_as_the_customer_book(ledger):
    book = {c["name"]: c["manager"] for c in json.loads(CUSTOMER_BOOK.read_text(encoding="utf-8"))["customers"]}
    for c in ledger.data["customers"]:
        assert book[c["name"]] == c["manager"]
        dates = [a["date"] for a in c["approvals"]]
        assert dates == sorted(dates) and dates[-1] <= ledger.as_of


def test_each_caller_sees_only_their_scope(ledger):
    assert history(ledger, WANGMIN, "列出审批记录") == ("全部客户", ["A 公司", "B 公司", "C 公司", "D 公司"])
    assert len(history(ledger, LIQIANG, "列出审批记录")[1]) == 10
    assert history(ledger, INTERN, "A 公司的审批记录") == ("指定客户", [])
    assert history(ledger, WANGMIN, "A公司历年授信审批") == ("指定客户", ["A 公司"])


def test_a_named_customer_outside_the_scope_is_not_revealed(ledger):
    scope = ledger.scope("wangmin", "u-wangmin", ("customer-manager",))
    asked, customers = ledger.history("H 公司历年授信审批记录", scope)
    text = render(ledger, scope, asked, customers)
    assert customers == [] and "查不到" in text and "4,100" not in text and "主机厂" not in text


def test_card_offers_credit_history_owned_by_the_credit_department():
    card = card_json(build_card("http://host.docker.internal:19310/a2a/jsonrpc/", 4))
    assert card["name"] == AGENT_ID and card["version"] == "1.0.0"
    assert [(s["id"], s["name"]) for s in card["skills"]] == [("credit.history@1", CAPABILITIES["credit.history@1"])]
    p = next(e for e in card["capabilities"]["extensions"] if e["uri"] == PROFILE_EXTENSION)["params"]
    assert (p["owner"], p["publisher"], p["family"], p["max_concurrency"]) == ("信贷管理部", "信贷管理部", AGENT_ID, 4)
    assert p["display_name"] == "信贷记录专家" and p["avatar"] == "Team-3" and p["contact"]
    assert card["supportedInterfaces"][0]["url"].endswith(":19310/a2a/jsonrpc/")


class FakeVerifier:
    def __init__(self, caller: Caller | None) -> None:
        self.caller, self.seen = caller, []

    async def verify(self, headers, conversation_id: str = "") -> Caller:  # type: ignore[no-untyped-def]
        self.seen.append(conversation_id)
        if self.caller is None:
            raise CallerRejected("NOT_ADMITTED", "这个用户的角色不能使用本专家")
        return self.caller


def call(ledger: CreditLedger, verifier: FakeVerifier, question: str, context_id: str = "") -> list[dict[str, Any]]:
    card = build_card("http://h:1/a2a/jsonrpc/")
    app = build_app(card, CreditExecutor(ledger, verifier, "credit-system"))  # type: ignore[arg-type]
    message: dict[str, Any] = {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": question}]}
    if context_id:
        message["contextId"] = context_id
    body = {"jsonrpc": "2.0", "id": "1", "method": "SendStreamingMessage", "params": {"message": message}}

    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://e") as c:
            card_r = await c.get("/.well-known/agent-card.json")
            assert card_r.status_code == 200 and card_r.json()["name"] == AGENT_ID
            r = await c.post("/a2a/jsonrpc/", json=body, headers={"Accept": "text/event-stream"})
            return r.text
    return [json.loads(line[5:]) for line in asyncio.run(go()).splitlines() if line.startswith("data:")]


def answer(frames: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    art = next(f["result"]["artifactUpdate"]["artifact"] for f in frames if "artifactUpdate" in f.get("result", {}))
    return art["parts"][0]["text"], art["parts"][1]["data"]


def test_a2a_call_streams_the_profile_and_answers_with_the_scoped_history(ledger):
    spy = FakeVerifier(WANGMIN)
    frames = call(ledger, spy, "A 公司历年的授信审批记录", context_id="eb-g1a2b3c-history-credit-records-1")
    events = [f["result"]["statusUpdate"]["status"].get("message", {}).get("parts", [{}])[0].get("data")
              for f in frames if "statusUpdate" in f.get("result", {})]
    kinds = [e["type"] for e in events if e]
    assert kinds[:3] == ["phase", "tool_start", "tool_end"] and "text" in kinds
    text, result = answer(frames)
    assert "王敏 · 客户经理（本人管户）" in text and "### A 公司" in text and "否决" in text
    assert result["customers"] == ["A 公司"] and len(result["records"]) == 7 and result["scope"] == "本人管户"
    assert spy.seen == ["eb-g1a2b3c-history-credit-records-1"]


def test_a2a_call_is_rejected_when_the_caller_is_not_admitted(ledger):
    frames = call(ledger, FakeVerifier(None), "A 公司历年的授信审批记录")
    states = [f["result"]["statusUpdate"]["status"] for f in frames if "statusUpdate" in f.get("result", {})]
    assert states[-1]["state"] == "TASK_STATE_REJECTED"
    assert states[-1]["message"]["parts"][0]["text"].startswith("NOT_ADMITTED")
    assert not any("artifactUpdate" in f.get("result", {}) for f in frames)

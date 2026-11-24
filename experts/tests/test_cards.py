"""Expert cards against the selection rules (contracts §9.1, §9.2) and the call's contextId (§9.7)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from expertbus_expert.caller import Caller
from expertbus_expert.host import build_app, build_card, card_json
from expertbus_expert.roles import CAPABILITIES, CONTACTS, EXPERT_IDS, ROLE_MODULES, load_role
from expertbus_expert.roles.experts import SPECS
from expertbus_expert.stream_profile import PROFILE_EXTENSION

CATALOG = Path(__file__).resolve().parents[2] / "service" / "capabilities.json"
# The task's capability table: who offers what.
OFFERS = {
    "customer-data": {"customer.overdue@1", "customer.profile@1"},
    "material": {"report.metrics@1"},
    "finance-analyst": {"analysis.finance@1"}, "fin-insight": {"analysis.finance@1"},
    "risk-analyst": {"analysis.risk@1"}, "capital-analyst": {"analysis.capital@1"},
    "chart": {"chart.render@1"}, "visualizer": {"chart.render@1"},
    "writer": {"report.write@1"}, "report-writer": {"report.write@1"},
    "numeric-checker": {"check.numeric@1"}, "numeric-checker-v2": {"check.numeric@1"},
    "citation-checker": {"check.citation@1"}, "editor-in-chief": {"report.edit@1"},
}


def card_of(agent_id: str, max_concurrency: int = 1) -> dict[str, Any]:
    return card_json(build_card(load_role(agent_id), "http://h:1/a2a/jsonrpc/", max_concurrency))


def profile(card: dict[str, Any]) -> dict[str, Any]:
    ext = next(e for e in card["capabilities"]["extensions"] if e["uri"] == PROFILE_EXTENSION)
    return ext["params"]


@pytest.mark.parametrize("agent_id", sorted(OFFERS))
def test_skills_are_catalog_capabilities_with_catalog_names(agent_id):
    card = card_of(agent_id)
    assert {s["id"] for s in card["skills"]} == OFFERS[agent_id]
    assert all(s["name"] == CAPABILITIES[s["id"]] and s["description"] for s in card["skills"])


@pytest.mark.parametrize("agent_id", sorted(set(EXPERT_IDS) | {"customer-data"}))
def test_profile_names_family_owner_contact_and_capacity(agent_id):
    card = card_of(agent_id, max_concurrency=3)
    p = profile(card)
    assert p["owner"] == p["publisher"] and p["owner"] in CONTACTS
    assert p["contact"] == CONTACTS[p["owner"]] and p["max_concurrency"] == 3
    assert p["family"] == ("numeric-checker" if agent_id == "numeric-checker-v2" else agent_id)
    assert card["version"] and card["name"] == agent_id


def test_owning_teams_and_versions():
    owner = {a: profile(card_of(a))["owner"] for a in OFFERS}
    assert owner["customer-data"] == owner["material"] == "数据管理部"
    assert owner["numeric-checker"] == owner["numeric-checker-v2"] == "财务部"
    assert owner["risk-analyst"] == "风险管理部"
    assert owner["report-writer"] != owner["writer"] and owner["fin-insight"] != owner["finance-analyst"]
    v1, v2 = card_of("numeric-checker"), card_of("numeric-checker-v2")
    assert (v1["version"], v2["version"]) == ("1.0.0", "2.0.0")
    assert (profile(v2)["display_name"], profile(v2)["avatar"]) == (profile(v1)["display_name"], profile(v1)["avatar"])


def test_six_station_flow_sees_only_the_original_experts():
    # report-writer and numeric-checker-v2 are picked by capability only: no station tag, so the
    # six-station explorer never sees them (and numeric-checker-v2 never sits under its own member name).
    tagged = {a for a in EXPERT_IDS
              if any(t.startswith("station:") for s in card_of(a)["skills"] for t in s.get("tags", []))}
    assert tagged == set(EXPERT_IDS) - {"report-writer", "numeric-checker-v2"}
    assert SPECS["report-writer"].task.startswith(SPECS["writer"].task)  # same work, another team's card


def test_disclosure_officer_has_no_catalog_capability():
    assert not {s["id"] for s in card_of("disclosure-officer")["skills"]} & set(CAPABILITIES)


@pytest.mark.skipif(not CATALOG.exists(), reason="service/capabilities.json not in this tree yet")
def test_capability_names_match_the_platform_catalog():
    catalog = {c["id"]: c for c in json.loads(CATALOG.read_text(encoding="utf-8"))["capabilities"]}
    assert {k: v["name"] for k, v in catalog.items()} == CAPABILITIES
    for agent_id, caps in OFFERS.items():
        for cap in caps:
            family = catalog[cap].get("family")
            assert family in (None, profile(card_of(agent_id))["family"]), (agent_id, cap)


def test_every_role_module_loads():
    for name in ROLE_MODULES:
        assert load_role(name).agent_id


class SpyVerifier:
    def __init__(self) -> None:
        self.seen: list[tuple[dict[str, str], str]] = []

    async def verify(self, headers, conversation_id: str = "") -> Caller:  # type: ignore[no-untyped-def]
        self.seen.append((dict(headers), conversation_id))
        return Caller(user_id="u-wangmin", username="wangmin", roles=("customer-manager",))


def frames(raw: str) -> list[dict[str, Any]]:
    return [json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")]


def test_a_call_with_a_context_id_keeps_it_and_hands_it_to_the_caller_check():
    role = load_role("customer-data")
    asyncio.run(role.load())
    card = build_card(role, "http://h:1/a2a/jsonrpc/")
    spy = SpyVerifier()
    app = build_app(role, card, 1, "m1", lambda: "i-1", spy)  # type: ignore[arg-type]
    ctx = "eb-g1a2b3c-data-customer-data-2"
    body = {"jsonrpc": "2.0", "id": "1", "method": "SendStreamingMessage", "params": {"message": {
        "messageId": "m-1", "role": "ROLE_USER", "contextId": ctx, "parts": [{"text": "列出贷款逾期的客户"}]}}}

    async def go() -> str:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://e") as c:
            r = await c.post("/a2a/jsonrpc/", json=body, headers={"x-user-id": "u-wangmin",
                                                                  "Accept": "text/event-stream"})
            return r.text

    out = frames(asyncio.run(go()))
    assert spy.seen and spy.seen[0][1] == ctx and spy.seen[0][0].get("x-user-id") == "u-wangmin"
    contexts = {(f["result"].get("statusUpdate") or f["result"].get("task") or {}).get("contextId") for f in out
                if "result" in f} - {None}
    assert contexts == {ctx}
    states = [f["result"]["statusUpdate"]["status"]["state"] for f in out if "statusUpdate" in f.get("result", {})]
    assert states[-1] == "TASK_STATE_COMPLETED"

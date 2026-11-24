"""New experts, grants and audit correlation on the live bus (contracts §9.2, §9.7).

Needs: the bus, instances of customer-data, report-writer, numeric-checker-v2 and the
credit-records system connected through the service (POST /api/connect), then
``busctl users``. Prints one line per check, then ``busctl audit --user wangmin``,
and exits non-zero if any check fails.

    .venv/bin/python bus/smoke_experts.py
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT / "experts")]
from busctl import TENANT, fetch_audit, run_psql, user_token  # noqa: E402
from expertbus_expert.roles import CAPABILITIES  # noqa: E402

PROFILE_EXTENSION = "urn:expert-bus:profile:v1"
NEW = {"report-writer": "report-writer", "numeric-checker-v2": "numeric-checker", "credit-records": "credit-records",
       "customer-data": "customer-data"}


def provider_a2a() -> Any:
    """The member provider's own request builder, so the smoke sends what members send."""
    path = ROOT / "workswarm" / "provider" / "agentbus_harness" / "a2a.py"
    spec = importlib.util.spec_from_file_location("agentbus_harness_a2a", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def outcome(raw: str) -> dict[str, Any] | str:
    """The result data part of the answer, or the error / rejection code."""
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        frame = json.loads(line[5:].strip())
        if "error" in frame:
            return (frame["error"].get("data") or {}).get("code") or frame["error"].get("message", "error")
        result = frame.get("result", {})
        status = (result.get("statusUpdate") or {}).get("status") or {}
        if status.get("state") == "TASK_STATE_REJECTED":
            return "".join(p.get("text", "") for p in status.get("message", {}).get("parts", [])).split(":", 1)[0]
        for part in (result.get("artifactUpdate") or {}).get("artifact", {}).get("parts", []):
            if isinstance(part.get("data"), dict) and part["data"].get("type") == "result":
                return part["data"]
    if raw.lstrip().startswith("{"):
        err = json.loads(raw).get("error", {})
        return (err.get("data") or {}).get("code") or err.get("message", raw[:80])
    return "no answer"


def card_problems(agent_id: str, family: str, cards: dict[str, dict[str, Any]]) -> list[str]:
    card = cards.get(agent_id)
    if card is None:
        return ["not registered"]
    params = next((e.get("params") or {} for e in card.get("capabilities", {}).get("extensions", [])
                   if e.get("uri") == PROFILE_EXTENSION), {})
    problems = [f"skill {s.get('id')} not in the catalog" for s in card.get("skills", [])
                if CAPABILITIES.get(s.get("id")) != s.get("name")]
    for key in ("family", "owner", "publisher", "contact", "max_concurrency"):
        if params.get(key) in (None, ""):
            problems.append(f"profile lacks {key}")
    if params.get("owner") != params.get("publisher"):
        problems.append("owner differs from publisher")
    if params.get("family") != family:
        problems.append(f"family {params.get('family')!r} != {family!r}")
    if not card.get("version"):
        problems.append("no version")
    if not card.get("skills"):
        problems.append("no skills")
    return problems


def main() -> int:
    caller = json.loads((ROOT / ".local/bus/caller.json").read_text(encoding="utf-8"))
    users = json.loads((ROOT / ".local/bus/users.json").read_text(encoding="utf-8"))
    a2a = provider_a2a()
    c = httpx.Client(trust_env=False, timeout=httpx.Timeout(30, read=60))
    reg = {"Authorization": "Bearer " + caller["registry_token"], "X-Tenant-ID": TENANT}
    listed = c.get(f"{caller['rdc_url']}/v2/agents", params={"limit": 500}, headers=reg).json().get("agents", [])
    cards = {a["agentId"]: json.loads((a.get("card") or {}).get("rawJson") or "{}") for a in listed}

    def online(agent_id: str) -> int:
        r = c.get(f"{caller['rdc_url']}/v2/agents/{agent_id}/instances", headers=reg)
        return len(r.json().get("instances", [])) if r.status_code == 200 else 0

    tok = {u: user_token(u) for u in ("wangmin", "intern")}
    plan = "gs" + uuid.uuid4().hex[:6]
    ctx = {"customer-data": f"eb-{plan}-data-customer-data-1", "credit-records": f"eb-{plan}-history-credit-records-1"}

    def call(agent: str, user: str, text: str, context_id: str = "") -> dict[str, Any] | str:
        body = a2a.request_body(text, {"member": NEW.get(agent, agent)}, context_id)
        with c.stream("POST", f"{caller['gateway_url']}/a2a/agents/{agent}", json=body,
                      headers={"Authorization": "Bearer " + tok[user], "X-User-ID": users[user]["id"],
                               "Accept": "text/event-stream"}) as r:
            return outcome(r.read().decode())

    results: list[tuple[str, bool, str]] = []

    def check(label: str, ok: bool, got: Any) -> None:
        results.append((label, ok, str(got)))

    for agent, family in NEW.items():
        problems = card_problems(agent, family, cards)
        n = online(agent)
        params = next((e.get("params") or {} for e in cards.get(agent, {}).get("capabilities", {}).get("extensions", [])
                       if e.get("uri") == PROFILE_EXTENSION), {})
        summary = (f"{','.join(s['id'] for s in cards.get(agent, {}).get('skills', []))} · {params.get('owner')} · "
                   f"family={params.get('family')} · v{cards.get(agent, {}).get('version')} · 在线 {n}")
        check(f"名片：{agent}", not problems and n > 0, "; ".join(problems) or summary)

    got = call("customer-data", "intern", "列出贷款逾期的客户")
    check("实习生调客户资料专家", got == "CALLER_NOT_AUTHORIZED", got)
    got = call("credit-records", "intern", "A 公司历年授信审批记录")
    check("实习生调信贷记录专家", got == "CALLER_NOT_AUTHORIZED", got)
    got = call("customer-data", "wangmin", "列出贷款逾期的客户", ctx["customer-data"])
    check("王敏调客户资料专家（带 contextId）", isinstance(got, dict) and got.get("rows") == 3,
          f"rows={int(got.get('rows') or 0)}" if isinstance(got, dict) else got)
    got = call("credit-records", "wangmin", "A 公司历年授信审批记录", ctx["credit-records"])
    check("王敏调信贷记录专家（带 contextId）", isinstance(got, dict) and got.get("customers") == ["A 公司"],
          f"{got.get('customers')} {len(got.get('records', []))} 条" if isinstance(got, dict) else got)

    rows = fetch_audit(lambda sql, v: run_psql("expert-bus-postgres-1", sql, v), users["wangmin"]["id"], plan, 50)
    for agent, cid in ctx.items():
        mine = [r for r in rows if r["conversation_id"] == cid and r["current_agent"] == agent]
        kinds = sorted((r["operation"], r["decision"]) for r in mine)
        gateway_and_expert = ("SendStreamingMessage", "ALLOW") in kinds and ("invoke", "ALLOW") in kinds
        check(f"审计 conversation_id = {cid}", gateway_and_expert, kinds)

    audit = subprocess.run([sys.executable, str(ROOT / "bus/busctl.py"), "audit", "--user", "wangmin", "--limit", "8"],
                           capture_output=True, text=True, timeout=60)
    check("busctl audit --user wangmin 列出这两次调用",
          audit.returncode == 0 and f"{plan} · data-customer-data #1" in audit.stdout
          and f"{plan} · history-credit-records #1" in audit.stdout,
          f"exit {audit.returncode}")

    bad = 0
    for label, ok, got in results:
        bad += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}  {got}")
    print(f"{len(results) - bad}/{len(results)} passed\n")
    print(audit.stdout.rstrip() or audit.stderr.rstrip())
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

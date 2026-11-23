"""Confirmed graphs and the formal result of every step (contracts §4.2).

The team leader is a model: it may skip, add or reword tasks. So the board it
fills is only the to-do list; this module holds what counts:

* the graph the user confirmed (who does what, in which order, which branch on a
  failed check), frozen at confirmation; a swap needs a new confirmation;
* one formal result per node: a member asks ``claim`` before it calls an expert,
  reports the remote task id as soon as it has one, and ``commit``s the answer.
  A node with a formal result is reused, never re-run; a call whose stream broke
  is queried, not resent, while its instance is alive;
* the branch: a failed check adds a revision and a re-check (the member that
  committed the check puts them on the board); a re-check that still fails
  stops before the editor until the user decides.

One process owns the store, so nothing here needs a lease: every change runs
on the event loop without awaiting in between and is written to disk before
the reply leaves.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

from .catalog import STATIONS, Profile
from .config import iso
from .plan import DUTY, KEYS, TOPICS

LOG = logging.getLogger("expertbus.runs")

# rows of the card, top to bottom; the conditional ones only run after a failed check
ROWS = [("data", "查数"), ("ana", "分析"), ("chart", "图表"), ("draft", "写作"), ("check", "核验"),
        ("revise", "修订"), ("recheck", "复核"), ("review", "审阅"), ("final", "主编")]
COND_ROWS = ("revise", "recheck", "review")
USER = "user"  # the review node is the user's, not a member's
CLAIM_WAIT_S = 20.0
DUTY_REVISE = "按核验意见修订章节初稿：逐条改正下列问题，其余内容不动，仍然每个数字紧跟原文页码。"
DUTY_RECHECK = "复核修订后的章节稿，逐条给出规则结论、问题数字和正确写法。"


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def plan_id_for(source_id: str) -> str:
    """One graph per exploration / readiness check, so asking twice gives the same graph."""
    return "g" + hashlib.sha1(source_id.encode("utf-8")).hexdigest()[:6]


def verdict(result: dict[str, Any] | None) -> dict[str, Any]:
    """``{passed, failed, issues}`` from a checker's structured result (N1–N7 / C1–C2 rules).

    A check without rule results is not a pass: the gate never opens on a missing verdict."""
    checks = (result or {}).get("checks") if isinstance(result, dict) else None
    rules = [r for c in (checks or {}).values() if isinstance(c, dict) for r in c.get("rules") or []]
    if not rules:
        return {"passed": False, "failed": 0, "issues": [], "missing": True}
    issues = []
    for r in rules:
        if r.get("status") != "fail":
            continue
        for i in r.get("issues") or [{}]:
            issues.append({"rule": r.get("id") or "", "name": r.get("name") or "",
                           "text": str(i.get("text") or "").replace("\n", ""), "detail": str(i.get("detail") or "")})
    failed = sum(int(r.get("failed") or 0) or 1 for r in rules if r.get("status") == "fail")
    return {"passed": failed == 0, "failed": failed, "issues": issues}


class PlanError(Exception):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


class Plans:
    def __init__(self, bus: Any, registry: Any, state_dir: Path | None) -> None:
        self.bus = bus
        self.registry = registry
        self.dir = state_dir / "plans" if state_dir else None
        self.plans: dict[str, dict[str, Any]] = {}
        self._changed: dict[str, asyncio.Event] = {}
        if self.dir and self.dir.exists():
            for f in sorted(self.dir.glob("g*.json")):
                try:
                    p = json.loads(f.read_text(encoding="utf-8"))
                    self.plans[p["plan_id"]] = p
                except (OSError, ValueError, KeyError):
                    LOG.warning("unreadable plan file %s", f.name)

    # ---- storage ---------------------------------------------------------------------------------

    def _save(self, p: dict[str, Any], kind: str, **extra: Any) -> None:
        p["updated_at"] = iso(time.time())
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.dir / f".{p['plan_id']}.json.tmp"
            tmp.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.dir / f"{p['plan_id']}.json")
        ev = self._changed.pop(p["plan_id"], None)
        if ev:
            ev.set()
        self.bus.publish("plan.event", {"plan_id": p["plan_id"], "kind": kind, **extra})

    async def _wait_change(self, plan_id: str, timeout: float) -> None:
        ev = self._changed.setdefault(plan_id, asyncio.Event())
        try:
            await asyncio.wait_for(ev.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    def get(self, plan_id: str) -> dict[str, Any]:
        p = self.plans.get(plan_id)
        if p is None:
            raise PlanError(f"unknown plan {plan_id}", 404)
        return p

    # ---- building --------------------------------------------------------------------------------

    def propose(self, source_kind: str, source_id: str, goal: str, roster: list[dict[str, Any]],
                team_id: str = "") -> dict[str, Any]:
        """The graph for a finished exploration or readiness check (idempotent per source)."""
        pid = plan_id_for(source_id)
        if pid in self.plans:
            return self.plans[pid]
        if not roster:
            raise PlanError("no roster yet", 409)
        p = {"plan_id": pid, "source": {"kind": source_kind, "id": source_id}, "team_id": team_id, "goal": goal,
             "created_at": iso(time.time()), "state": "proposed", "paused": False, "confirmed_at": None,
             "confirmations": [], "nodes": self._nodes(roster, goal), "calls": {}, "results": {},
             "review": None, "report": None, "log": []}
        self.plans[pid] = p
        self._save(p, "proposed")
        return p

    def _profile(self, agent_id: str) -> Profile | None:
        try:
            return self.registry.profile(agent_id)
        except Exception:  # noqa: BLE001 - an agent the registry never saw
            return None

    def _nodes(self, roster: list[dict[str, Any]], goal: str) -> list[dict[str, Any]]:
        by: dict[str, list[dict[str, Any]]] = {}
        for r in roster:
            by.setdefault(str(r.get("station") or ""), []).append(r)
        order = [s for s in STATIONS if s in by]
        nodes: list[dict[str, Any]] = []
        ids: dict[str, list[str]] = {}

        def add(row: str, station: str, r: dict[str, Any], deps: list[str], kind: str, cond: str | None = None,
                duty: str = "", title: str = "") -> str:
            aid = str(r["agent_id"])
            prof = self._profile(aid)
            nid = f"{row}-{aid}"
            nodes.append({"id": nid, "row": row, "station": station, "kind": kind, "cond": cond,
                          "member": aid, "agent_id": aid,
                          "display_name": str(r.get("display_name") or (prof.display_name if prof else aid)),
                          "avatar": str(r.get("avatar") or (prof.avatar if prof else "")),
                          "title": title or f"{station}：{TOPICS.get(aid) or (prof.display_name if prof else aid)}",
                          "content": f"任务：{goal}\n本工位（{station}）：{duty or DUTY.get(station, '完成本工位的工作。')}",
                          "depends_on": deps, "state": "pending", "active": cond is None})
            ids.setdefault(row, []).append(nid)
            return nid

        upstream: list[str] = []
        for station in order:
            row = KEYS[station]
            if station == "写作":
                deps = list(dict.fromkeys(ids.get("ana", []) + upstream))
            elif station == "主编":
                deps = list(ids.get("check", []) or upstream)
            else:
                deps = list(upstream)
            kind = {"核验": "check", "主编": "final"}.get(station, "work")
            for r in by[station]:
                add(row, station, r, deps, kind)
            upstream = ids[row]
        writer = next((r for r in by.get("写作", [])), None)
        checkers = by.get("核验", [])
        if writer and checkers:
            # the branch rows exist from the start (dashed on the card) and run only when a check fails
            rv = add("revise", "修订", writer, list(ids["check"]), "revise", cond="fail", duty=DUTY_REVISE,
                     title="修订：按核验意见改稿")
            for c in checkers:
                add("recheck", "复核", c, [rv], "recheck", cond="fail", duty=DUTY_RECHECK,
                    title=f"复核：{TOPICS.get(str(c['agent_id'])) or '复核修订稿'}")
            nodes.append({"id": "review", "row": "review", "station": "审阅", "kind": "review", "cond": "refail",
                          "member": USER, "agent_id": USER, "display_name": "你", "avatar": "", "title": "审阅",
                          "content": "", "depends_on": list(ids["recheck"]), "state": "pending", "active": False})
        return nodes

    @staticmethod
    def node(p: dict[str, Any], node_id: str) -> dict[str, Any] | None:
        return next((n for n in p["nodes"] if n["id"] == node_id), None)

    @staticmethod
    def _row(p: dict[str, Any], row: str) -> list[dict[str, Any]]:
        return [n for n in p["nodes"] if n["row"] == row]

    @staticmethod
    def task_id(p: dict[str, Any], node_id: str) -> str:
        return f"{p['plan_id']}-{node_id}"

    def graph_digest(self, p: dict[str, Any]) -> str:
        return _digest([[n["id"], n["agent_id"], n["depends_on"], n["cond"]] for n in p["nodes"]])

    # ---- user decisions (card buttons) -----------------------------------------------------------

    def confirm(self, plan_id: str) -> dict[str, Any]:
        p = self.get(plan_id)
        if p["state"] == "proposed":
            self._confirmed(p, "confirm")
            p["state"] = "confirmed"
            self._save(p, "confirmed")
        return p

    def _confirmed(self, p: dict[str, Any], reason: str) -> None:
        now = time.time()
        p["confirmed_at"] = iso(now)
        p["confirmations"].append({"at": iso(now), "digest": self.graph_digest(p), "reason": reason})

    def set_paused(self, plan_id: str, paused: bool) -> dict[str, Any]:
        p = self.get(plan_id)
        if p["state"] in ("proposed", "ready", "delivered", "stopped"):
            raise PlanError(f"plan is {p['state']}")
        p["paused"] = paused
        self._save(p, "paused" if paused else "resumed")
        return p

    def decide_review(self, plan_id: str, decision: str) -> dict[str, Any]:
        """``continue``: the editor gets the open issues and writes them into the final opinion (not a pass).
        ``stop``: the run ends here."""
        p = self.get(plan_id)
        review = self.node(p, "review")
        if review is None or review["state"] != "review":
            raise PlanError("nothing waits for your review")
        if decision not in ("continue", "stop"):
            raise PlanError("decision is continue or stop", 400)
        review["state"] = "done" if decision == "continue" else "stopped"
        p["review"]["decision"] = decision
        p["review"]["at"] = iso(time.time())
        if decision == "stop":
            p["state"] = "stopped"
        else:
            p["state"] = "running"
        self._save(p, "review." + decision)
        return p

    def approve(self, plan_id: str) -> dict[str, Any]:
        p = self.get(plan_id)
        if p["state"] == "delivered":
            return p
        if p["state"] != "ready" or not p.get("report"):
            raise PlanError("the editor has not finished")
        p["report"]["approved_at"] = iso(time.time())
        p["report"]["approved_digest"] = p["report"]["digest"]
        p["state"] = "delivered"
        self._save(p, "delivered")
        return p

    def swap(self, plan_id: str, node_id: str, agent_id: str) -> dict[str, Any]:
        """Replace an offline expert after confirmation; pressing the button is the new confirmation."""
        p = self.get(plan_id)
        n = self.node(p, node_id)
        if n is None or n["state"] != "offline":
            raise PlanError("this node is not waiting for a replacement")
        prof = self._profile(agent_id)
        if prof is None:
            raise PlanError(f"unknown expert {agent_id}", 404)
        old = n["agent_id"]
        for m in p["nodes"]:  # the same expert may hold a revision / re-check row as well
            if m["agent_id"] == old and m["id"] not in p["results"]:
                m.update(agent_id=agent_id, display_name=prof.display_name, avatar=prof.avatar,
                         state="pending" if m["state"] == "offline" else m["state"], replacement=None)
        self._confirmed(p, f"swap {old} -> {agent_id}")
        self._save(p, "swapped", node_id=node_id, agent_id=agent_id)
        return p

    # ---- member side -----------------------------------------------------------------------------

    def locate(self, task_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        m = re.match(r"^(g[0-9a-f]{6})-(.+)$", task_id or "")
        if not m or m.group(1) not in self.plans:
            return None
        p = self.plans[m.group(1)]
        n = self.node(p, m.group(2))
        return (p, n) if n is not None and n["member"] != USER else None

    async def claim(self, task_id: str, member: str, wait_s: float = CLAIM_WAIT_S) -> dict[str, Any]:
        """What the member may do with this board task now; waits up to ``wait_s`` while it must wait."""
        deadline = time.monotonic() + wait_s
        while True:
            decision = self._decide(task_id, member)
            left = deadline - time.monotonic()
            if decision["decision"] != "wait" or left <= 0:
                return decision
            await self._wait_change(decision["plan_id"], min(left, 5.0))

    def _decide(self, task_id: str, member: str) -> dict[str, Any]:
        found = self.locate(task_id)
        if found is None:
            return {"decision": "reject", "reason": "not_in_graph", "message": "这项任务不在已确认的编排图上，不执行。"}
        p, n = found
        base = {"plan_id": p["plan_id"], "node_id": n["id"]}
        if member and member != n["member"]:
            return {**base, "decision": "reject", "reason": "not_assignee", "message": f"这一步由 {n['member']} 执行。"}
        if p["state"] == "proposed":
            return {**base, "decision": "reject", "reason": "unconfirmed", "message": "编排图还没有确认开工。"}
        if p["state"] == "stopped":
            return {**base, "decision": "reject", "reason": "stopped", "message": "你已停止这次任务。"}
        if not n["active"]:
            return {**base, "decision": "reject", "reason": "branch_not_taken", "message": "这一步的条件没有触发。"}
        res = p["results"].get(n["id"])
        if res is not None:
            # asked again after the formal result exists (a restart, a repeated notice): hand it back
            if not res.get("reused"):
                res["reused"] = True
                self._save(p, "node", node_id=n["id"])
            return {**base, "decision": "reuse", "text": res["text"], "result": res.get("result")}
        call = self._open_call(p, n["id"])
        if call is not None and call.get("remote_task_id"):
            return {**base, "decision": "query", "call_id": call["call_id"], "attempt": call["attempt"],
                    "agent_id": call["agent_id"], "remote_task_id": call["remote_task_id"],
                    "instance": call.get("instance")}
        if call is not None:  # sent, but the member that sent it never saw a task id: it did not start
            call["state"] = "lost"
            call["ended_at"] = iso(time.time())
        missing = [d for d in self._deps(p, n) if d not in p["results"]]
        if missing:
            return {**base, "decision": "wait", "reason": "upstream", "waiting_for": missing}
        if n["kind"] == "final" and (rv := self.node(p, "review")) is not None and rv["active"] \
                and rv["state"] == "review":
            return {**base, "decision": "wait", "reason": "review"}
        if p["paused"]:
            if n["state"] != "held":
                n["state"] = "held"
                self._save(p, "node", node_id=n["id"])
            return {**base, "decision": "wait", "reason": "paused"}
        online = (self.registry.expert(n["agent_id"]) or {}).get("online", 0)
        if not online:
            if n["state"] != "offline":
                n["state"] = "offline"
                n["replacement"] = self._replacement(p, n)
                self._save(p, "node", node_id=n["id"])
            return {**base, "decision": "wait", "reason": "offline"}
        return self._start(p, n)

    def _deps(self, p: dict[str, Any], n: dict[str, Any]) -> list[str]:
        deps = list(n["depends_on"])
        if n["kind"] == "final":
            # a taken branch inserts itself before the editor
            for m in p["nodes"]:
                if m["active"] and m["row"] == "recheck":
                    deps.append(m["id"])
        return [d for d in deps if (self.node(p, d) or {}).get("member") != USER]

    def _replacement(self, p: dict[str, Any], n: dict[str, Any]) -> dict[str, Any] | None:
        taken = {m["agent_id"] for m in p["nodes"]}
        for e in self.registry.experts():
            if e["agent_id"] in taken or not e.get("online") or n["station"] not in (e.get("stations") or []):
                continue
            return {"agent_id": e["agent_id"], "display_name": e["display_name"], "avatar": e.get("avatar", "")}
        return None

    @staticmethod
    def _open_call(p: dict[str, Any], node_id: str) -> dict[str, Any] | None:
        open_ = [c for c in p["calls"].values() if c["node_id"] == node_id and c["state"] in ("sent", "querying")]
        return open_[-1] if open_ else None

    def _start(self, p: dict[str, Any], n: dict[str, Any]) -> dict[str, Any]:
        attempt = 1 + sum(1 for c in p["calls"].values() if c["node_id"] == n["id"])
        brief = self._brief(p, n)
        call = {"call_id": "c-" + uuid.uuid4().hex[:12], "node_id": n["id"], "attempt": attempt,
                "agent_id": n["agent_id"], "input_digest": _digest([n["agent_id"], brief]), "state": "sent",
                "started_at": iso(time.time()), "remote_task_id": None, "instance": None, "machine": None}
        p["calls"][call["call_id"]] = call
        n["state"] = "running"
        if p["state"] == "confirmed":
            p["state"] = "running"
        self._save(p, "node", node_id=n["id"])
        return {"plan_id": p["plan_id"], "node_id": n["id"], "decision": "run", "call_id": call["call_id"],
                "attempt": attempt, "agent_id": n["agent_id"], "title": n["title"], "brief": brief}

    # ---- briefs: built from formal results, never from what the board says -----------------------

    def _upstream(self, p: dict[str, Any], node_ids: list[str], with_json: bool = True) -> str:
        parts = []
        for nid in node_ids:
            m, res = self.node(p, nid), p["results"].get(nid)
            if m is None or res is None:
                continue
            text = res["text"].strip() or "（无交付）"
            if with_json and res.get("result") and m["kind"] == "work":
                text += "\n\n```json\n" + json.dumps(res["result"], ensure_ascii=False, indent=1, default=str) + "\n```"
            parts.append(f"### {m['title']}（{m['agent_id']}）\n\n{text}")
        return "## 上游交付\n\n" + "\n\n".join(parts) if parts else ""

    def latest_draft(self, p: dict[str, Any]) -> str | None:
        rv = next((m for m in self._row(p, "revise") if m["id"] in p["results"]), None)
        if rv is not None:
            return rv["id"]
        return next((m["id"] for m in self._row(p, "draft") if m["id"] in p["results"]), None)

    def _brief(self, p: dict[str, Any], n: dict[str, Any]) -> str:
        head = f"# {n['title']}\n\n{n['content']}"
        if n["kind"] == "work":
            return "\n\n".join(x for x in (head, self._upstream(p, n["depends_on"])) if x)
        if n["kind"] in ("check", "recheck"):
            draft = self.latest_draft(p)
            return "\n\n".join(x for x in (head, self._upstream(p, [draft] if draft else [])) if x)
        if n["kind"] == "revise":
            issues = self._issue_lines(p, "check")
            draft = next((m["id"] for m in self._row(p, "draft")), "")
            return "\n\n".join([head, "## 核验意见\n\n" + (issues or "（无）"), self._upstream(p, [draft])])
        # final: the checks go in the body, only the draft under 上游交付 (the editor re-runs its checks on that)
        rows = ("recheck",) if any(m["active"] for m in self._row(p, "recheck")) else ("check",)
        lines = []
        for m in (x for r in rows for x in self._row(p, r)):
            v = (p["results"].get(m["id"]) or {}).get("verdict") or {}
            state = "通过" if v.get("passed") else "不通过（%d 处）" % v.get("failed", 0)
            lines.append(f"- {m['display_name']}：{state}")
        body = "## 核验结论\n\n" + "\n".join(lines)
        if (p.get("review") or {}).get("decision") == "continue":
            body += ("\n\n## 未解决的问题（用户选择继续汇总，不算通过，必须写进定稿意见）\n\n"
                     + self._issue_lines(p, "recheck"))
        draft = self.latest_draft(p)
        return "\n\n".join([head, body, self._upstream(p, [draft] if draft else [])])

    def _issue_lines(self, p: dict[str, Any], row: str) -> str:
        out = []
        for m in self._row(p, row):
            v = (p["results"].get(m["id"]) or {}).get("verdict") or {}
            for i in v.get("issues") or []:
                out.append(f"- 〔{m['display_name']} {i['rule']}〕{i['text']}：{i['detail']}".rstrip("："))
        return "\n".join(out)

    # ---- results ---------------------------------------------------------------------------------

    def call(self, call_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        for p in self.plans.values():
            c = p["calls"].get(call_id)
            if c is not None:
                return p, c
        raise PlanError(f"unknown call {call_id}", 404)

    def remote(self, call_id: str, remote_task_id: str, instance: str = "", machine: str = "") -> dict[str, Any]:
        p, c = self.call(call_id)
        c.update(remote_task_id=remote_task_id or c["remote_task_id"], instance=instance or c["instance"],
                 machine=machine or c["machine"])
        self._save(p, "call", node_id=c["node_id"])
        return {"ok": True}

    def querying(self, call_id: str) -> dict[str, Any]:
        p, c = self.call(call_id)
        n = self.node(p, c["node_id"])
        if c["state"] == "sent":
            c["state"] = "querying"
        if n is not None and n["id"] not in p["results"]:
            n["state"] = "querying"
        self._save(p, "node", node_id=c["node_id"])
        return {"ok": True}

    def lost(self, call_id: str, reason: str) -> dict[str, Any]:
        """The call ended without an answer. ``not_started`` / ``instance_gone`` / ``remote_failed``:
        it cannot still produce one, so a new attempt is safe. ``unknown``: it may, so nothing is resent."""
        p, c = self.call(call_id)
        n = self.node(p, c["node_id"])
        if n is None or c["state"] not in ("sent", "querying"):
            return {"decision": "reject", "reason": "closed", "message": "这次调用已经结束。"}
        c["ended_at"] = iso(time.time())
        c["reason"] = reason
        if reason == "unknown":
            c["state"] = "unknown"
            n["state"] = "unknown"
            self._save(p, "node", node_id=n["id"])
            return {"plan_id": p["plan_id"], "node_id": n["id"], "decision": "stop", "reason": "unknown",
                    "message": "结果不明：原调用可能还在执行，不重发。"}
        c["state"] = "lost"
        n["state"] = "pending"
        self._save(p, "call", node_id=n["id"])
        return self._decide(self.task_id(p, n["id"]), n["member"])

    def commit(self, call_id: str, text: str, result: dict[str, Any] | None, instance: str = "",
               machine: str = "", model: str = "", elapsed_s: float | None = None) -> dict[str, Any]:
        p, c = self.call(call_id)
        n = self.node(p, c["node_id"])
        assert n is not None
        existing = p["results"].get(n["id"])
        if existing is not None:
            # the answer of another call is already the formal one: hand that back instead
            return {"ok": existing["call_id"] == call_id, "duplicate": existing["call_id"] != call_id,
                    "text": existing["text"], "result": existing.get("result"), "board": self._board(p)}
        if c["state"] not in ("sent", "querying"):
            raise PlanError(f"call is {c['state']}")
        now = time.time()
        c.update(state="committed", ended_at=iso(now), instance=instance or c["instance"],
                 machine=machine or c["machine"])
        res = {"call_id": call_id, "attempt": c["attempt"], "text": text, "result": result,
               "digest": _digest([text, result]), "input_digest": c["input_digest"], "agent_id": c["agent_id"],
               "instance": c["instance"], "machine": c["machine"], "model": model,
               "elapsed_s": elapsed_s, "at": iso(now)}
        if n["kind"] in ("check", "recheck"):
            res["verdict"] = verdict(result)
            n["issues"] = res["verdict"]["failed"] if not res["verdict"]["passed"] else 0
            n["verdict"] = "pass" if res["verdict"]["passed"] else "fail"
        p["results"][n["id"]] = res
        n["state"] = "done"
        self._branch(p, n)
        if n["kind"] == "final":
            self._report(p)
        self._save(p, "node", node_id=n["id"])
        return {"ok": True, "board": self._board(p)}

    def _branch(self, p: dict[str, Any], n: dict[str, Any]) -> None:
        if n["kind"] == "check":
            checks = self._row(p, "check")
            failed = [m for m in checks if m.get("verdict") == "fail"]
            if failed:
                for m in p["nodes"]:
                    if m["cond"] == "fail":
                        m["active"] = True
            elif all(m["id"] in p["results"] for m in checks):
                for m in p["nodes"]:
                    if m["cond"]:
                        m["state"] = "skipped"
        elif n["kind"] == "recheck":
            rechecks = self._row(p, "recheck")
            failed = [m for m in rechecks if m.get("verdict") == "fail"]
            review = self.node(p, "review")
            if failed and review is not None and not review["active"]:
                review.update(active=True, state="review")
                p["state"] = "review"
                p["review"] = {"decision": None, "issues": [
                    {"agent_id": m["agent_id"], **i} for m in failed
                    for i in (p["results"][m["id"]].get("verdict") or {}).get("issues", [])]}
            elif not failed and all(m["id"] in p["results"] for m in rechecks) and review is not None:
                review["state"] = "skipped"

    def _board(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        """Board tasks of the taken branch; the member that committed the check adds the missing ones
        before it completes its own task, so the editor never starts in between."""
        final = next((m for m in p["nodes"] if m["kind"] == "final"), None)
        out = []
        for m in p["nodes"]:
            if m["cond"] == "fail" and m["active"]:
                out.append({"task_id": self.task_id(p, m["id"]), "title": m["title"], "content": m["content"],
                            "assignee": m["member"],
                            "depends_on": [self.task_id(p, d) for d in m["depends_on"]],
                            "depended_by": [self.task_id(p, final["id"])] if final else []})
        return out

    def _report(self, p: dict[str, Any]) -> None:
        draft_id = self.latest_draft(p)
        draft = (p["results"].get(draft_id) or {}).get("text", "") if draft_id else ""
        final = next(m for m in p["nodes"] if m["kind"] == "final")
        opinion = p["results"][final["id"]]["text"]
        title = next((ln.lstrip("#").strip() for ln in draft.splitlines() if ln.startswith("#")), "") or "章节稿"
        doc = f"# {title}\n\n{draft.strip()}\n\n---\n\n## 主编定稿意见\n\n{opinion.strip()}\n"
        open_issues = 0
        if (p.get("review") or {}).get("decision") == "continue":
            open_issues = sum(1 for _ in p["review"]["issues"])
        chars = len(re.sub(r"\s|〔p\.\d+〕|[#*|>-]", "", draft))
        p["report"] = {"title": title, "text": doc, "digest": _digest(doc), "chars": chars,
                       "open_issues": open_issues, "at": iso(time.time())}
        p["state"] = "ready"

    # ---- leader ----------------------------------------------------------------------------------

    def start_tasks(self, plan_id: str) -> dict[str, Any]:
        """What the leader puts on the board after the user confirmed: members and the unconditional tasks."""
        p = self.get(plan_id)
        if p["state"] == "proposed":
            raise PlanError("用户还没有在卡片上点「确认开工」：只回复一句「确认后开工」，等用户确认。")
        spawn, tasks, seen = [], [], set()
        for n in p["nodes"]:
            if n["member"] == USER:
                continue
            if n["member"] not in seen:
                seen.add(n["member"])
                prof = self._profile(n["member"])
                duty = prof.description if prof and prof.description else DUTY.get(n["station"], "")
                spawn.append({"member_name": n["member"], "display_name": n["display_name"], "cli_agent": "agentbus",
                              "desc": f"{n['station']}工位：{duty}".rstrip("：")})
            if n["cond"]:
                continue
            tasks.append({"task_id": self.task_id(p, n["id"]), "title": n["title"], "assignee": n["member"],
                          "depends_on": [self.task_id(p, d) for d in n["depends_on"]], "content": n["content"]})
        return {"plan_id": plan_id, "spawn": spawn, "tasks": tasks}

    # ---- views -----------------------------------------------------------------------------------

    def view(self, plan_id: str) -> dict[str, Any]:
        p = self.get(plan_id)
        rows = []
        for key, label in ROWS:
            nodes = self._row(p, key)
            if not nodes:
                continue
            rows.append({"key": key, "label": label, "cond": key in COND_ROWS,
                         "active": any(n["active"] for n in nodes),
                         "nodes": [self._node_view(p, n) for n in nodes]})
        checks, rechecks = self._row(p, "check"), self._row(p, "recheck")
        taken = {
            "fail": any(m.get("verdict") == "fail" for m in checks),
            "pass": bool(checks) and all(m.get("verdict") == "pass" for m in checks),
            "refail": any(m.get("verdict") == "fail" for m in rechecks),
            "repass": bool(rechecks) and all(m.get("verdict") == "pass" for m in rechecks),
        }
        report = p.get("report")
        return {"plan_id": p["plan_id"], "state": p["state"], "paused": p["paused"], "goal": p["goal"],
                "confirmed_at": p["confirmed_at"], "rows": rows, "taken": taken,
                "review": p.get("review"),
                "report": {k: v for k, v in report.items() if k != "text"} if report else None,
                "source": p["source"]}

    def _node_view(self, p: dict[str, Any], n: dict[str, Any]) -> dict[str, Any]:
        res = p["results"].get(n["id"])
        calls = [c for c in p["calls"].values() if c["node_id"] == n["id"]]
        online = None
        if n["member"] != USER:
            online = (self.registry.expert(n["agent_id"]) or {}).get("online", 0)
        v: dict[str, Any] = {"id": n["id"], "member": n["member"], "agent_id": n["agent_id"],
                             "display_name": n["display_name"],
                             "avatar": n["avatar"], "state": n["state"], "active": n["active"],
                             "issues": n.get("issues"), "online": online, "replacement": n.get("replacement"),
                             "inputs": n["depends_on"], "title": n["title"]}
        if res is not None:
            v["record"] = {"instance": res.get("instance"), "machine": res.get("machine"), "model": res.get("model"),
                           "elapsed_s": res.get("elapsed_s"), "attempt": res.get("attempt"),
                           "reused": res.get("reused", False)}
        elif calls:
            v["record"] = {"attempt": calls[-1]["attempt"], "instance": calls[-1].get("instance"),
                           "machine": calls[-1].get("machine")}
        return v

    def preview(self, roster: list[dict[str, Any]], goal: str = "") -> dict[str, Any]:
        """The graph a roster gets, without states (a saved team's detail page): the rows of ``view``.
        Stations outside the six give no rows."""
        nodes = self._nodes(roster, goal) if roster else []
        rows = []
        for key, label in ROWS:
            row = [n for n in nodes if n["row"] == key]
            if row:
                rows.append({"key": key, "label": label, "cond": key in COND_ROWS, "active": key not in COND_ROWS,
                             "nodes": [{"id": n["id"], "member": n["member"], "agent_id": n["agent_id"],
                                        "display_name": n["display_name"], "avatar": n["avatar"], "state": "pending",
                                        "active": n["active"], "inputs": n["depends_on"], "title": n["title"]}
                                       for n in row]})
        return {"rows": rows}

    def report_text(self, plan_id: str) -> str:
        p = self.get(plan_id)
        if not p.get("report"):
            raise PlanError("no report yet", 404)
        return p["report"]["text"]

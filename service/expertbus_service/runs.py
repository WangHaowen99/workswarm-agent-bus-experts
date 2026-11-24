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
  stops whatever reads the checks until the user decides.

Two shapes, one engine: the leader's steps (contracts §9.6, one row per step)
or the six stations of the annual report (§4.2, when no steps are given).
Nodes carry the links the engine follows: a check its ``targets``, a revision
what it ``revises``, a re-check the check it is ``of``.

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
from .plan import (DUTY, KEYS, RESERVED_KEYS, TOPICS, load_capabilities, order_steps, recheck_duty, revise_duty,
                   step_content)

LOG = logging.getLogger("expertbus.runs")

# rows of the card, top to bottom; the conditional ones only run after a failed check
ROWS = [("data", "查数"), ("ana", "分析"), ("chart", "图表"), ("draft", "写作"), ("check", "核验"),
        ("revise", "修订"), ("recheck", "复核"), ("review", "审阅"), ("final", "主编")]
COND_ROWS = ("revise", "recheck", "review")
COND_LABELS = dict(ROWS[5:8])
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
    def __init__(self, bus: Any, registry: Any, state_dir: Path | None, capabilities_path: Path | None = None) -> None:
        self.bus = bus
        self.registry = registry
        self.capabilities_path = capabilities_path  # None: the platform catalog next to the package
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
                team_id: str = "", steps: list[dict[str, Any]] | None = None,
                selection_id: str | None = None) -> dict[str, Any]:
        """The graph for a finished exploration or readiness check (idempotent per source).

        With ``steps`` (the selection's steps, contracts §9.5) the graph is built from them and
        ``roster`` is not read; without, from the six-station roster."""
        pid = plan_id_for(source_id)
        if pid in self.plans:
            return self.plans[pid]
        p = {"plan_id": pid, "source": {"kind": source_kind, "id": source_id}, "team_id": team_id, "goal": goal,
             "created_at": iso(time.time()), "state": "proposed", "paused": False, "confirmed_at": None,
             "confirmations": [], "nodes": [], "calls": {}, "results": {},
             "review": None, "report": None, "log": []}
        if steps:
            p["nodes"], p["rows"] = self._step_graph(steps, goal)
            if not any(n["agent_id"] for n in p["nodes"]):
                raise PlanError("no roster yet", 409)
            p["steps"] = [{k: s.get(k) for k in ("key", "title", "capability", "kind", "depends_on", "duty", "chosen",
                                                  "unfilled")} for s in steps]
            p["selection_id"] = selection_id or source_id
        elif roster:
            p["nodes"] = self._nodes(roster, goal)
        else:
            raise PlanError("no roster yet", 409)
        self.plans[pid] = p
        self._save(p, "proposed")
        return p

    def _check_capabilities(self) -> set[str]:
        return {c["id"] for c in load_capabilities(self.capabilities_path) if c.get("check") is True}

    def _step_graph(self, steps: list[dict[str, Any]], goal: str) -> tuple[list[dict[str, Any]], list[list[str]]]:
        """One row per step in dependency order (key = step key, label = step title); a check step adds
        the revise, re-check and review rows right after the last check row. A step without an expert
        stays on the graph as ``unfilled``: the user sees the gap and cannot confirm."""
        try:
            ordered = order_steps([{**s, "depends_on": list(s.get("depends_on") or [])} for s in steps])
        except ValueError as exc:
            raise PlanError(str(exc), 400) from exc
        reserved = [s["key"] for s in ordered if s["key"] in RESERVED_KEYS]
        if reserved:
            raise PlanError(f"step key {reserved[0]} is reserved", 400)
        check_caps = self._check_capabilities()
        nodes: list[dict[str, Any]] = []
        rows: list[list[str]] = []
        by_key: dict[str, dict[str, Any]] = {}
        by_id: dict[str, dict[str, Any]] = {}
        for s in ordered:
            chosen = s.get("chosen") if isinstance(s.get("chosen"), dict) else None
            member = str(chosen.get("family") or chosen.get("agent_id") or "") if chosen else ""
            deps = [by_key[d]["id"] for d in s["depends_on"]]
            n = {"id": f"{s['key']}-{member}" if member else s["key"], "row": s["key"], "station": s["title"],
                 "kind": "check" if s.get("capability") in check_caps else "work", "cond": None,
                 "member": member, "agent_id": str(chosen.get("agent_id") or "") if chosen else "",
                 "display_name": str(chosen.get("display_name") or member) if chosen else "",
                 "avatar": str(chosen.get("avatar") or "") if chosen else "",
                 "title": s["title"], "content": step_content(str(s.get("duty") or ""), goal),
                 "depends_on": deps, "state": "pending" if chosen else "unfilled", "active": True,
                 "step": s["key"], "capability": s.get("capability"), "step_kind": s.get("kind"),
                 "version": chosen.get("version") if chosen else None}
            if not chosen:
                n["unfilled"] = str(s.get("unfilled") or "没有可用的专家")
            if n["kind"] == "check":
                n["targets"] = [d for d in deps if by_id[d]["kind"] != "check"]
            nodes.append(n)
            by_key[s["key"]] = by_id[n["id"]] = n
            rows.append([s["key"], s["title"]])
        checks = [n for n in nodes if n["kind"] == "check"]
        branch = self._step_branch(by_id, checks, goal)
        if branch:
            at = 1 + max(i for i, (key, _) in enumerate(rows) if by_key[key]["kind"] == "check")
            rows[at:at] = [[r, COND_LABELS[r]] for r in COND_ROWS if any(b["row"] == r for b in branch)]
            nodes.extend(branch)
        ids = [n["id"] for n in nodes]
        if len(set(ids)) != len(ids):
            raise PlanError("two steps give the same node id; rename a step key", 400)
        return nodes, rows

    @staticmethod
    def _step_branch(by_id: dict[str, dict[str, Any]], checks: list[dict[str, Any]],
                     goal: str) -> list[dict[str, Any]]:
        """Revise every step a check verifies (by its expert), re-check with every checker, then review."""
        targets = [t for t in dict.fromkeys(t for c in checks for t in c["targets"]) if by_id[t]["member"]]
        if not targets:
            return []
        out: list[dict[str, Any]] = []

        def copy(src: dict[str, Any], row: str, title: str, duty: str, deps: list[str], **link: Any) -> str:
            nid = f"{row}-{src['member']}"
            if any(m["id"] == nid for m in out):
                nid = f"{row}-{src['step']}-{src['member']}"
            out.append({**{k: src[k] for k in ("member", "agent_id", "display_name", "avatar", "step", "capability",
                                               "step_kind", "version")},
                        "id": nid, "row": row, "station": COND_LABELS[row], "kind": row, "cond": "fail",
                        "title": title, "content": step_content(duty, goal), "depends_on": deps,
                        "state": "pending", "active": False, **link})
            return nid

        check_ids = [c["id"] for c in checks]
        revised = {}
        for t in targets:
            tn = by_id[t]
            revised[t] = copy(tn, "revise", f"修订：{tn['title']}", revise_duty(tn["title"]), check_ids, revises=t)
        rechecks = []
        for c in checks:
            mine = [t for t in c["targets"] if t in revised]
            if not mine or not c["member"]:
                continue
            what = "、".join(by_id[t]["title"] for t in mine)
            rechecks.append(copy(c, "recheck", f"复核：{c['title']}", recheck_duty(what),
                                 [revised[t] for t in mine], of=c["id"]))
        out.append({"id": "review", "row": "review", "station": "审阅", "kind": "review", "cond": "refail",
                    "member": USER, "agent_id": USER, "display_name": "你", "avatar": "", "title": "审阅",
                    "content": "", "depends_on": rechecks, "state": "pending", "active": False})
        return out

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
                duty: str = "", title: str = "", **link: Any) -> str:
            aid = str(r["agent_id"])
            prof = self._profile(aid)
            nid = f"{row}-{aid}"
            nodes.append({"id": nid, "row": row, "station": station, "kind": kind, "cond": cond,
                          "member": aid, "agent_id": aid,
                          "display_name": str(r.get("display_name") or (prof.display_name if prof else aid)),
                          "avatar": str(r.get("avatar") or (prof.avatar if prof else "")),
                          "title": title or f"{station}：{TOPICS.get(aid) or (prof.display_name if prof else aid)}",
                          "content": f"任务：{goal}\n本工位（{station}）：{duty or DUTY.get(station, '完成本工位的工作。')}",
                          "depends_on": deps, "state": "pending", "active": cond is None, **link})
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
            link = {"targets": list(ids.get("draft", []))} if kind == "check" else {}
            for r in by[station]:
                add(row, station, r, deps, kind, **link)
            upstream = ids[row]
        writer = next((r for r in by.get("写作", [])), None)
        checkers = by.get("核验", [])
        if writer and checkers:
            # the branch rows exist from the start (dashed on the card) and run only when a check fails
            rv = add("revise", "修订", writer, list(ids["check"]), "revise", cond="fail", duty=DUTY_REVISE,
                     title="修订：按核验意见改稿", revises=ids["draft"][0])
            for c in checkers:
                add("recheck", "复核", c, [rv], "recheck", cond="fail", duty=DUTY_RECHECK,
                    title=f"复核：{TOPICS.get(str(c['agent_id'])) or '复核修订稿'}", of=f"check-{c['agent_id']}")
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
    def _kind(p: dict[str, Any], kind: str) -> list[dict[str, Any]]:
        return [n for n in p["nodes"] if n["kind"] == kind]

    def _targets(self, p: dict[str, Any], check: dict[str, Any]) -> list[str]:
        """What a check verifies (graphs saved before the links existed: the draft)."""
        if "targets" in check:
            return list(check["targets"])
        return [m["id"] for m in self._row(p, "draft")]

    def _revises(self, p: dict[str, Any], revise: dict[str, Any]) -> str:
        return revise.get("revises") or next((m["id"] for m in self._row(p, "draft")), "")

    def _of(self, p: dict[str, Any], recheck: dict[str, Any]) -> dict[str, Any] | None:
        """The check a re-check repeats."""
        return self.node(p, recheck.get("of") or "check" + recheck["id"][len("recheck"):])

    def _checks_read_by(self, p: dict[str, Any], n: dict[str, Any]) -> list[dict[str, Any]]:
        """The checks a step waits for (the editor in the six stations); never a branch node."""
        if n["cond"]:
            return []
        return [m for m in (self.node(p, d) for d in n["depends_on"]) if m is not None and m["kind"] == "check"]

    def _rechecks_of(self, p: dict[str, Any], checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ids = {c["id"] for c in checks}
        return [m for m in self._kind(p, "recheck") if (self._of(p, m) or {}).get("id") in ids]

    @staticmethod
    def task_id(p: dict[str, Any], node_id: str) -> str:
        return f"{p['plan_id']}-{node_id}"

    def graph_digest(self, p: dict[str, Any]) -> str:
        return _digest([[n["id"], n["agent_id"], n["depends_on"], n["cond"]] for n in p["nodes"]])

    # ---- user decisions (card buttons) -----------------------------------------------------------

    def confirm(self, plan_id: str) -> dict[str, Any]:
        p = self.get(plan_id)
        vacant = [n["title"] for n in p["nodes"] if n["state"] == "unfilled"]
        if p["state"] == "proposed" and vacant:
            raise PlanError("「" + "」「".join(vacant) + "」没有可用的专家，不能开工")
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
            if p.get("steps") and self._finished(p):
                self._report_steps(p)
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
                if "version" in m:
                    m["version"] = getattr(prof, "version", None)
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
        if self._checks_read_by(p, n) and (rv := self.node(p, "review")) is not None and rv["active"] \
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
        # a taken branch inserts itself before whoever reads the checks (the editor in the six stations)
        deps += [m["id"] for m in self._rechecks_of(p, self._checks_read_by(p, n)) if m["active"]]
        return [d for d in deps if (self.node(p, d) or {}).get("member") != USER]

    def _replacement(self, p: dict[str, Any], n: dict[str, Any]) -> dict[str, Any] | None:
        """An online expert for the same step: one declaring the same capability (a data capability only
        within the member's family, contracts §9.1), or the same station in the six-station graph."""
        taken = {m["agent_id"] for m in p["nodes"]}
        for e in self.registry.experts():
            if e["agent_id"] in taken or not e.get("online"):
                continue
            if n.get("capability"):
                if n["capability"] not in {t.get("id") for t in e.get("tasks") or []} \
                        or (e.get("review") or {}).get("ok") is False \
                        or (n.get("step_kind") == "data" and (e.get("family") or e["agent_id"]) != n["member"]):
                    continue
            elif n["station"] not in (e.get("stations") or []):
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

    def latest(self, p: dict[str, Any], node_id: str) -> str:
        """The newest formal version of a step's work: its revision once that has a result."""
        rv = next((m for m in self._kind(p, "revise")
                   if self._revises(p, m) == node_id and m["id"] in p["results"]), None)
        return rv["id"] if rv is not None else node_id

    def latest_draft(self, p: dict[str, Any]) -> str | None:
        """The six-station chapter draft: the revision once done, else the writer's draft."""
        rv = next((m for m in self._row(p, "revise") if m["id"] in p["results"]), None)
        if rv is not None:
            return rv["id"]
        return next((m["id"] for m in self._row(p, "draft") if m["id"] in p["results"]), None)

    def _brief(self, p: dict[str, Any], n: dict[str, Any]) -> str:
        head = f"# {n['title']}\n\n{n['content']}"
        checks = self._checks_read_by(p, n)
        if n["kind"] == "work" and not checks:
            return "\n\n".join(x for x in (head, self._upstream(p, n["depends_on"])) if x)
        if n["kind"] in ("check", "recheck"):
            check = n if n["kind"] == "check" else self._of(p, n)
            work = [self.latest(p, t) for t in self._targets(p, check)] if check else []
            return "\n\n".join(x for x in (head, self._upstream(p, work)) if x)
        if n["kind"] == "revise":
            target = self._revises(p, n)
            issues = self._issue_lines(p, [c for c in self._kind(p, "check") if target in self._targets(p, c)])
            return "\n\n".join([head, "## 核验意见\n\n" + (issues or "（无）"), self._upstream(p, [target])])
        # whoever reads the checks (the editor): verdicts in the body, only the checked work under 上游交付
        rechecks = self._rechecks_of(p, checks)
        body = "## 核验结论\n\n" + self._verdict_lines(p, rechecks if any(m["active"] for m in rechecks) else checks)
        if (p.get("review") or {}).get("decision") == "continue":
            body += ("\n\n## 未解决的问题（用户选择继续汇总，不算通过，必须写进定稿意见）\n\n"
                     + self._issue_lines(p, rechecks))
        if n["kind"] == "final":
            draft = self.latest_draft(p)
            work = [draft] if draft else []
        else:
            check_ids = {c["id"] for c in checks}
            work = list(dict.fromkeys([self.latest(p, t) for c in checks for t in self._targets(p, c)]
                                      + [d for d in n["depends_on"] if d not in check_ids]))
        return "\n\n".join([head, body, self._upstream(p, work)])

    @staticmethod
    def _verdict_lines(p: dict[str, Any], checks: list[dict[str, Any]]) -> str:
        lines = []
        for m in checks:
            v = (p["results"].get(m["id"]) or {}).get("verdict") or {}
            state = "通过" if v.get("passed") else "不通过（%d 处）" % v.get("failed", 0)
            lines.append(f"- {m['display_name']}：{state}")
        return "\n".join(lines)

    @staticmethod
    def _issue_lines(p: dict[str, Any], checks: list[dict[str, Any]]) -> str:
        out = []
        for m in checks:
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
        elif p.get("steps") and self._finished(p):
            self._report_steps(p)
        self._save(p, "node", node_id=n["id"])
        return {"ok": True, "board": self._board(p)}

    def _branch(self, p: dict[str, Any], n: dict[str, Any]) -> None:
        if n["kind"] == "check":
            checks = self._kind(p, "check")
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
            rechecks = self._kind(p, "recheck")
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
        before it completes its own task, so whoever reads the checks (the editor) never starts in between."""
        readers = [self.task_id(p, m["id"]) for m in p["nodes"] if self._checks_read_by(p, m)]
        out = []
        for m in p["nodes"]:
            if m["cond"] == "fail" and m["active"]:
                out.append({"task_id": self.task_id(p, m["id"]), "title": m["title"], "content": m["content"],
                            "assignee": m["member"],
                            "depends_on": [self.task_id(p, d) for d in m["depends_on"]],
                            "depended_by": readers})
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

    @staticmethod
    def _finished(p: dict[str, Any]) -> bool:
        """Every node has its formal result, was skipped, was decided by the user, or is a branch not taken."""
        return all(n["id"] in p["results"] or n["state"] in ("skipped", "done") or (n["cond"] and not n["active"])
                   for n in p["nodes"])

    def _report_steps(self, p: dict[str, Any]) -> None:
        """A step graph's deliverable: the newest version of the checked work and of the last steps,
        then the check verdicts and whatever read them (an editor's opinion)."""
        steps = [n for n in p["nodes"] if not n["cond"]]
        used = {d for n in steps for d in n["depends_on"]}
        checks = self._kind(p, "check")
        body = list(dict.fromkeys(self.latest(p, t) for c in checks for t in self._targets(p, c)))
        tail = []
        for n in steps:
            if n["id"] in used or n["kind"] == "check":
                continue
            if self._checks_read_by(p, n):
                tail.append(f"## {n['title']}\n\n{(p['results'].get(n['id']) or {}).get('text', '').strip()}")
            elif n["id"] not in body:
                body.append(n["id"])
        text = "\n\n".join((p["results"].get(i) or {}).get("text", "").strip() for i in body).strip()
        if checks:
            rechecks = self._kind(p, "recheck")
            shown = rechecks if any(m["active"] for m in rechecks) else checks
            tail.insert(0, "## 核验结论\n\n" + self._verdict_lines(p, shown))
        open_issues = 0
        if (p.get("review") or {}).get("decision") == "continue":
            open_issues = len(p["review"]["issues"])
            tail.insert(1, "## 未解决的问题\n\n" + self._issue_lines(p, self._kind(p, "recheck")))
        first = self.node(p, body[0]) if body else None
        title = next((ln.lstrip("#").strip() for ln in text.splitlines() if ln.startswith("#")), "") \
            or (first["title"] if first else p["goal"])
        doc = text if text.startswith("# ") else f"# {title}\n\n{text}"
        if tail:
            doc += "\n\n---\n\n" + "\n\n".join(tail)
        doc += "\n"
        p["report"] = {"title": title, "text": doc, "digest": _digest(doc),
                       "chars": len(re.sub(r"\s|〔p\.\d+〕|[#*|>-]", "", text)),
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
                spawn.append({"member_name": n["member"], "display_name": n["display_name"], "cli_agent": "agentbus",
                              "desc": self._spawn_desc(p, n)})
            if n["cond"]:
                continue
            tasks.append({"task_id": self.task_id(p, n["id"]), "title": n["title"], "assignee": n["member"],
                          "depends_on": [self.task_id(p, d) for d in n["depends_on"]], "content": n["content"]})
        return {"plan_id": plan_id, "spawn": spawn, "tasks": tasks}

    def _spawn_desc(self, p: dict[str, Any], n: dict[str, Any]) -> str:
        """Station and duty (six stations), or the member's steps and what the expert does."""
        if p.get("steps"):
            prof = self._profile(n["agent_id"])
            steps = "、".join(m["title"] for m in p["nodes"] if m["member"] == n["member"] and not m["cond"])
            return f"{steps}：{prof.description}" if prof and prof.description else steps
        prof = self._profile(n["member"])
        duty = prof.description if prof and prof.description else DUTY.get(n["station"], "")
        return f"{n['station']}工位：{duty}".rstrip("：")

    # ---- views -----------------------------------------------------------------------------------

    def view(self, plan_id: str) -> dict[str, Any]:
        p = self.get(plan_id)
        rows = []
        for key, label in p.get("rows") or ROWS:
            nodes = self._row(p, key)
            if not nodes:
                continue
            rows.append({"key": key, "label": label, "cond": key in COND_ROWS,
                         "active": any(n["active"] for n in nodes),
                         "nodes": [self._node_view(p, n) for n in nodes]})
        checks, rechecks = self._kind(p, "check"), self._kind(p, "recheck")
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
                "source": p["source"], "selection_id": p.get("selection_id")}

    def _node_view(self, p: dict[str, Any], n: dict[str, Any]) -> dict[str, Any]:
        res = p["results"].get(n["id"])
        calls = [c for c in p["calls"].values() if c["node_id"] == n["id"]]
        online = None
        if n["member"] != USER and n["agent_id"]:
            online = (self.registry.expert(n["agent_id"]) or {}).get("online", 0)
        v: dict[str, Any] = {"id": n["id"], "member": n["member"], "agent_id": n["agent_id"],
                             "display_name": n["display_name"],
                             "avatar": n["avatar"], "state": n["state"], "active": n["active"],
                             "issues": n.get("issues"), "online": online, "replacement": n.get("replacement"),
                             "inputs": n["depends_on"], "title": n["title"], **self._step_fields(n)}
        if res is not None:
            v["record"] = {"instance": res.get("instance"), "machine": res.get("machine"), "model": res.get("model"),
                           "elapsed_s": res.get("elapsed_s"), "attempt": res.get("attempt"),
                           "reused": res.get("reused", False)}
        elif calls:
            v["record"] = {"attempt": calls[-1]["attempt"], "instance": calls[-1].get("instance"),
                           "machine": calls[-1].get("machine")}
        return v

    @staticmethod
    def _step_fields(n: dict[str, Any]) -> dict[str, Any]:
        """``version``, ``capability``, ``step`` (null in the six stations); ``unfilled`` on a vacant step."""
        out = {"version": n.get("version"), "capability": n.get("capability"), "step": n.get("step")}
        if n["state"] == "unfilled":
            out["unfilled"] = n.get("unfilled")
        return out

    def preview(self, roster: list[dict[str, Any]], goal: str = "",
                steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """The graph a roster (or a saved team's steps) gets, without states (a saved team's detail page):
        the rows of ``view``. Stations outside the six give no rows."""
        if steps:
            nodes, order = self._step_graph(steps, goal)
        else:
            nodes, order = (self._nodes(roster, goal) if roster else []), ROWS
        rows = []
        for key, label in order:
            row = [n for n in nodes if n["row"] == key]
            if row:
                rows.append({"key": key, "label": label, "cond": key in COND_ROWS, "active": key not in COND_ROWS,
                             "nodes": [{"id": n["id"], "member": n["member"], "agent_id": n["agent_id"],
                                        "display_name": n["display_name"], "avatar": n["avatar"],
                                        "state": "unfilled" if n["state"] == "unfilled" else "pending",
                                        "active": n["active"], "inputs": n["depends_on"], "title": n["title"],
                                        **self._step_fields(n)}
                                       for n in row]})
        return {"rows": rows}

    def report_text(self, plan_id: str) -> str:
        p = self.get(plan_id)
        if not p.get("report"):
            raise PlanError("no report yet", 404)
        return p["report"]["text"]

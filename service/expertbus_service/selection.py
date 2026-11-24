"""Choosing experts step by step (contracts §9.4–§9.6).

A task is split into steps; each step asks for one capability of the catalog.
For every step the same rules pick the expert, from evidence the platform
measured; a model (the Loop Forest recruiter) may only write the reason.

    candidates  every expert version whose card declares the capability
    gate 1      granted   RDC admits the initiator to the expert
                released  the card passed the platform review and has an acceptance score >= 60
                online    at least one online instance
    gate 2      evidence  acceptance {score, at, suite} and runs {calls, ok, avg_s, check_pass}
    gate 3      rank      process: highest version per family, then acceptance desc, check_pass desc
                          (null last), ok/calls desc, avg_s asc, agent_id asc; load never counts.
                          data: the catalog names the family; its highest eligible version, no ranking.

``decide`` is the whole rule and a pure function of the candidate snapshot, so
``replay`` can recompute every recorded selection and say whether the rules
still give the same answer. Each selection is written to
``<state_dir>/selections/<selection_id>.json`` (temporary file, then rename).

The initiator's token lives only on the in-memory ``Selection`` and is dropped
when the selection closes; the record keeps the verified identity, never the token.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .acceptance import AcceptanceStore
from .catalog import CapabilityCatalog, Profile, version_key
from .config import iso
from .initiator import Initiator, InitiatorError, InitiatorVerifier
from .registry import Registry

LOG = logging.getLogger("expertbus.selection")
Emit = Callable[..., None]

STEP_KEY = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
MAX_STEPS = 12
PASS_SCORE = 60
REASON_MAX = 120
GATES = ("granted", "released", "online")


# ---- steps (§9.6) ---------------------------------------------------------------------------------------

@dataclass
class Step:
    key: str
    title: str
    capability: str
    depends_on: list[str] = field(default_factory=list)
    duty: str = ""

    def public(self) -> dict[str, Any]:
        return {"key": self.key, "title": self.title, "capability": self.capability,
                "depends_on": list(self.depends_on), "duty": self.duty}


def validate_steps(steps: Any, catalog: CapabilityCatalog) -> list[Step]:
    """Parse and check the steps of a task; returns them in dependency order (stable).

    Raises ValueError with a reason the team leader can act on."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("steps 至少要有一步")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"steps 最多 {MAX_STEPS} 步，现在是 {len(steps)} 步")
    parsed: list[Step] = []
    for i, raw in enumerate(steps, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"第 {i} 步不是对象")
        key = raw.get("key")
        if not isinstance(key, str) or not STEP_KEY.match(key):
            raise ValueError(f"第 {i} 步的 key「{key}」不合格：小写字母开头，只含小写字母、数字和 -，最长 24 个字符")
        if any(s.key == key for s in parsed):
            raise ValueError(f"步骤 key「{key}」重复了")
        cap = raw.get("capability")
        if not isinstance(cap, str) or cap not in catalog:
            known = "、".join(catalog.capabilities)
            raise ValueError(f"步骤 {key} 的能力「{cap}」不在能力目录里；可用：{known}")
        deps = raw.get("depends_on") if raw.get("depends_on") is not None else []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise ValueError(f"步骤 {key} 的 depends_on 要是 key 的列表")
        title = raw.get("title") if isinstance(raw.get("title"), str) and raw["title"].strip() else None
        cap_obj = catalog.get(cap)
        assert cap_obj is not None
        duty = raw.get("duty") if isinstance(raw.get("duty"), str) else ""
        parsed.append(Step(key=key, title=(title or cap_obj.name).strip()[:40], capability=cap,
                           depends_on=list(dict.fromkeys(deps)), duty=duty.strip()[:2000]))
    keys = {s.key for s in parsed}
    for s in parsed:
        for d in s.depends_on:
            if d == s.key:
                raise ValueError(f"步骤 {s.key} 不能依赖它自己")
            if d not in keys:
                raise ValueError(f"步骤 {s.key} 依赖的「{d}」不是已有的步骤 key")
    return _topological(parsed)


def _topological(steps: list[Step]) -> list[Step]:
    order: list[Step] = []
    done: set[str] = set()
    left = list(steps)
    while left:
        ready = [s for s in left if all(d in done for d in s.depends_on)]
        if not ready:
            raise ValueError("步骤依赖有环：" + _cycle(left))
        s = ready[0]  # stable: the first step (in the given order) whose inputs are all earlier
        order.append(s)
        done.add(s.key)
        left.remove(s)
    return order


def _cycle(steps: list[Step]) -> str:
    deps = {s.key: [d for d in s.depends_on if any(t.key == d for t in steps)] for s in steps}
    path: list[str] = []
    node = steps[0].key
    while node not in path:
        path.append(node)
        node = deps[node][0]
    return " → ".join(path[path.index(node):] + [node])


# ---- the rule (pure) ------------------------------------------------------------------------------------


def short_version(v: str | None, missing: str = "无版本号") -> str:
    """How people read versions (cards, plugin page): 1.0.0 -> v1.0; 2.0 -> v2.0."""
    m = re.match(r"v?(\d+)\.(\d+)", v or "")
    return f"v{m.group(1)}.{m.group(2)}" if m else (v or missing)

def failed_gates(gates: dict[str, Any], require_initiator: bool) -> list[str]:
    """Names of the gates a candidate does not pass. ``granted: "unknown"`` passes only when the platform
    does not require an initiator (§9.3)."""
    out = []
    g = gates.get("granted")
    if not (g is True or (g == "unknown" and not require_initiator)):
        out.append("granted")
    if gates.get("released") is not True:
        out.append("released")
    if gates.get("online") is not True:
        out.append("online")
    return out


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def ok_rate(runs: dict[str, Any] | None) -> float | None:
    runs = runs or {}
    calls, ok = _num(runs.get("calls")), _num(runs.get("ok"))
    return ok / calls if calls and ok is not None else None


def evidence_key(c: dict[str, Any]) -> tuple:
    """Sort key of an eligible candidate: acceptance desc, check_pass desc (null last), ok/calls desc
    (no calls last), avg_s asc (null last), agent_id asc. Load is not an input."""
    ev = c.get("evidence") or {}
    acc = _num((ev.get("acceptance") or {}).get("score"))
    runs = ev.get("runs") or {}
    cp, rate, avg = _num(runs.get("check_pass")), ok_rate(runs), _num(runs.get("avg_s"))
    return (-(acc if acc is not None else -1.0), cp is None, -(cp or 0.0), rate is None, -(rate or 0.0),
            avg is None, avg or 0.0, str(c.get("agent_id") or ""))


def _newer(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """a is the version to keep over b (higher version; equal versions: smaller agent_id)."""
    ka, kb = version_key(str(a.get("version") or "")), version_key(str(b.get("version") or ""))
    return ka > kb or (ka == kb and str(a["agent_id"]) < str(b["agent_id"]))


def decide(kind: str, family: str | None, candidates: list[dict[str, Any]], require_initiator: bool) -> dict[str, Any]:
    """The selection rule of one step.

    ``candidates``: ``[{agent_id, family, version, gates, evidence}]``. Returns
    ``{chosen, order, decisions: {agent_id: {decision, rank, failed, superseded_by}}}``; ``order`` is the
    ranking (process) or the chosen one alone (data)."""
    out: dict[str, dict[str, Any]] = {}
    eligible = []
    for c in candidates:
        aid = str(c["agent_id"])
        failed = failed_gates(c.get("gates") or {}, require_initiator)
        if kind == "data" and str(c.get("family") or aid) != family:
            failed.append("family")
        out[aid] = {"decision": "ineligible" if failed else "pending", "rank": None, "failed": failed,
                    "superseded_by": None}
        if not failed:
            eligible.append(c)
    top: dict[str, dict[str, Any]] = {}
    for c in eligible:
        fam = str(c.get("family") or c["agent_id"])
        if fam not in top or _newer(c, top[fam]):
            top[fam] = c
    for c in eligible:
        best = top[str(c.get("family") or c["agent_id"])]
        if best is not c:
            out[str(c["agent_id"])].update(decision="superseded", superseded_by=str(best["agent_id"]))
    ranked = sorted(top.values(), key=evidence_key)
    if kind == "data":
        ranked = ranked[:1]  # one family can pass: the one the catalog names
    for i, c in enumerate(ranked):
        out[str(c["agent_id"])].update(decision="chosen" if i == 0 else "rejected",
                                       rank=(i + 1) if kind != "data" else None)
    chosen = str(ranked[0]["agent_id"]) if ranked else None
    return {"chosen": chosen, "order": [str(c["agent_id"]) for c in ranked], "decisions": out}


# ---- reasons (templates; the recruiter's model may replace the chosen one) ---------------------------

def _pct(x: float) -> str:
    return f"{round(x * 100)}%"


def _secs(x: float) -> str:
    return f"{round(x, 1):g}"


def evidence_text(c: dict[str, Any]) -> str:
    ev = c.get("evidence") or {}
    acc = (ev.get("acceptance") or {}).get("score")
    runs = ev.get("runs") or {}
    parts = [f"验收 {acc:g} 分" if isinstance(acc, (int, float)) else "没有验收成绩"]
    if _num(runs.get("check_pass")) is not None:
        parts.append(f"核验通过率 {_pct(runs['check_pass'])}")
    if runs.get("calls"):
        parts.append(f"成功 {runs.get('ok', 0)}/{runs['calls']}")
    if _num(runs.get("avg_s")) is not None:
        parts.append(f"平均 {_secs(runs['avg_s'])} 秒")
    return " · ".join(parts)


def edge(a: dict[str, Any], b: dict[str, Any]) -> str:
    """Why a ranks above b: the first sort key that tells them apart."""
    ka, kb = evidence_key(a), evidence_key(b)
    ea, eb = a.get("evidence") or {}, b.get("evidence") or {}
    ra, rb = ea.get("runs") or {}, eb.get("runs") or {}
    if ka[0] != kb[0]:
        return f"验收 {(ea.get('acceptance') or {}).get('score', 0):g} 分对 {(eb.get('acceptance') or {}).get('score', 0):g} 分"
    if ka[1:3] != kb[1:3]:
        cb = _num(rb.get("check_pass"))
        return f"验收同分，核验通过率 {_pct(ra['check_pass'])} 对 {_pct(cb) if cb is not None else '无记录'}"
    if ka[3:5] != kb[3:5]:
        return (f"验收和核验相同，成功率 {ra.get('ok', 0)}/{ra.get('calls', 0)} 对 "
                + (f"{rb.get('ok', 0)}/{rb['calls']}" if rb.get("calls") else "无调用记录"))
    if ka[5:7] != kb[5:7]:
        return (f"其余相同，平均耗时 {_secs(ra['avg_s'])} 秒对 "
                + (f"{_secs(rb['avg_s'])} 秒" if _num(rb.get("avg_s")) is not None else "无记录"))
    return "证据完全相同，按编号排序"


def gate_texts(c: dict[str, Any], failed: list[str], require_initiator: bool, family: str | None = None,
               owner: str = "") -> list[str]:
    out = []
    g = (c.get("gates") or {}).get("granted")
    if "family" in failed:
        out.append(f"数据类能力只由{owner or '目录'}指定的 {family} 族提供")
    if "granted" in failed:
        out.append("未开通：发起人的角色不能调用它" if g is False else "未开通：没有核验到发起人，平台要求核验")
    if "released" in failed:
        rv = c.get("review") or {}
        acc = (c.get("evidence") or {}).get("acceptance")
        if rv and not rv.get("ok", True):
            out.append("未发布：名片核对不过（" + "；".join(rv.get("problems") or [])[:60] + "）")
        elif not acc:
            out.append("未发布：还没有验收成绩")
        else:
            out.append(f"未发布：验收 {acc.get('score', 0):g} 分，低于 {PASS_SCORE} 分")
    if "online" in failed:
        out.append(f"离线：0/{(c.get('instances') or {}).get('total', 0)} 个实例在线")
    return out


def explain(step: dict[str, Any], outcome: dict[str, Any], require_initiator: bool) -> tuple[dict[str, str], str | None]:
    """Template reasons per candidate and the unfilled reason (None when someone was chosen)."""
    cands = {c["agent_id"]: c for c in step["candidates"]}
    dec = outcome["decisions"]
    kind, family, owner = step.get("kind"), step.get("family"), step.get("owner") or ""
    order = [cands[a] for a in outcome["order"]]
    win = order[0] if order else None
    reasons: dict[str, str] = {}
    unknown = "（没有核验发起人是否开通）"
    for aid, c in cands.items():
        d = dec[aid]
        note = unknown if (c.get("gates") or {}).get("granted") == "unknown" and d["decision"] in ("chosen", "rejected") else ""
        if d["decision"] == "ineligible":
            reasons[aid] = "没过资格：" + "；".join(gate_texts(c, d["failed"], require_initiator, family, owner))
        elif d["decision"] == "superseded":
            top = cands[d["superseded_by"]]
            reasons[aid] = f"同族有更高版本 {top.get('display_name') or top['agent_id']} {short_version(top.get('version'))}，只留最高版本"
        elif d["decision"] == "chosen" and kind == "data":
            reasons[aid] = f"数据类能力，由{owner}指定：{c.get('display_name') or c.get('family')} {short_version(c.get('version'), '')}".rstrip() + note
        elif d["decision"] == "chosen":
            if len(order) == 1 and any(x["superseded_by"] == aid for x in dec.values()):
                # older versions of its family passed the gates too: it is the only one ranked, not the only one eligible
                reasons[aid] = f"过三关的同族最高版本 {short_version(c.get('version'))}：{evidence_text(c)}{note}"
            elif len(order) == 1:
                reasons[aid] = f"唯一过三关的候选：{evidence_text(c)}{note}"
            else:
                reasons[aid] = f"排第 1/{len(order)}：{evidence_text(c)}；胜过{order[1].get('display_name')}（{edge(c, order[1])}）{note}"
        else:  # rejected: eligible, ranked below the winner
            assert win is not None
            reasons[aid] = f"排第 {d['rank']}/{len(order)}：{evidence_text(c)}；不如{win.get('display_name')}（{edge(win, c)}）"
    if win is not None:
        return reasons, None
    cap = step.get("capability")
    if not cands:
        return reasons, f"没有专家的名片声明了能力 {cap}"
    why = "；".join(f"{c.get('display_name') or a}：{'、'.join(gate_texts(c, dec[a]['failed'], require_initiator, family, owner))}"
                   for a, c in cands.items() if dec[a]["decision"] == "ineligible")
    if kind == "data":
        own = [c for c in cands.values() if str(c.get("family")) == family]
        if not own:
            return reasons, f"数据类能力，由{owner}指定的 {family} 族没有专家声明它"
        return reasons, f"数据类能力，由{owner}指定的 {family} 族没有过三关的版本：{why}"
    return reasons, f"{len(cands)} 位候选都没过资格：{why}"


# ---- evidence from the formal results (runs.py, read only) ---------------------------------------------

def run_stats(plans: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per agent_id over every graph: ``calls`` calls, ``ok`` formal results, ``avg_s`` mean elapsed time of
    the results, ``check_pass`` share of passed verdicts of the check nodes fed directly by its results."""
    calls: Counter[str] = Counter()
    ok: Counter[str] = Counter()
    secs: dict[str, list[float]] = defaultdict(list)
    judged: Counter[str] = Counter()
    passed: Counter[str] = Counter()
    for p in plans:
        if not isinstance(p, dict):
            continue
        nodes = {n.get("id"): n for n in p.get("nodes") or [] if isinstance(n, dict)}
        for c in (p.get("calls") or {}).values():
            if isinstance(c, dict) and c.get("agent_id"):
                calls[str(c["agent_id"])] += 1
        results = {k: v for k, v in (p.get("results") or {}).items() if isinstance(v, dict)}
        for r in results.values():
            aid = str(r.get("agent_id") or "")
            if not aid:
                continue
            ok[aid] += 1
            if _num(r.get("elapsed_s")) is not None:
                secs[aid].append(float(r["elapsed_s"]))
        for nid, r in results.items():
            v = r.get("verdict")
            if not isinstance(v, dict):
                continue
            for dep in (nodes.get(nid) or {}).get("depends_on") or []:
                producer = str((results.get(dep) or {}).get("agent_id") or "")
                if producer:
                    judged[producer] += 1
                    passed[producer] += 1 if v.get("passed") else 0
    out = {}
    for aid in set(calls) | set(ok):
        out[aid] = {"calls": calls[aid], "ok": ok[aid],
                    "avg_s": round(sum(secs[aid]) / len(secs[aid]), 2) if secs[aid] else None,
                    "check_pass": round(passed[aid] / judged[aid], 3) if judged[aid] else None}
    return out


EMPTY_RUNS = {"calls": 0, "ok": 0, "avg_s": None, "check_pass": None}


# ---- replay ---------------------------------------------------------------------------------------------

def replay_record(record: dict[str, Any]) -> dict[str, Any]:
    """Recompute every step of a selection record from its candidate snapshots → ``{same, diff}``."""
    req = bool(record.get("require_initiator"))
    diff: list[dict[str, Any]] = []
    for step in record.get("steps") or []:
        if step.get("state") == "pending":
            continue
        got = decide(str(step.get("kind")), step.get("family"), step.get("candidates") or [], req)
        was = (step.get("chosen") or {}).get("agent_id")
        if got["chosen"] != was:
            diff.append({"step": step.get("key"), "field": "chosen", "recorded": was, "replayed": got["chosen"]})
        for c in step.get("candidates") or []:
            d = got["decisions"][c["agent_id"]]
            for f in ("decision", "rank"):
                if c.get(f) != d[f]:
                    diff.append({"step": step.get("key"), "agent_id": c["agent_id"], "field": f,
                                 "recorded": c.get(f), "replayed": d[f]})
    return {"same": not diff, "diff": diff}


# ---- live selections ------------------------------------------------------------------------------------

@dataclass
class StepState:
    step: Step
    branch_id: str
    record: dict[str, Any]
    state: str = "pending"  # pending | scanning | ranked | done | empty
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def final(self) -> bool:
        return self.state in ("done", "empty")

    def at(self) -> dict[str, Any]:
        return {"station": self.step.title, "branch_id": self.branch_id, "step": self.step.key,
                "capability": self.step.capability}


@dataclass
class Selection:
    selection_id: str
    record: dict[str, Any]
    steps: list[Step]
    states: dict[str, StepState]
    emit: Emit
    initiator: Initiator | None = None
    token: str | None = field(default=None, repr=False)  # the initiator's token: memory only, dropped on close
    grants: dict[str, Any] = field(default_factory=dict, repr=False)
    stats: dict[str, dict[str, Any]] | None = field(default=None, repr=False)
    closed: bool = False

    def roster(self) -> list[dict[str, Any]]:
        out = []
        for s in self.steps:
            rec = self.states[s.key].record
            ch = rec.get("chosen")
            if ch:
                reason = next((c["reason"] for c in rec["candidates"] if c["agent_id"] == ch["agent_id"]), "")
                out.append({"station": s.title, "step": s.key, "capability": s.capability, "version": ch["version"],
                            "agent_id": ch["agent_id"], "family": ch["family"], "display_name": ch["display_name"],
                            "avatar": ch["avatar"], "reason": reason})
        return out

    def record_steps(self) -> list[dict[str, Any]]:
        """The §9.5 steps (candidates, chosen, unfilled, model_reason, model_overruled), as a copy."""
        return copy.deepcopy(self.record["steps"])

    def stations(self) -> list[dict[str, Any]]:
        """The per-branch view of GET /explore and /checks (the old station shape, one branch per step)."""
        out = []
        for s in self.steps:
            st = self.states[s.key]
            cands = [{"agent_id": c["agent_id"], "display_name": c["display_name"], "avatar": c["avatar"],
                      "family": c["family"], "version": c["version"], "online": c["instances"]["online"],
                      "total": c["instances"]["total"], "load": c["instances"]["load"], "trial": None,
                      "decision": c["decision"] if st.final else "pending",
                      "reason": c["reason"] if st.final else ""} for c in st.record["candidates"]]
            out.append({"station": s.title, "branch_id": st.branch_id, "state": st.state, "step": s.key,
                        "capability": s.capability, "capability_name": st.record.get("capability_name") or s.capability,
                        "candidates": cands})
        return out


class SelectionService:
    def __init__(self, registry: Registry, catalog: CapabilityCatalog, acceptance: AcceptanceStore,
                 plans: Any = None, verifier: InitiatorVerifier | None = None, state_dir: Path | None = None,
                 require_initiator: bool = False, pace: float = 1.0) -> None:
        self.registry = registry
        self.catalog = catalog
        self.acceptance = acceptance
        self.plans = plans  # runs.Plans; only its .plans dict is read
        self.verifier = verifier
        self.dir = state_dir / "selections" if state_dir else None
        self.require_initiator = require_initiator
        self.pace = pace
        self.active: dict[str, Selection] = {}

    async def sleep(self, seconds: float) -> None:
        if self.pace > 0:
            await asyncio.sleep(seconds * self.pace)

    # ---- lifecycle --------------------------------------------------------------------------------------

    def open(self, selection_id: str, kind: str, goal: str, steps: list[Step], initiator: Initiator | None,
             token: str | None, emit: Emit, branch_ids: dict[str, str] | None = None) -> Selection:
        notes = []
        if initiator is None:
            notes.append("没有发起人：已开通一关记 unknown，"
                         + ("平台要求核验发起人（require_initiator=true），没有候选能过这一关"
                            if self.require_initiator else "按 require_initiator=false 视为通过"))
        elif not token:
            notes.append("有发起人但没有令牌：已开通一关记 unknown")
        record = {"selection_id": selection_id, "kind": kind, "at": iso(time.time()), "goal": goal,
                  "catalog_version": self.catalog.version,
                  "initiator": initiator.view() if initiator else None,
                  "require_initiator": self.require_initiator, "state": "running", "notes": notes, "steps": []}
        states: dict[str, StepState] = {}
        for i, s in enumerate(steps):
            cap = self.catalog.get(s.capability)
            rec = {**s.public(), "capability_name": self.catalog.name_of(s.capability),
                   "kind": cap.kind if cap else "process",
                   "family": cap.family if cap and cap.kind == "data" else None,
                   "owner": cap.owner if cap and cap.kind == "data" else None, "check": bool(cap and cap.check),
                   "state": "pending", "candidates": [], "chosen": None, "unfilled": None,
                   "model_reason": None, "model_overruled": False}
            record["steps"].append(rec)
            states[s.key] = StepState(step=s, branch_id=(branch_ids or {}).get(s.key) or f"b{i + 1}", record=rec)
        sel = Selection(selection_id=selection_id, record=record, steps=list(steps), states=states, emit=emit,
                        initiator=initiator, token=token or None)
        self.active[selection_id] = sel
        self._save(sel)
        return sel

    def close(self, sel: Selection, **extra: Any) -> None:
        """Persist the final record and forget the token."""
        sel.token = None
        sel.grants.clear()
        sel.closed = True
        sel.record["state"] = "done"
        sel.record.update(extra)
        self._save(sel)

    # ---- one step -------------------------------------------------------------------------------------

    async def evaluate(self, sel: Selection, key: str) -> StepState:
        """Gates and evidence of every candidate, and the rule's outcome (idempotent). Emits station.start,
        candidate and evidence; rank and decision follow in ``finalize``."""
        st = sel.states[key]
        async with st.lock:
            if st.state != "pending":
                return st
            at = st.at()
            st.state = st.record["state"] = "scanning"
            sel.emit("station.start", **at)
            await self.sleep(0.5)
            profiles = self.registry.declaring(st.step.capability)
            grants = await self._granted(sel, [p.agent_id for p in profiles])
            stats = self._stats(sel)
            cands = []
            for p in profiles:
                c = self._candidate(p, grants.get(p.agent_id, "unknown"), stats.get(p.agent_id))
                cands.append(c)
                st.record["candidates"].append(c)
                sel.emit("candidate", **at, candidate={
                    "agent_id": c["agent_id"], "display_name": c["display_name"], "avatar": c["avatar"],
                    "family": c["family"], "version": c["version"], "online": c["instances"]["online"],
                    "total": c["instances"]["total"], "load": c["instances"]["load"], "trial": None,
                    "decision": "pending", "reason": ""})
                await self.sleep(0.35)
            for c in cands:
                sel.emit("evidence", **at, agent_id=c["agent_id"], gates=dict(c["gates"]),
                         evidence=copy.deepcopy(c["evidence"]))
                await self.sleep(0.25)
            outcome = decide(st.record["kind"], st.record["family"], cands, self.require_initiator)
            reasons, unfilled = explain(st.record, outcome, self.require_initiator)
            for c in cands:
                d = outcome["decisions"][c["agent_id"]]
                c.update(rank=d["rank"], decision=d["decision"], reason=reasons[c["agent_id"]])
            chosen = next((c for c in cands if c["decision"] == "chosen"), None)
            st.record["chosen"] = ({k: chosen[k] for k in ("agent_id", "family", "version", "display_name", "avatar")}
                                   if chosen else None)
            st.record["unfilled"] = unfilled
            st.record["order"] = outcome["order"]
            st.state = st.record["state"] = "ranked"
            self._save(sel)
            return st

    async def finalize(self, sel: Selection, key: str, choice: str | None = None, reason: str | None = None,
                       by_model: bool = False) -> dict[str, Any]:
        """Close a step: record what the model said (if any), emit rank, decision and station.done.

        The rule's choice stands. A model reason becomes the chosen expert's reason only when the model agreed
        with the rule on a process step; otherwise it is kept as ``model_reason`` with ``model_overruled``."""
        st = await self.evaluate(sel, key)
        async with st.lock:
            if st.final:
                return st.record
            rec = st.record
            at = st.at()
            chosen_id = (rec.get("chosen") or {}).get("agent_id")
            if by_model:
                text = re.sub(r"\s+", " ", (reason or "")).strip()[:REASON_MAX] or None
                pick = (choice or "").strip() or None
                rec["model_reason"] = text
                rec["model_overruled"] = pick is not None and pick != chosen_id
                if text and not rec["model_overruled"] and chosen_id and rec["kind"] != "data":
                    next(c for c in rec["candidates"] if c["agent_id"] == chosen_id)["reason"] = text
            chosen = next((c for c in rec["candidates"] if c["agent_id"] == chosen_id), None)
            sel.emit("rank", **at, order=list(rec.get("order") or []), chosen=chosen_id,
                     reason=chosen["reason"] if chosen else rec.get("unfilled") or "")
            await self.sleep(0.3)
            first = sorted(rec["candidates"], key=lambda c: (c["decision"] != "chosen", c["rank"] is None,
                                                            c["rank"] or 0, c["agent_id"]))
            for c in first:
                sel.emit("decision", **at, agent_id=c["agent_id"], decision=c["decision"], reason=c["reason"])
                await self.sleep(0.25)
            st.state = rec["state"] = "done" if chosen else "empty"
            sel.emit("station.done", **at, state=st.state, chosen=[chosen_id] if chosen_id else [])
            self._save(sel)
            return rec

    async def complete(self, sel: Selection) -> None:
        """Finish every step nobody finished (template reasons), in dependency order."""
        for s in sel.steps:
            if not sel.states[s.key].final:
                await self.finalize(sel, s.key)
                await self.sleep(0.3)

    # ---- inputs ---------------------------------------------------------------------------------------

    def _candidate(self, p: Profile, granted: Any, runs: dict[str, Any] | None) -> dict[str, Any]:
        online, total, load = self.registry.counts(p.agent_id)
        acc = self.acceptance.evidence(p.agent_id)
        rv = {"ok": bool(p.review.get("ok")), "problems": list(p.review.get("problems") or [])}
        released = rv["ok"] and acc is not None and _num(acc.get("score")) is not None and acc["score"] >= PASS_SCORE
        return {"agent_id": p.agent_id, "family": p.family or p.agent_id, "version": p.version,
                "display_name": p.display_name, "avatar": p.avatar,
                "gates": {"granted": granted, "released": bool(released), "online": online > 0},
                "evidence": {"acceptance": acc, "runs": dict(runs or EMPTY_RUNS)},
                "review": rv, "instances": {"online": online, "total": total, "load": load},
                "rank": None, "decision": "ineligible", "reason": ""}

    async def _granted(self, sel: Selection, agent_ids: list[str]) -> dict[str, Any]:
        if not sel.token or self.verifier is None:
            return {a: "unknown" for a in agent_ids}
        missing = [a for a in agent_ids if a not in sel.grants]
        if missing:
            try:
                sel.grants.update(await self.verifier.granted(sel.token, missing))
            except InitiatorError as exc:
                LOG.warning("selection %s: grant check failed: %s", sel.selection_id, exc.code)
                note = f"向 Agent Bus 核验已开通失败（{exc.code}）：这些候选的已开通记 unknown"
                if note not in sel.record["notes"]:
                    sel.record["notes"].append(note)
                sel.grants.update({a: "unknown" for a in missing})
        return {a: sel.grants.get(a, "unknown") for a in agent_ids}

    def _stats(self, sel: Selection) -> dict[str, dict[str, Any]]:
        if sel.stats is None:  # one snapshot per selection: every step sees the same history
            plans = getattr(self.plans, "plans", None) or {}
            sel.stats = run_stats(list(plans.values()))
        return sel.stats

    # ---- HTTP: the recruiter's branch, the record, replay ------------------------------------------------

    async def rank_request(self, selection_id: str, key: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST /api/selections/{id}/steps/{key}/rank. Without ``final``/``choice``/``reason``: evaluate the
        step and return candidates, gates, evidence and the rule's ranking. With them: close the step."""
        sel = self.active.get(selection_id)
        if sel is None:
            rec = self.get(selection_id)
            if rec is None:
                raise LookupError(f"没有选人记录 {selection_id}")
            step = next((s for s in rec.get("steps") or [] if s.get("key") == key), None)
            if step is None:
                raise LookupError(f"选人记录 {selection_id} 里没有步骤 {key}")
            return self._rank_view(selection_id, step, final=True)
        if key not in sel.states:
            raise LookupError(f"选人记录 {selection_id} 里没有步骤 {key}")
        if sel.closed:
            return self._rank_view(selection_id, sel.states[key].record, final=True)
        choice = body.get("choice") if isinstance(body.get("choice"), str) else None
        reason = body.get("reason") if isinstance(body.get("reason"), str) else None
        if body.get("final") or choice or reason:
            rec = await self.finalize(sel, key, choice=choice, reason=reason, by_model=bool(choice or reason))
        else:
            rec = (await self.evaluate(sel, key)).record
        return self._rank_view(selection_id, rec, final=sel.states[key].final)

    @staticmethod
    def _rank_view(selection_id: str, step: dict[str, Any], final: bool) -> dict[str, Any]:
        chosen = (step.get("chosen") or {}).get("agent_id")
        rule_reason = next((c["reason"] for c in step.get("candidates") or [] if c["agent_id"] == chosen), None)
        return {"selection_id": selection_id, "final": final, "order": list(step.get("order") or []),
                "chosen": chosen, "rule_reason": rule_reason, "unfilled": step.get("unfilled"),
                "step": copy.deepcopy(step)}

    def get(self, selection_id: str) -> dict[str, Any] | None:
        sel = self.active.get(selection_id)
        if sel is not None:
            return copy.deepcopy(sel.record)
        path = self._path(selection_id)
        if path is None or not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def replay(self, selection_id: str) -> dict[str, Any]:
        rec = self.get(selection_id)
        if rec is None:
            raise LookupError(f"没有选人记录 {selection_id}")
        return replay_record(rec)

    # ---- storage --------------------------------------------------------------------------------------

    def _path(self, selection_id: str) -> Path | None:
        if self.dir is None or not re.match(r"^[A-Za-z0-9_-]{1,64}$", selection_id):
            return None
        return self.dir / f"{selection_id}.json"

    def _save(self, sel: Selection) -> None:
        path = self._path(sel.selection_id)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(sel.record, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)

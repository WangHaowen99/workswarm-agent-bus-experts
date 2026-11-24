"""Acceptance: the platform's test of an expert version, run once after it is released (contracts §9.4).

Selection no longer asks candidates a question while the user waits; it reads
the score recorded here. ``POST /api/acceptance/{agent_id}`` asks the expert
the acceptance questions of every capability its card declares
(``trials.json`` → ``acceptance`` → capability id → questions), through the
Gateway with the service account, and scores each answer with the trial rules
of ``trials.py``. A capability without questions has no standard answer and
counts 60 ("无标准答案").

Score of a capability = mean of its questions; score of the expert = the lowest
capability score, so a version is released only when every capability it
claims passes the bar.

Records live in ``<state_dir>/acceptance.json`` keyed by agent_id (written to a
temporary file, then renamed).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

from .catalog import CapabilityCatalog
from .config import iso
from .gateway import GatewayClient
from .registry import Registry
from .trials import Trial, score

LOG = logging.getLogger("expertbus.acceptance")
NO_STANDARD = 60
NO_STANDARD_NOTE = "无标准答案"
TIMEOUT_S = 120.0


def load_suite(path: Path | None) -> dict[str, list[Trial]]:
    """capability id -> acceptance questions, from the ``acceptance`` section of trials.json."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
    except (OSError, ValueError):
        raw = {}
    section = raw.get("acceptance") if isinstance(raw, dict) else None
    out: dict[str, list[Trial]] = {}
    for cap, items in (section or {}).items() if isinstance(section, dict) else []:
        if cap.startswith("_"):
            continue
        items = items if isinstance(items, list) else [items]
        trials = []
        for spec in items:
            if isinstance(spec, dict) and isinstance(spec.get("question"), str) and spec["question"].strip():
                expect = [[str(x) for x in (e if isinstance(e, list) else [e])] for e in spec.get("expect") or []]
                trials.append(Trial(cap, spec["question"], expect))
        out[cap] = trials
    return out


def suite_id(questions: dict[str, list[Trial]]) -> str:
    """Names the exact question set a score was measured with."""
    body = {cap: [[t.question, t.expect] for t in ts] for cap, ts in sorted(questions.items())}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "acceptance-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


class AcceptanceStore:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.records: dict[str, dict[str, Any]] = {}
        if path and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self.records = {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
            except (OSError, ValueError):
                LOG.warning("ignoring unreadable %s", path)

    def get(self, agent_id: str) -> dict[str, Any] | None:
        return self.records.get(agent_id)

    def put(self, agent_id: str, record: dict[str, Any]) -> None:
        self.records[agent_id] = record
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name("." + self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.records, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def evidence(self, agent_id: str) -> dict[str, Any] | None:
        """``{score, at, suite}`` as the selection record shows it, or None when never tested."""
        r = self.records.get(agent_id)
        if not r or not isinstance(r.get("score"), (int, float)):
            return None
        return {"score": r["score"], "at": r.get("at"), "suite": r.get("suite")}


class AcceptanceService:
    def __init__(self, registry: Registry, catalog: CapabilityCatalog, gateway: GatewayClient | None,
                 trials_path: Path | None, store: AcceptanceStore) -> None:
        self.registry = registry
        self.catalog = catalog
        self.gateway = gateway
        self.trials_path = trials_path
        self.store = store
        self._locks: dict[str, asyncio.Lock] = {}

    async def run(self, agent_id: str) -> dict[str, Any]:
        """Test one expert version and record the result. LookupError: unknown expert; ValueError: nothing to
        test; RuntimeError: no Gateway configured."""
        prof = self.registry.agents.get(agent_id)
        if prof is None:
            raise LookupError(f"RDC 里没有专家 {agent_id}")
        caps = [c for c in prof.capabilities if c in self.catalog]
        if not caps:
            raise ValueError(f"{agent_id} 的名片没有声明能力目录里的能力，无从验收")
        lock = self._locks.setdefault(agent_id, asyncio.Lock())
        async with lock:
            suite = load_suite(self.trials_path)
            used = {c: suite.get(c, []) for c in caps}
            if any(used.values()) and self.gateway is None:
                raise RuntimeError("服务没有配置 Gateway，无法调用专家验收")
            items = []
            for cap in caps:
                items.append(await self._capability(agent_id, cap, used[cap]))
            record = {"score": min(i["score"] for i in items), "at": iso(time.time()), "suite": suite_id(used),
                      "version": prof.version, "card_digest": prof.digest, "items": items}
            self.store.put(agent_id, record)
            LOG.info("acceptance %s: %s (%s)", agent_id, record["score"], record["suite"])
            return {"agent_id": agent_id, **record}

    async def _capability(self, agent_id: str, cap: str, questions: list[Trial]) -> dict[str, Any]:
        if not questions:
            return {"capability": cap, "score": NO_STANDARD, "note": NO_STANDARD_NOTE, "questions": []}
        assert self.gateway is not None
        done = []
        for t in questions:
            holder: dict[str, str] = {}

            def started(instance: str, machine: str, q: str = t.question) -> None:
                holder["instance"] = instance
                self.registry.set_activity(instance, True, "acceptance", f"验收：{q[:30]}")

            ans = await self.gateway.ask(agent_id, t.question, metadata={"task_id": "acceptance", "capability": cap},
                                         timeout=TIMEOUT_S, on_start=started)
            if holder.get("instance"):
                self.registry.set_activity(holder["instance"], False)
            s, note = score(t, ans)
            done.append({"question": t.question, "score": s, "note": note, "seconds": ans.seconds,
                         "instance": ans.instance, "machine": ans.machine})
        avg = round(sum(q["score"] for q in done) / len(done))
        notes = "；".join(q["note"] for q in done)
        return {"capability": cap, "score": avg, "note": notes, "questions": done}

    def list(self) -> dict[str, dict[str, Any]]:
        return dict(sorted(self.store.records.items()))

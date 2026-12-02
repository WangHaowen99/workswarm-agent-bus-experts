"""Preview the expert-bus cards without the service: a fake service fed by fixtures.

    python3 service/cards/preview/server.py [--port 18399]
    open http://127.0.0.1:18399/

Each fixture (fixtures/*.json) holds the finished state of one run: the selection
record (contracts §9.5) or the old six-station view (§4), and the graph view (§4.2).
The server turns it into the event stream the real service would emit, timed like a
recruiter that works its branches in parallel, and answers the card's requests from it:

  GET  /api/cards/{explore|readiness}     the card, graph part inlined (as CardResource)
  GET  /api/explore/{run_id}              view at the current time (steps or stations)
  GET  /api/checks/{check_id}             readiness view at the current time
  GET  /api/events                        SSE explore.event / check.event / plan.event
  GET  /api/plans/source/{id}, /api/plans/{plan_id}, POST /api/plans/{plan_id}/{action}
  GET  /api/selections/{id}, /api/teams/{id}

host.html plays the MCP Apps host: it starts a session (POST /preview/start), hands the
card the tool result and resizes the frame. `late=N` starts the run N seconds before the
card mounts (late-mount catch-up). Standard library only.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
CARDS = HERE.parent
FIXTURES = HERE / "fixtures"
TZ = timezone(timedelta(hours=8))
LOCK = threading.Lock()
SESSIONS: dict[str, "Session"] = {}
PLANS: dict[str, "Session"] = {}


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, TZ).isoformat(timespec="milliseconds")


# ---- event streams ---------------------------------------------------------------------------

def blank(c: dict) -> dict:
    """A candidate as the service first lists it (selection._candidate): gates and evidence at once,
    no rank, and decision "ineligible" until the step is ranked."""
    return {**c, "rank": None, "decision": "ineligible", "reason": ""}


def step_events(steps: list[dict], gap: float, t0: float = 0.7, kind: str = "explore") -> tuple[list, float]:
    """Per step: station.start → candidate × n → evidence × n → (ranked) → rank → decisions → station.done.
    "_ranked" is not an event: it is when the service's step record turns `ranked` (rank, decision, reason,
    chosen and unfilled filled in). Branch i starts `gap` seconds after branch i-1, as the recruiter's overlap."""
    ev: list[tuple[float, str, dict]] = []
    end = t0
    for i, s in enumerate(steps):
        at = {"station": s["title"], "step": s["key"], "branch_id": f"b{i + 1}", "capability": s["capability"]}
        t = t0 + i * gap
        ev.append((t, "station.start", at))
        t += 0.35
        for c in s["candidates"]:
            ev.append((t, "candidate", {**at, "candidate": blank(c)}))
            t += 0.3
        t += 0.3
        for c in s["candidates"]:
            ev.append((t, "evidence", {**at, "agent_id": c["agent_id"], "gates": c["gates"], "evidence": c["evidence"]}))
            t += 0.45 if s["kind"] != "data" else 0.3
        ev.append((t, "_ranked", at))
        ranked = sorted((c for c in s["candidates"] if c.get("rank") is not None), key=lambda c: c["rank"])
        t += 0.6
        ev.append((t, "rank", {**at, "order": [c["agent_id"] for c in ranked],
                               "chosen": (s.get("chosen") or {}).get("agent_id"), "reason": s.get("model_reason") or ""}))
        for c in s["candidates"]:
            ev.append((t + 0.05, "decision", {**at, "agent_id": c["agent_id"], "decision": c["decision"], "reason": c["reason"]}))
        t += 0.3
        chosen = [s["chosen"]["agent_id"]] if s.get("chosen") else []
        ev.append((t, "station.done", {**at, "state": "done" if chosen else "empty", "chosen": chosen}))
        end = max(end, t)
    return ev, end


def roster_of(steps: list[dict]) -> list[dict]:
    return [{"station": s["title"], "step": s["key"], "capability": s["capability"], "agent_id": s["chosen"]["agent_id"],
             "display_name": s["chosen"]["display_name"], "version": s["chosen"].get("version"),
             "reason": next((c["reason"] for c in s["candidates"] if c["decision"] == "chosen"), "")}
            for s in steps if s.get("chosen")]


def explore_events(fx: dict) -> list:
    if "selection" not in fx:
        return station_events(fx)
    steps = fx["selection"]["steps"]
    skel = [{k: s[k] for k in ("key", "title", "capability", "kind", "depends_on", "duty")} for s in steps]
    ev = [(0.3, "run.start", {"goal": fx["goal"], "stations": [s["title"] for s in steps], "steps": skel,
                              "explorer": fx.get("explorer", "loop-forest")})]
    more, end = step_events(steps, fx.get("gap", 1.1))
    ev += more
    ev.append((end + 0.6, "run.done", {"state": "done", "roster": roster_of(steps)}))
    return sorted(ev, key=lambda e: e[0])


def station_events(fx: dict) -> list:
    """The old six-station flow (年报): candidates, a trial where several online experts compete, decisions."""
    ev = [(0.3, "run.start", {"goal": fx["goal"], "stations": [s["station"] for s in fx["stations"]], "explorer": "built-in"})]
    end = 0.0
    for i, s in enumerate(fx["stations"]):
        at = {"station": s["station"], "branch_id": f"b{i + 1}"}
        t = 0.6 + i * 0.45
        ev.append((t, "station.start", at))
        for c in s["candidates"]:
            t += 0.27
            ev.append((t, "candidate", {**at, "candidate": {**c, "trial": None, "decision": "pending", "reason": ""}}))
        tried = [c for c in s["candidates"] if c.get("trial")]
        if tried:
            t += 0.3
            ev.append((t, "station.trial", at))
            for c in tried:
                ev.append((t, "trial.start", {**at, "agent_id": c["agent_id"], "question": "净息差同比变化多少？"}))
            t += 1.6
            for c in tried:
                ev.append((t, "trial.done", {**at, "agent_id": c["agent_id"], "trial": c["trial"], "instance": "i-1", "machine": "sz-01"}))
        t += 0.4
        for c in s["candidates"]:
            ev.append((t, "decision", {**at, "agent_id": c["agent_id"], "decision": c["decision"], "reason": c["reason"]}))
        t += 0.2
        chosen = [c["agent_id"] for c in s["candidates"] if c["decision"] == "chosen"]
        ev.append((t, "station.done", {**at, "state": "done" if chosen else "empty", "chosen": chosen}))
        end = max(end, t)
    ev.append((end + 0.5, "run.done", {"state": "done", "roster": []}))
    return sorted(ev, key=lambda e: e[0])


def check_events(fx: dict) -> list:
    """Readiness in step mode: each saved member walks the three gates again; a failed seat re-explores its step."""
    steps = fx["selection"]["steps"]
    ev = [(0.3, "check.start", {"team_id": fx["team_id"], "stations": [s["title"] for s in steps]})]
    t_end = 0.0
    for i, (s, st) in enumerate(zip(steps, fx["stations"])):
        at = {"station": s["title"], "step": s["key"]}
        t = 0.7 + i * 0.35
        for m in st["members"]:
            c = next(c for c in s["candidates"] if c["agent_id"] == m["agent_id"])
            first = "offline" if m["status"] == "replaced" else m["status"]
            ev.append((t, "member", {**at, "agent_id": m["agent_id"], "status": first, "gates": c["gates"], "evidence": c["evidence"],
                                     "online": 1 if c["gates"]["online"] else 0, "machine": "sz-01", "detail": m.get("detail", "")}))
            if m["status"] == "replaced":
                others = [c for c in s["candidates"] if c["agent_id"] != m["agent_id"]]
                br = {**at, "branch_id": f"r{i + 1}"}
                t += 0.6
                ev.append((t, "branch.start", {**br, "replacing": m["agent_id"]}))
                for c in others:
                    t += 0.4
                    ev.append((t, "candidate", {**br, "candidate": blank(c)}))
                for c in others:
                    t += 0.45
                    ev.append((t, "evidence", {**br, "agent_id": c["agent_id"], "gates": c["gates"], "evidence": c["evidence"]}))
                t += 0.4
                ranked = sorted((c for c in others if c.get("rank") is not None), key=lambda c: c["rank"])
                ev.append((t, "rank", {**br, "order": [c["agent_id"] for c in ranked], "chosen": m["replacement"]["agent_id"],
                                       "reason": s.get("model_reason") or ""}))
                for c in others:
                    ev.append((t + 0.2, "decision", {**br, "agent_id": c["agent_id"], "decision": c["decision"], "reason": c["reason"]}))
                t += 0.5
                ev.append((t, "member", {**at, "agent_id": m["agent_id"], "status": "replaced", "replacement": m["replacement"]}))
        t_end = max(t_end, t)
    ev.append((t_end + 0.5, "check.done", {"state": "done", "roster": roster_of(steps), "pending_decision": True}))
    return sorted(ev, key=lambda e: e[0])


# ---- views at time t ---------------------------------------------------------------------------

def explore_view(se: "Session", t: float) -> dict:
    fx, past = se.fx, [e for e in se.events if e[0] <= t]
    if "selection" not in fx:
        return old_view(se, past)
    by_key = {s["key"]: s for s in fx["selection"]["steps"]}
    view = {"run_id": se.id, "goal": fx["goal"], "state": "running", "explorer": fx.get("explorer", "loop-forest"),
            "created_at": iso(se.t0), "steps": [], "roster": None, "error": "", "selection_id": se.id}
    steps: dict[str, dict] = {}
    for _, kind, d in past:
        if kind == "run.start":
            for sk in d["steps"]:
                full = by_key[sk["key"]]
                steps[sk["key"]] = {**{k: v for k, v in full.items() if k not in ("candidates", "chosen", "unfilled", "model_reason")},
                                    "state": "pending", "branch_id": "", "candidates": [], "chosen": None, "unfilled": None,
                                    "model_reason": None, "model_overruled": False}
            view["steps"] = list(steps.values())
            continue
        s = steps.get(d.get("step", ""))
        if kind == "run.done":
            view["state"], view["roster"] = d["state"], d["roster"]
        elif s is None:
            continue
        elif kind == "station.start":
            s["state"], s["branch_id"] = "scanning", d["branch_id"]
        elif kind == "candidate":
            s["candidates"].append(copy.deepcopy(d["candidate"]))
        elif kind in ("evidence", "decision"):
            c = next(c for c in s["candidates"] if c["agent_id"] == d["agent_id"])
            if kind == "evidence":
                c["gates"], c["evidence"] = d["gates"], d["evidence"]
            else:
                c["decision"], c["reason"] = d["decision"], d["reason"]
        elif kind == "_ranked":
            full = {c["agent_id"]: c for c in by_key[s["key"]]["candidates"]}
            for c in s["candidates"]:
                c.update({k: full[c["agent_id"]][k] for k in ("rank", "decision", "reason")})
            s["state"], s["chosen"], s["unfilled"] = "ranked", by_key[s["key"]].get("chosen"), by_key[s["key"]].get("unfilled")
        elif kind == "rank":
            s["model_reason"], s["model_overruled"] = d["reason"] or None, by_key[s["key"]].get("model_overruled", False)
        elif kind == "station.done":
            s["state"] = d["state"]
    return view


def old_view(se: "Session", past: list) -> dict:
    fx = se.fx
    stations = {s["station"]: {"station": s["station"], "branch_id": "", "state": "pending", "candidates": []} for s in fx["stations"]}
    view = {"run_id": se.id, "goal": fx["goal"], "state": "running", "explorer": "built-in", "created_at": iso(se.t0),
            "stations": list(stations.values()), "roster": None, "error": ""}
    for _, kind, d in past:
        s = stations.get(d.get("station", ""))
        if kind == "run.done":
            view["state"], view["roster"] = d["state"], d["roster"]
        elif s is None:
            continue
        elif kind == "station.start":
            s["state"], s["branch_id"] = "scanning", d["branch_id"]
        elif kind == "station.trial":
            s["state"] = "trial"
        elif kind == "candidate":
            s["candidates"].append(copy.deepcopy(d["candidate"]))
        elif kind == "trial.done":
            next(c for c in s["candidates"] if c["agent_id"] == d["agent_id"])["trial"] = d["trial"]
        elif kind == "decision":
            c = next(c for c in s["candidates"] if c["agent_id"] == d["agent_id"])
            c["decision"], c["reason"] = d["decision"], d["reason"]
        elif kind == "station.done":
            s["state"] = d["state"]
    return view


def check_view(se: "Session", t: float) -> dict:
    fx = se.fx
    steps = fx["selection"]["steps"]
    view = {"check_id": se.id, "team_id": fx["team_id"], "state": "running", "roster": None, "selection_id": se.id,
            "stations": [{"station": st["station"], "members": [{**m, "status": "checking", "replacement": None}
                                                                 for m in st["members"]]} for st in fx["stations"]],
            "steps": [{**{k: s[k] for k in ("key", "title", "capability", "kind", "depends_on", "duty")}, "candidates": [],
                       "chosen": None, "unfilled": None, "model_reason": None, "model_overruled": False} for s in steps]}
    idx = {s["key"]: i for i, s in enumerate(steps)}
    for at, kind, d in se.events:
        if at > t:
            break
        if kind == "check.done":
            view["state"], view["roster"] = d["state"], d["roster"]
            for v, s in zip(view["steps"], steps):
                v["chosen"], v["unfilled"] = s.get("chosen"), s.get("unfilled")
            continue
        if "step" not in d:
            continue
        i = idx[d["step"]]
        vs, st = view["steps"][i], view["stations"][i]
        if kind == "member":
            m = next(m for m in st["members"] if m["agent_id"] == d["agent_id"])
            m["status"] = d["status"]
            if d["status"] == "replaced":
                m["replacement"] = d["replacement"]
                continue
            c = next(c for c in steps[i]["candidates"] if c["agent_id"] == d["agent_id"])
            vs["candidates"].append({**c, "rank": None, "decision": "ineligible"})
            if d["status"] == "ready":
                vs["candidates"][-1].update(rank=c["rank"], decision=c["decision"])
        elif kind == "candidate":
            vs["candidates"].append(copy.deepcopy(d["candidate"]))
        elif kind in ("evidence", "decision"):
            c = next(c for c in vs["candidates"] if c["agent_id"] == d["agent_id"])
            if kind == "evidence":
                c["gates"], c["evidence"] = d["gates"], d["evidence"]
            else:
                c["decision"], c["reason"] = d["decision"], d["reason"]
        elif kind == "rank":
            for k, aid in enumerate(d["order"]):
                next(c for c in vs["candidates"] if c["agent_id"] == aid)["rank"] = k + 1
            vs["model_reason"] = d["reason"] or None
    if se.applied:
        view["state"], view["applied"] = "applied", se.applied
    return view


# ---- graph -------------------------------------------------------------------------------------

CF_EXTRA = 3.8


def plan_view(se: "Session") -> dict:
    """The stored graph; after 确认开工 the steps run in dependency order, two seconds a layer."""
    v = copy.deepcopy(se.plan)
    if v["state"] == "proposed" or se.confirmed is None:
        return v
    t = time.time() - se.confirmed
    rows = v["rows"]
    where = {n["id"]: r for r in rows for n in r["nodes"]}
    depth: dict[str, int] = {}
    for r in rows:
        if r["cond"]:
            continue
        d = max((depth.get(where[i]["key"], 0) + 1 for n in r["nodes"] for i in n["inputs"] if i in where and not where[i]["cond"]), default=0)
        depth[r["key"]] = d
    # contracts §10.3 (draft): fixture `contract_fail` {step, missing} — that step's first delivery is rejected,
    # shown for 2 s, then called again; it and every later layer finish CF_EXTRA seconds later
    cf = se.fx.get("contract_fail") or {}
    cf_depth = depth.get(cf.get("step"), -1)
    finished = True
    for r in rows:
        for n in r["nodes"]:
            if r["cond"]:
                n["state"] = "pending"
                continue
            d = depth[r["key"]]
            shift = CF_EXTRA if 0 <= cf_depth < d else 0.0
            failed_at = (d + 1) * 2.4 if r["key"] == cf.get("step") else None
            done_at = failed_at + CF_EXTRA if failed_at is not None else (d + 1) * 2.4 + shift
            fail = {"attempt": 1, "missing": cf.get("missing") or [], "invalid": cf.get("invalid") or []}
            if t >= done_at:
                n["state"], n["issues"] = "done", 0 if r["key"] in se.fx.get("check_steps", []) else None
                n["record"] = {"instance": f"{n['agent_id']}-1", "machine": "sz-01", "model": "deepseek-v4.1-flash",
                               "elapsed_s": 40 + 7 * d, "attempt": 2 if failed_at is not None else 1, "reused": False}
            elif failed_at is not None and t >= failed_at:
                n["state"] = "nonconforming" if t < failed_at + 2.0 else "running"
                n["contract_fail"], finished = fail, False
            elif t >= d * 2.4 + 0.4 + shift and not v["paused"]:
                n["state"], finished = "running", False
            else:
                finished = False
    if finished:
        for r in rows:
            if r["cond"]:
                for n in r["nodes"]:
                    n["state"] = "skipped"
        v["taken"]["pass"] = bool(se.fx.get("check_steps"))
        if v["state"] not in ("delivered",):
            v["state"] = "ready"
            v["report"] = {"title": se.fx.get("report_title", "交付件"), "digest": "d" * 8, "chars": 3200, "open_issues": 0,
                           "at": iso(time.time())}
    else:
        v["state"] = "running"
    if se.approved:
        v["state"] = "delivered"
        v["report"]["approved_at"] = iso(se.approved)
    return v


# ---- sessions ----------------------------------------------------------------------------------

class Session:
    def __init__(self, name: str, late: float) -> None:
        self.fx = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
        self.kind = self.fx["kind"]
        self.id = f"{self.fx['id']}-{secrets.token_hex(2)}"
        self.t0 = time.time() - late
        self.events = check_events(self.fx) if self.kind == "check" else explore_events(self.fx)
        self.end = self.events[-1][0]
        plan = copy.deepcopy(self.fx["plan"])
        plan["plan_id"] = "g" + hashlib.sha1(self.id.encode()).hexdigest()[:6]
        plan["source"] = {"kind": self.kind, "id": self.id}
        if "selection" in self.fx:
            plan["selection_id"] = self.id
        self.plan = plan
        self.confirmed: float | None = None
        self.approved: float | None = None
        self.applied = ""

    def view(self) -> dict:
        t = time.time() - self.t0
        return check_view(self, t) if self.kind == "check" else explore_view(self, t)

    def done(self) -> bool:
        return time.time() - self.t0 >= self.end

    def selection(self) -> dict:
        rec = copy.deepcopy(self.fx["selection"])
        rec.update(selection_id=self.id, kind=self.kind, goal=self.fx["goal"])
        return rec


def assemble(name: str, base: str) -> str:
    doc = (CARDS / f"{name}.html").read_text(encoding="utf-8")
    doc = doc.replace("<!--graph-part-->", (CARDS / "graph.part.html").read_text(encoding="utf-8"), 1)
    return doc.replace("<head>", f'<head><meta name="expert-bus-base" content="{base}">', 1)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # quiet
        pass

    def send(self, code: int, body: bytes | str | dict | list, ctype: str = "application/json") -> None:
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "charset" not in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        p = [x for x in u.path.split("/") if x]
        base = f"http://{self.headers.get('Host', '127.0.0.1')}"
        if not p:
            return self.send(200, (HERE / "index.html").read_text(encoding="utf-8"), "text/html")
        if p == ["host.html"]:
            return self.send(200, (HERE / "host.html").read_text(encoding="utf-8"), "text/html")
        if p[0] == "preview" and p[1:2] == ["events"] and len(p) == 3:
            se = Session(p[2], 0)
            return self.send(200, [{"at": round(a, 2), "type": k, **d} for a, k, d in se.events])
        if p[0] != "api":
            return self.send(404, {"detail": "not found"})
        p = p[1:]
        if p[:1] == ["cards"] and len(p) == 2 and p[1] in ("explore", "readiness"):
            return self.send(200, assemble(p[1], base), "text/html")
        if p == ["events"]:
            return self.sse()
        with LOCK:
            if p[:1] in (["explore"], ["checks"]) and len(p) == 2 and p[1] in SESSIONS:
                return self.send(200, SESSIONS[p[1]].view())
            if p[:1] == ["teams"] and len(p) == 2:
                se = next((s for s in SESSIONS.values() if s.fx.get("team_id") == p[1]), None)
                return self.send(200, {"id": p[1], "name": se.fx.get("team_name", p[1]) if se else p[1]})
            if p[:1] == ["selections"] and len(p) == 2 and p[1] in SESSIONS and "selection" in SESSIONS[p[1]].fx:
                return self.send(200, SESSIONS[p[1]].selection())
            if p[:2] == ["plans", "source"] and len(p) == 3:
                se = SESSIONS.get(p[2])
                if not se:
                    return self.send(404, {"detail": "unknown source"})
                if not se.done():
                    return self.send(409, {"detail": "source not finished"})
                PLANS[se.plan["plan_id"]] = se
                return self.send(200, plan_view(se))
            if p[:1] == ["plans"] and len(p) == 2 and p[1] in PLANS:
                return self.send(200, plan_view(PLANS[p[1]]))
            if p[:1] == ["plans"] and len(p) == 5 and p[2] == "nodes" and p[4] == "delivery" and p[1] in PLANS:
                # contracts §10.4 (draft): a finished step's delivery, from the fixture's `deliveries` (keyed by step)
                se = PLANS[p[1]]
                node = next((n for r in plan_view(se)["rows"] for n in r["nodes"] if n["id"] == p[3]), None)
                row = next((r["key"] for r in se.plan["rows"] if any(n["id"] == p[3] for n in r["nodes"])), None)
                d = (se.fx.get("deliveries") or {}).get(row or "")
                if not node or node["state"] != "done" or not d:
                    return self.send(404, {"detail": "no delivery"})
                return self.send(200, {"node_id": p[3], **d})
            if p[:1] == ["plans"] and len(p) == 3 and p[2] == "report" and p[1] in PLANS:
                return self.send(200, "# 交付件\n", "text/markdown")
        return self.send(404, {"detail": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        p = [x for x in u.path.split("/") if x]
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        with LOCK:
            if p == ["preview", "start"]:
                se = Session(str(body["scenario"]), float(body.get("late") or 0))
                SESSIONS[se.id] = se
                return self.send(200, {"id": se.id, "kind": se.kind, "team": se.fx.get("team_name", "")})
            if p[:1] == ["preview"] and p[1:2] == ["apply"] and len(p) == 3 and p[2] in SESSIONS:
                SESSIONS[p[2]].applied = str(body.get("mode") or "once")
                return self.send(200, {"ok": True})
            if p[:2] == ["api", "plans"] and len(p) == 4 and p[2] in PLANS:
                se, act = PLANS[p[2]], p[3]
                v = se.plan
                vacant = [n["title"] for r in v["rows"] for n in r["nodes"] if n["state"] == "unfilled"]
                if act == "confirm" and v["state"] == "proposed" and vacant:
                    return self.send(409, {"detail": "「" + "」「".join(vacant) + "」没有可用的专家，不能开工"})
                if act == "confirm" and v["state"] == "proposed":
                    se.confirmed = time.time()
                    v["state"], v["confirmed_at"] = "confirmed", iso(se.confirmed)
                elif act in ("pause", "resume"):
                    v["paused"] = act == "pause"
                elif act == "approve":
                    se.approved = time.time()
                return self.send(200, plan_view(se))
        return self.send(404, {"detail": "not found"})

    def sse(self) -> None:
        """explore.event / check.event as their times pass, for every session; plan.event once a second while running."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        sent: dict[str, int] = {}
        seq = 0
        last_plan = 0.0
        try:
            self.wfile.write(b": preview events\n\n")
            self.wfile.flush()
            while True:
                out = []
                with LOCK:
                    now = time.time()
                    for sid, se in SESSIONS.items():
                        k = sent.setdefault(sid, sum(1 for e in se.events if e[0] <= now - se.t0))
                        while k < len(se.events) and se.events[k][0] <= now - se.t0:
                            _, kind, d = se.events[k]
                            if kind.startswith("_"):
                                k += 1
                                continue
                            key = "check_id" if se.kind == "check" else "run_id"
                            ev = "check.event" if se.kind == "check" else "explore.event"
                            out.append((ev, {key: sid, "seq": k + 1, "type": kind, "at": iso(now), **d}))
                            k += 1
                        sent[sid] = k
                    if now - last_plan > 1.0:
                        last_plan = now
                        for pid, se in PLANS.items():
                            if se.confirmed and not se.approved:
                                out.append(("plan.event", {"plan_id": pid, "kind": "node"}))
                for ev, d in out:
                    seq += 1
                    self.wfile.write(f"id: {seq}\nevent: {ev}\ndata: {json.dumps(d, ensure_ascii=False)}\n\n".encode())
                if out:
                    self.wfile.flush()
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError):
            return


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18399)
    args = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(f"preview on http://127.0.0.1:{args.port}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()

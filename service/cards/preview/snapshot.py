"""Turn a finished step run of a live service into a preview fixture, to replay real data in the cards.

    python3 service/cards/preview/snapshot.py <run_id> <name> [--service http://127.0.0.1:18300]

Reads GET /api/selections/{run_id} and the run's graph (GET /api/plans/source/{run_id}, or /api/plans/<plan_id>
once the service has forgotten the run), all read only; resets the graph to
`proposed` and drops what ties it to machines (node records, replacements), and writes fixtures/<name>.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(base: str, path: str) -> dict:
    with NO_PROXY.open(f"{base.rstrip('/')}/api{path}", timeout=10) as r:
        return json.load(r)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_id")
    ap.add_argument("name")
    ap.add_argument("--service", default="http://127.0.0.1:18300")
    args = ap.parse_args()
    rec = get(args.service, f"/selections/{args.run_id}")
    try:
        plan = get(args.service, f"/plans/source/{args.run_id}")
    except urllib.error.HTTPError:  # the run is gone from memory (service restarted); the graph is on disk
        plan = get(args.service, "/plans/g" + hashlib.sha1(args.run_id.encode()).hexdigest()[:6])
    for r in plan["rows"]:
        for n in r["nodes"]:
            n.pop("record", None)
            n.update(replacement=None, issues=None, state="unfilled" if n.get("state") == "unfilled" else "pending")
            n["active"] = not r["cond"]
        r["active"] = not r["cond"]
    plan.update(state="proposed", paused=False, confirmed_at=None, review=None, report=None,
                taken={"fail": False, "pass": False, "refail": False, "repass": False})
    for k in ("plan_id", "source", "selection_id"):
        plan.pop(k, None)
    for s in rec["steps"]:
        for c in s.get("candidates") or []:
            c.pop("instances", None)
    fx = {"kind": "explore", "id": args.name, "goal": rec.get("goal", ""), "explorer": "built-in", "gap": 0.9,
          "report_title": "交付件", "check_steps": [s["key"] for s in rec["steps"] if s.get("check")],
          "selection": {k: rec.get(k) for k in ("at", "catalog_version", "initiator", "require_initiator", "steps")},
          "plan": plan}
    out = HERE / "fixtures" / f"{args.name}.json"
    out.write_text(json.dumps(fx, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{out.name}: {len(rec['steps'])} steps, {sum(1 for s in rec['steps'] if s.get('unfilled'))} unfilled")


if __name__ == "__main__":
    main()

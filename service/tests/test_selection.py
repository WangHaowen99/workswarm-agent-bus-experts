"""The selection rule as pure functions (contracts §9.4–§9.6): gates, ranking, versions, data steps, replay."""
from __future__ import annotations

from pathlib import Path

import pytest

from expertbus_service.catalog import load_capabilities, parse_card, review, version_key
from expertbus_service.selection import decide, explain, replay_record, run_stats, validate_steps

from conftest import cap_card

CATALOG = load_capabilities(Path(__file__).resolve().parents[1] / "capabilities.json")
OPEN = {"granted": True, "released": True, "online": True}


def cand(agent_id, score=80, family=None, version="1.0.0", gates=None, calls=0, ok=0, avg_s=None, check_pass=None):
    return {"agent_id": agent_id, "family": family or agent_id, "version": version, "display_name": agent_id,
            "gates": dict(gates or OPEN),
            "evidence": {"acceptance": {"score": score, "at": "t", "suite": "s"} if score is not None else None,
                         "runs": {"calls": calls, "ok": ok, "avg_s": avg_s, "check_pass": check_pass}}}


def test_rank_order_acceptance_then_check_pass_then_success_then_speed_then_id():
    cs = [cand("e", score=70), cand("d", score=90, check_pass=None), cand("c", score=90, check_pass=0.5),
          cand("b", score=90, check_pass=1.0, calls=10, ok=8), cand("a", score=90, check_pass=1.0, calls=10, ok=9)]
    out = decide("process", None, cs, False)
    assert out["order"] == ["a", "b", "c", "d", "e"] and out["chosen"] == "a"
    assert [out["decisions"][x]["rank"] for x in "abcde"] == [1, 2, 3, 4, 5]
    assert [out["decisions"][x]["decision"] for x in "abcde"] == ["chosen"] + ["rejected"] * 4
    # speed breaks a tie on everything above; agent_id breaks a full tie
    tie = decide("process", None, [cand("y", avg_s=20.0, calls=2, ok=2), cand("x", avg_s=30.0, calls=2, ok=2),
                                   cand("w", avg_s=None, calls=2, ok=2)], False)
    assert tie["order"] == ["y", "x", "w"]
    assert decide("process", None, [cand("q"), cand("p")], False)["order"] == ["p", "q"]


def test_load_is_not_an_input():
    a, b = cand("alpha", score=80), cand("beta", score=80)
    a["instances"] = {"online": 1, "total": 1, "load": 1.0}  # busy
    b["instances"] = {"online": 3, "total": 3, "load": 0.0}  # idle
    assert decide("process", None, [b, a], False)["chosen"] == "alpha"


def test_highest_eligible_version_of_a_family_only():
    v1 = cand("numeric-checker", family="numeric-checker", version="1.4.0", score=95)
    v2 = cand("numeric-checker-v2", family="numeric-checker", version="2.0.0", score=70)
    other = cand("citation-checker", score=80)
    out = decide("process", None, [v1, v2, other], False)
    assert out["decisions"]["numeric-checker"] == {"decision": "superseded", "rank": None, "failed": [],
                                                   "superseded_by": "numeric-checker-v2"}
    assert out["order"] == ["citation-checker", "numeric-checker-v2"]  # v1's 95 points no longer count
    # when the newest version is not eligible, the older one stays
    v2["gates"]["online"] = False
    out = decide("process", None, [v1, v2, other], False)
    assert out["chosen"] == "numeric-checker" and out["decisions"]["numeric-checker-v2"]["decision"] == "ineligible"
    assert version_key("1.10.0") > version_key("1.9.3")


def test_the_reason_of_a_lone_newest_version_names_the_versions_it_superseded():
    v1 = cand("numeric-checker", family="numeric-checker", version="1.0.0", score=100)
    v2 = cand("numeric-checker-v2", family="numeric-checker", version="2.0.0", score=100)
    step = {"kind": "process", "capability": "check.numeric@1", "candidates": [v1, v2]}
    reasons, unfilled = explain(step, decide("process", None, [v1, v2], False), False)
    assert unfilled is None and reasons["numeric-checker-v2"].startswith("过三关的同族最高版本 v2.0：验收 100 分")
    assert reasons["numeric-checker"] == "同族有更高版本 numeric-checker-v2 v2.0，只留最高版本"  # cand() has no display_name
    v1["gates"]["online"] = False  # v1 is out: v2 really is the only one through the gates
    reasons, _ = explain(step, decide("process", None, [v1, v2], False), False)
    assert reasons["numeric-checker-v2"].startswith("唯一过三关的候选")


def test_data_capability_takes_the_designated_family_without_ranking():
    mine = cand("customer-data", score=60, version="1.0.0")
    mine2 = cand("customer-data-v2", family="customer-data", score=60, version="2.1.0")
    rival = cand("crm-copy", score=100)  # better evidence, wrong family
    out = decide("data", "customer-data", [rival, mine, mine2], False)
    assert out["chosen"] == "customer-data-v2" and out["order"] == ["customer-data-v2"]
    assert out["decisions"]["customer-data-v2"]["rank"] is None
    assert out["decisions"]["crm-copy"]["decision"] == "ineligible" and "family" in out["decisions"]["crm-copy"]["failed"]
    assert out["decisions"]["customer-data"]["decision"] == "superseded"
    step = {"kind": "data", "family": "customer-data", "owner": "数据管理部", "capability": "customer.overdue@1",
            "candidates": [dict(c, display_name=c["agent_id"]) for c in (rival, mine, mine2)]}
    reasons, unfilled = explain(step, out, False)
    assert reasons["customer-data-v2"].startswith("数据类能力，由数据管理部指定") and unfilled is None
    # nobody of the family passes: unfilled, with the reason
    mine["gates"]["online"] = mine2["gates"]["online"] = False
    out = decide("data", "customer-data", [rival, mine, mine2], False)
    assert out["chosen"] is None
    _, unfilled = explain(step | {"candidates": [rival, mine, mine2]}, out, False)
    assert unfilled.startswith("数据类能力，由数据管理部指定的 customer-data 族没有过三关的版本")


def test_without_initiator_granted_unknown_depends_on_require_initiator():
    cs = [cand("a", gates={"granted": "unknown", "released": True, "online": True})]
    assert decide("process", None, cs, require_initiator=False)["chosen"] == "a"
    strict = decide("process", None, cs, require_initiator=True)
    assert strict["chosen"] is None and strict["decisions"]["a"]["failed"] == ["granted"]
    # an explicit "not admitted" never passes
    assert decide("process", None, [cand("b", gates={"granted": False, "released": True, "online": True})],
                  False)["chosen"] is None


def test_card_that_fails_the_platform_review_cannot_be_chosen():
    good = parse_card("risk-analyst", cap_card("risk-analyst", "风险分析专家", "Team-6", ["analysis.risk@1"]))
    assert review(good, CATALOG) == {"ok": True, "problems": []}
    bad = parse_card("x", cap_card("x", "X", "Team-2", ["analysis.risk@1", "made.up@1", "customer.overdue@1"],
                                   owner="", version=""))
    rv = review(bad, CATALOG)
    assert not rv["ok"]
    assert any("made.up@1" in p for p in rv["problems"]) and any("customer-data" in p for p in rv["problems"])
    assert any("owner" in p for p in rv["problems"]) and any("version" in p for p in rv["problems"])
    # the review feeds "released": an expert with a failed review is ineligible whatever its evidence
    c = cand("x", score=100, gates={"granted": True, "released": False, "online": True})
    c["review"] = rv
    out = decide("process", None, [c, cand("risk-analyst", score=61)], False)
    assert out["chosen"] == "risk-analyst" and out["decisions"]["x"]["decision"] == "ineligible"
    step = {"kind": "process", "capability": "analysis.risk@1", "candidates": [c, cand("risk-analyst", score=61)]}
    reasons, _ = explain(step, out, False)
    assert reasons["x"].startswith("没过资格：未发布：名片核对不过")


def test_card_fields_survive_protobuf_struct_numbers():
    import json
    raw = json.loads(cap_card("numeric-checker-v2", "数值核验员", "Team-6", ["check.numeric@1"],
                              family="numeric-checker", version="2.0.0"))
    raw["capabilities"]["extensions"][0]["params"].update(max_concurrency=2.0, contact="ops@example.com")
    p = parse_card("numeric-checker-v2", json.dumps(raw))
    assert (p.family, p.version, p.max_concurrency, p.contact) == ("numeric-checker", "2.0.0", 2, "ops@example.com")
    raw["capabilities"]["extensions"][0]["params"]["max_concurrency"] = 3.0
    assert parse_card("numeric-checker-v2", json.dumps(raw)).digest != p.digest  # part of the card digest


def test_validate_steps():
    steps = [{"key": "write", "title": "写报告", "capability": "report.write@1", "depends_on": ["data", "ana"]},
             {"key": "ana", "title": "分析", "capability": "analysis.risk@1", "depends_on": ["data"]},
             {"key": "data", "title": "查数", "capability": "report.metrics@1"}]
    assert [s.key for s in validate_steps(steps, CATALOG)] == ["data", "ana", "write"]
    with pytest.raises(ValueError, match="不在能力目录里"):
        validate_steps([{"key": "a", "capability": "nope@1"}], CATALOG)
    with pytest.raises(ValueError, match="依赖有环"):
        validate_steps([{"key": "a", "capability": "report.write@1", "depends_on": ["b"]},
                        {"key": "b", "capability": "report.edit@1", "depends_on": ["a"]}], CATALOG)
    with pytest.raises(ValueError, match="不是已有的步骤"):
        validate_steps([{"key": "a", "capability": "report.write@1", "depends_on": ["zz"]}], CATALOG)
    with pytest.raises(ValueError, match="key"):
        validate_steps([{"key": "A_1", "capability": "report.write@1"}], CATALOG)
    with pytest.raises(ValueError, match="最多"):
        validate_steps([{"key": f"s{i}", "capability": "report.write@1"} for i in range(13)], CATALOG)
    with pytest.raises(ValueError, match="至少"):
        validate_steps([], CATALOG)
    # a missing title falls back to the catalog name
    assert validate_steps([{"key": "w", "capability": "report.write@1"}], CATALOG)[0].title == "写报告"


def test_run_stats_from_formal_results():
    plan = {"nodes": [{"id": "draft-writer", "depends_on": []},
                      {"id": "check-numeric-checker", "depends_on": ["draft-writer"]},
                      {"id": "check-citation-checker", "depends_on": ["draft-writer"]},
                      {"id": "revise-writer", "depends_on": ["check-numeric-checker", "check-citation-checker"]},
                      {"id": "recheck-numeric-checker", "depends_on": ["revise-writer"]}],
            "calls": {"c1": {"agent_id": "writer"}, "c2": {"agent_id": "writer"}, "c3": {"agent_id": "numeric-checker"},
                      "c4": {"agent_id": "citation-checker"}, "c5": {"agent_id": "writer"},
                      "c6": {"agent_id": "numeric-checker"}},
            "results": {"draft-writer": {"agent_id": "writer", "elapsed_s": 10.0},
                        "check-numeric-checker": {"agent_id": "numeric-checker", "elapsed_s": 2.0,
                                                  "verdict": {"passed": False}},
                        "check-citation-checker": {"agent_id": "citation-checker", "elapsed_s": 3.0,
                                                   "verdict": {"passed": True}},
                        "revise-writer": {"agent_id": "writer", "elapsed_s": 20.0},
                        "recheck-numeric-checker": {"agent_id": "numeric-checker", "elapsed_s": 4.0,
                                                    "verdict": {"passed": True}}}}
    st = run_stats([plan])
    assert st["writer"] == {"calls": 3, "ok": 2, "avg_s": 15.0, "check_pass": round(2 / 3, 3)}
    assert st["numeric-checker"] == {"calls": 2, "ok": 2, "avg_s": 3.0, "check_pass": None}


def test_replay_recomputes_and_reports_differences():
    cs = [cand("a", score=90), cand("b", score=80), cand("c", score=None,
                                                         gates={"granted": True, "released": False, "online": True})]
    out = decide("process", None, cs, False)
    for c in cs:
        c.update(rank=out["decisions"][c["agent_id"]]["rank"], decision=out["decisions"][c["agent_id"]]["decision"])
    rec = {"require_initiator": False, "steps": [{"key": "ana", "kind": "process", "family": None, "state": "done",
                                                  "candidates": cs, "chosen": {"agent_id": "a"}}]}
    assert replay_record(rec) == {"same": True, "diff": []}
    rec["steps"][0]["chosen"] = {"agent_id": "b"}  # a record that no longer matches the rule
    cs[1]["decision"], cs[1]["rank"] = "chosen", 1
    got = replay_record(rec)
    assert not got["same"]
    assert {"step": "ana", "field": "chosen", "recorded": "b", "replayed": "a"} in got["diff"]
    assert {"step": "ana", "agent_id": "b", "field": "rank", "recorded": 1, "replayed": 2} in got["diff"]
    # the same snapshot under require_initiator=true is a different answer when grants were unknown
    for c in cs:
        c["gates"]["granted"] = "unknown"
    rec["steps"][0]["chosen"] = {"agent_id": "a"}
    cs[1]["decision"], cs[1]["rank"] = "rejected", 2
    assert replay_record(rec)["same"]
    assert not replay_record({**rec, "require_initiator": True})["same"]

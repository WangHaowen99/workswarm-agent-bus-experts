"""busctl audit (contracts §9.7): read-only query, names, graph nodes, the selection summary."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

import busctl

WANGMIN, INTERN = "u-0000-wangmin", "u-0000-intern"
ROLES = {"customer-manager": "客户经理", "intern": "实习生"}


def row(i: int, uid: str, agent: str, decision: str = "ALLOW", code: str | None = None,
        conversation: str = "UNKNOWN", op: str = "SendStreamingMessage", kind: str = "TARGET",
        roles: list[str] | None = None) -> dict[str, Any]:
    return {"id": i, "created_at": f"2026-11-24T02:3{i}:00.000+00:00", "record_type": kind, "decision": decision,
            "original_user_id": uid, "current_agent": agent, "conversation_id": conversation, "operation": op,
            "result_code": code, "roles": roles if roles is not None else ["customer-manager"]}


def test_node_of_reads_plan_node_and_attempt():
    assert busctl.node_of("eb-g1a2b3c-data-customer-data-2") == "g1a2b3c · data-customer-data #2"
    assert busctl.node_of("eb-g1a2b3c-check-numeric-checker-10") == "g1a2b3c · check-numeric-checker #10"
    assert busctl.node_of("UNKNOWN") == busctl.node_of("") == busctl.node_of("eb-x") == "—"


def test_fetch_audit_passes_values_as_psql_variables_and_reads_multiline_json():
    seen: list[tuple[str, dict[str, str]]] = []

    def query(sql: str, variables: dict[str, str]) -> str:
        seen.append((sql, variables))
        return '[{"id": 1},\n {"id": 2}]'

    assert busctl.fetch_audit(query, user_id=WANGMIN, plan="g1a2b3c", limit=5) == [{"id": 1}, {"id": 2}]
    sql, variables = seen[0]
    assert variables == {"tenant": "expert-bus", "uid": WANGMIN, "prefix": "eb-g1a2b3c-",
                         "probe": "expert-bus-initiator-probe", "limit": "5"}
    assert WANGMIN not in sql and "g1a2b3c" not in sql            # never pasted into the statement
    assert "default_transaction_read_only = on" in sql and ":'uid'" in sql and ":'prefix'" in sql
    # the service's token probe is not a selection: left out (initiator.py PROBE_TARGET)
    assert "current_agent IS DISTINCT FROM :'probe'" in sql and "initiator-probe" not in sql
    service = Path(__file__).resolve().parents[2] / "service" / "expertbus_service" / "initiator.py"
    assert f'PROBE_TARGET = "{busctl.INITIATOR_PROBE}"' in service.read_text(encoding="utf-8")
    assert busctl.fetch_audit(lambda s, v: "", "", "", 3) == []


def test_render_audit_names_people_roles_and_nodes_in_aligned_columns():
    rows = [row(1, WANGMIN, "customer-data", conversation="eb-g1a2b3c-data-customer-data-1"),
            row(2, WANGMIN, "customer-data", op="invoke", conversation="eb-g1a2b3c-data-customer-data-1"),
            row(3, INTERN, "customer-data", "DENY", "CALLER_NOT_AUTHORIZED", roles=["intern"]),
            row(4, "someone-else-entirely", "UNKNOWN", "ERROR", "AUTH_INVALID", kind="IDENTITY", roles=[])]
    out = busctl.render_audit(rows, {WANGMIN: "王敏 wangmin", INTERN: "实习生 intern"}, ROLES)
    lines = out.splitlines()
    assert lines[0].split() == ["时间", "人", "专家", "角色", "环节", "结果", "关联节点"]
    assert "王敏 wangmin" in lines[2] and "网关调用" in lines[2] and "g1a2b3c · data-customer-data #1" in lines[2]
    assert "核验" in lines[3] and "实习生" in lines[4] and "拒绝（CALLER_NOT_AUTHORIZED）" in lines[4]
    assert "（身份核验）" in lines[5] and "someone-else" in lines[5] and "出错（AUTH_INVALID）" in lines[5]
    # the 专家 column starts at the same display offset on every line (CJK characters are two wide)
    starts = {busctl.width(line[:line.index(agent)]) for line, agent in
              zip(lines[2:], ["customer-data", "customer-data", "customer-data", "（身份核验）"])}
    assert starts == {busctl.width(lines[0][:lines[0].index("专家")])}
    assert lines[-1] == "共 4 条：放行 2，拒绝或出错 2。"
    assert busctl.render_audit([], {}, ROLES) == "没有匹配的审计记录。"


SELECTION = {
    "selection_id": "r-42", "kind": "explore", "at": "2026-11-24T10:30:00.000Z", "goal": "A 公司授信复查",
    "catalog_version": "2026-11-24",
    "initiator": {"user_id": WANGMIN, "username": "wangmin", "roles": ["customer-manager"]},
    "require_initiator": False,
    "steps": [
        {"key": "history", "title": "查审批记录", "capability": "credit.history@1", "kind": "data",
         "candidates": [{"agent_id": "credit-records", "version": "1.0.0", "rank": None, "decision": "chosen",
                         "gates": {"granted": True, "released": True, "online": True},
                         "evidence": {"acceptance": {"score": 60}}}],
         "chosen": {"agent_id": "credit-records", "version": "1.0.0"}, "unfilled": None},
        {"key": "check", "title": "数值核验", "capability": "check.numeric@1", "kind": "process", "check": True,
         "candidates": [
             {"agent_id": "numeric-checker", "version": "1.0.0", "rank": None, "decision": "superseded",
              "gates": {"granted": True, "released": True, "online": True},
              "evidence": {"acceptance": {"score": 88}}},
             {"agent_id": "numeric-checker-v2", "version": "2.0.0", "rank": 1, "decision": "chosen",
              "gates": {"granted": "unknown", "released": True, "online": True},
              "evidence": {"acceptance": {"score": 91}}}],
         "chosen": {"agent_id": "numeric-checker-v2", "version": "2.0.0"}, "model_overruled": True},
        {"key": "risk", "title": "风险分析", "capability": "analysis.risk@1", "kind": "process", "candidates": [],
         "unfilled": "没有在线的候选"},
    ]}
PLAN = {"plan_id": "g1a2b3c", "selection_id": "r-42", "rows": [
    {"key": "check", "cond": False, "nodes": [
        {"id": "check-numeric-checker", "step": "check", "agent_id": "numeric-checker-v2", "version": "2.0.0"}]},
    {"key": "recheck", "cond": True, "nodes": [  # the branch rows repeat the step's locked version
        {"id": "recheck-numeric-checker", "step": "check", "agent_id": "numeric-checker-v2", "version": "2.0.0"}]}]}


def test_render_selection_lists_candidates_by_rank_and_the_locked_version():
    out = busctl.render_selection(PLAN, SELECTION, ROLES)
    assert "编排图 g1a2b3c" in out and "r-42" in out and "发起人：wangmin（客户经理）" in out
    body = out.splitlines()
    v2 = next(i for i, line in enumerate(body) if "numeric-checker-v2" in line)
    v1 = next(i for i, line in enumerate(body) if "numeric-checker " in line)
    assert v2 < v1 and "选中" in body[v2] and "有新版本" in body[v1] and "?" in body[v2]
    assert "空缺：没有在线的候选" in out and "模型的选择与规则不同，按规则" in out
    assert out.splitlines()[-1] == "锁定版本：check → numeric-checker-v2 2.0.0"
    assert "check.numeric@1（核验）" in out and "credit.history@1（取数）" in out and "analysis.risk@1（加工）" in out
    named = {**SELECTION, "initiator": {**SELECTION["initiator"], "display_name": "王敏"}}
    assert "发起人：王敏 wangmin（客户经理）" in busctl.render_selection(PLAN, named, ROLES)


class FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict[str, Any]:
        return self.payload


def test_audit_command_prints_the_selection_then_the_rows_and_no_secret(monkeypatch, capsys):
    secret = "kc-admin-secret-value"
    monkeypatch.setattr(busctl, "load", lambda name: {"kc_admin_password": secret, "ports": {}})

    def kc_admin(_sec):
        def call(method, path, body=None, ok=(200,), **params):
            if path == "/users":
                return [{"id": WANGMIN, "username": params["username"]}]
            return {"username": "wangmin"}
        return call
    monkeypatch.setattr(busctl, "kc_admin", kc_admin)
    gets: list[str] = []

    class Session:
        def get(self, url, timeout=None):
            gets.append(url)
            return FakeResponse(PLAN if "/plans/" in url else SELECTION)
    monkeypatch.setattr(busctl, "session", Session)
    queries: list[dict[str, str]] = []

    def psql(container, sql, variables):
        queries.append(variables)
        return json.dumps([row(1, WANGMIN, "credit-records", conversation="eb-g1a2b3c-history-credit-records-1")])
    monkeypatch.setattr(busctl, "run_psql", psql)
    busctl.cmd_audit(argparse.Namespace(user="wangmin", plan="g1a2b3c", limit=10, service="http://svc:1",
                                        container="pg"))
    out = capsys.readouterr().out
    assert gets == ["http://svc:1/api/plans/g1a2b3c", "http://svc:1/api/selections/r-42"]
    assert queries == [{"tenant": "expert-bus", "uid": WANGMIN, "prefix": "eb-g1a2b3c-",
                        "probe": "expert-bus-initiator-probe", "limit": "10"}]
    assert out.index("选人记录") < out.index("授权审计") and "王敏 wangmin" in out
    assert "g1a2b3c · history-credit-records #1" in out and secret not in out and "Bearer" not in out


def test_audit_command_rejects_a_plan_id_that_is_not_an_id(monkeypatch):
    monkeypatch.setattr(busctl, "load", lambda name: {})
    with pytest.raises(SystemExit):
        busctl.cmd_audit(argparse.Namespace(user="", plan="g1'; drop", limit=1, service="", container="pg"))

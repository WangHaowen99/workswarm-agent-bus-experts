"""客户资料专家 (customer-data): answers from a branch's customer book, scoped by who is asking.

The book and its scope rules live with this expert (``data/customers.json``,
kept by the data department). The host only runs this role for a caller that
Agent Bus has verified (caller.py); rows outside that caller's scope are dropped
before the answer is built, so nothing downstream ever sees them. No model is
involved: the same question gives the same rows for the same person.

Scope comes from the caller's Agent Bus roles, first match wins:
``risk-manager`` sees the whole branch, ``customer-manager`` sees the
customers they manage (matched on the login name). Any other role sees nothing.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

from . import Role

if TYPE_CHECKING:
    from ..caller import Caller

DATA = Path(__file__).resolve().parents[2] / "data" / "customers.json"
COLUMNS = ("客户", "支行", "管户经理", "贷款余额（万元）", "逾期天数", "五级分类")


def _key(name: str) -> str:
    return re.sub(r"\s+", "", name).lower()


class CustomerData(Role):
    async def load(self) -> None:
        path = Path(self.config.get("data") or os.environ.get("EXPERT_BUS_CUSTOMERS") or DATA)
        self.book: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))

    def scope(self, caller: "Caller") -> dict[str, Any]:
        """The caller's scope: {"label", "rows", "who"}; rows already filtered."""
        staff = self.book.get("staff", {}).get(caller.username, {})
        who = " · ".join(x for x in (staff.get("name") or caller.username or caller.user_id, staff.get("title")) if x)
        for role in caller.roles:
            rule = self.book.get("scopes", {}).get(role)
            if not rule:
                continue
            rows = self.book.get("customers", [])
            if rule["scope"] == "own":
                rows = [r for r in rows if caller.username and r.get("manager") == caller.username]
            elif rule["scope"] != "branch":
                rows = []
            return {"label": rule["label"], "rows": rows, "who": who}
        return {"label": "无", "rows": [], "who": who}

    def answer(self, question: str, rows: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        """Pick rows for the question. Returns (what was asked, rows), rows from the scoped set only."""
        q = _key(question)
        named = [r for r in self.book.get("customers", []) if _key(r["name"]) in q]
        if named:
            wanted = {_key(r["name"]) for r in named}
            return "指定客户", [r for r in rows if _key(r["name"]) in wanted]
        if "逾期" in question:
            return "逾期客户", sorted((r for r in rows if r.get("overdue_days", 0) > 0),
                                   key=lambda r: -r["overdue_days"])
        return "全部客户", rows

    def table(self, rows: list[dict[str, Any]]) -> str:
        staff = self.book.get("staff", {})
        lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
        for r in rows:
            manager = staff.get(r.get("manager", ""), {}).get("name", r.get("manager", ""))
            lines.append(f"| {r['name']} | {r['sub_branch']} | {manager} | {r['loan']:,} | "
                         f"{r['overdue_days']} | {r['category']} |")
        return "\n".join(lines)

    async def run(self, user_input: str, metadata: dict[str, Any],
                  caller: "Caller | None" = None) -> AsyncIterator[dict[str, Any]]:
        if caller is None:  # the host never lets this happen; refuse rather than show anything
            raise PermissionError("customer-data needs a verified caller")
        if not hasattr(self, "book"):
            await self.load()
        scope = self.scope(caller)
        asked, rows = self.answer(user_input, scope["rows"])
        cid = "call_" + uuid.uuid4().hex[:12]
        yield {"type": "tool_start", "id": cid, "name": "query_customers",
               "args": {"query": asked, "caller": scope["who"], "scope": scope["label"]}}
        yield {"type": "tool_end", "id": cid, "name": "query_customers", "ok": True,
               "result": f"{scope['label']}：{len(rows)} 户"}
        head = f"数据范围：{scope['who']}（{scope['label']}），{self.book.get('as_of', '')} 台账，{asked}共 {len(rows)} 户。"
        if rows:
            text = head + "\n\n" + self.table(rows)
        elif asked == "指定客户":
            text = head + "\n\n查不到这个客户，或者它不在你的数据范围内。"
        else:
            text = head
        yield {"type": "text", "delta": text}
        yield {"type": "final", "text": text, "result": {
            "role": self.agent_id, "station": "查数", "query": asked, "scope": scope["label"],
            "caller": scope["who"], "rows": len(rows), "customers": [r["name"] for r in rows]}}


def create(config: dict[str, Any]) -> Role:
    return CustomerData(
        agent_id="customer-data", display_name="客户资料专家",
        description="按调用者的数据范围查询分行对公客户台账：客户经理只看本人管户，风险经理看全分行。",
        skills=[{"id": "overdue", "name": "逾期客户", "description": "列出数据范围内贷款逾期的客户",
                 "tags": ["station:查数"]},
                {"id": "profile", "name": "客户概况", "description": "查指定客户的贷款余额、逾期和五级分类",
                 "tags": ["station:查数"]}],
        avatar="Team-2", category="查数", publisher="数据管理部", requires_caller=True, config=config)

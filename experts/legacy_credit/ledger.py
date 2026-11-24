"""The credit approval system itself: who may see which customers, and their approval history.

This part knows nothing about A2A or the bus. The scope rules belong to the
credit department and live in its own data (``records.json``): ``risk-manager``
sees the whole branch, ``customer-manager`` the customers they manage, any
other role nothing. Rows outside the caller's scope are dropped before any
answer is built.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DATA = Path(__file__).resolve().parent / "records.json"


def _key(name: str) -> str:
    return re.sub(r"\s+", "", name).lower()


@dataclass(frozen=True)
class Scope:
    label: str                       # 全分行 / 本人管户 / 无
    who: str                         # 王敏 · 客户经理
    customers: list[dict[str, Any]]  # already filtered


class CreditLedger:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    @classmethod
    def load(cls, path: str | Path | None = None) -> "CreditLedger":
        return cls(json.loads(Path(path or DATA).read_text(encoding="utf-8")))

    @property
    def as_of(self) -> str:
        return str(self.data.get("as_of", ""))

    @property
    def system(self) -> str:
        return str(self.data.get("system", "授信审批系统"))

    def staff_name(self, username: str) -> str:
        return str(self.data.get("staff", {}).get(username, {}).get("name") or username)

    def scope(self, username: str, user_id: str, roles: tuple[str, ...]) -> Scope:
        staff = self.data.get("staff", {}).get(username, {})
        who = " · ".join(x for x in (staff.get("name") or username or user_id, staff.get("title")) if x)
        for role in roles:
            rule = self.data.get("scopes", {}).get(role)
            if not rule:
                continue
            rows = list(self.data.get("customers", []))
            if rule["scope"] == "own":
                rows = [c for c in rows if username and c.get("manager") == username]
            elif rule["scope"] != "branch":
                rows = []
            return Scope(rule["label"], who, rows)
        return Scope("无", who, [])

    def named(self, question: str) -> set[str]:
        """Customers of the whole book the question names (the answer only ever uses the scoped ones)."""
        q = _key(question)
        return {_key(c["name"]) for c in self.data.get("customers", []) if _key(c["name"]) in q}

    def history(self, question: str, scope: Scope) -> tuple[str, list[dict[str, Any]]]:
        """(what was asked, customers with their approvals), from the scoped customers only."""
        wanted = self.named(question)
        if wanted:
            return "指定客户", [c for c in scope.customers if _key(c["name"]) in wanted]
        return "全部客户", scope.customers

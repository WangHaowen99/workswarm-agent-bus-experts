"""Expert roles. A role turns one request into a stream of stream-profile events.

``run`` yields event dicts (see stream_profile) and ends with
``{"type": "final", "text": ..., "result": {...}}``. A role that sets
``requires_caller`` only runs for a caller the host has verified with Agent Bus
(see caller.py) and gets it as ``caller``; other roles get ``None``.

What a role offers is declared as capability ids from the platform catalog
(contracts §9.1): ``skills[].id`` is the capability id and ``skills[].name`` its
catalog name. ``family`` groups the versions of one expert (§9.2); ``publisher``
is the team that owns it.
"""
from __future__ import annotations

import importlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

if TYPE_CHECKING:
    from ..caller import Caller

# Capability id -> catalog name, as in the platform catalog (contracts §9.1, service/capabilities.json).
CAPABILITIES = {
    "customer.overdue@1": "查逾期客户",
    "customer.profile@1": "查客户资料",
    "credit.history@1": "查历史审批记录",
    "report.metrics@1": "查年报经营指标",
    "analysis.finance@1": "财务分析",
    "analysis.risk@1": "风险分析",
    "analysis.capital@1": "资本分析",
    "chart.render@1": "做图表",
    "report.write@1": "写报告",
    "check.numeric@1": "数值核验",
    "check.citation@1": "引用核验",
    "report.edit@1": "主编定稿",
}

# Owning team -> where to reach it (fictional addresses).
CONTACTS = {
    "数据管理部": "data-desk@example.com",
    "财务部": "finance-desk@example.com",
    "风险管理部": "risk-desk@example.com",
    "资产负债管理部": "alm-desk@example.com",
    "金融科技部": "fintech-desk@example.com",
    "数字化运营部": "digital-ops@example.com",
    "办公室": "office-desk@example.com",
    "战略研究部": "strategy-desk@example.com",
    "内控合规部": "compliance-desk@example.com",
    "董事会办公室": "board-office@example.com",
    "信贷管理部": "credit-desk@example.com",
    "洞见数据工作室": "hello@insight-studio.example.com",
}


def skill(capability: str, description: str, station: str = "") -> dict[str, Any]:
    """One card skill for a catalog capability; ``station`` tags it for the six-station flow."""
    return {"id": capability, "name": CAPABILITIES[capability], "description": description,
            "tags": [f"station:{station}"] if station else []}


@dataclass
class Role:
    agent_id: str
    display_name: str
    description: str
    skills: list[dict[str, Any]] = field(default_factory=list)
    version: str = "1.0.0"
    avatar: str = ""
    category: str = ""
    publisher: str = ""
    config: dict[str, Any] = field(default_factory=dict)
    requires_caller: bool = False
    family: str = ""    # expert family (contracts §9.2); empty = agent_id
    contact: str = ""   # empty = the publisher's address in CONTACTS

    def __post_init__(self) -> None:
        self.family = self.family or self.agent_id
        self.contact = self.contact or CONTACTS.get(self.publisher, "")

    async def load(self) -> None:
        """Load models, data and tools before the instance starts serving."""

    async def run(self, user_input: str, metadata: dict[str, Any],
                  caller: "Caller | None" = None) -> AsyncIterator[dict[str, Any]]:
        raise NotImplementedError
        yield {}  # pragma: no cover


EXPERT_IDS = ("material", "finance-analyst", "fin-insight", "risk-analyst", "capital-analyst", "chart", "visualizer",
              "writer", "report-writer", "numeric-checker", "numeric-checker-v2", "citation-checker",
              "editor-in-chief", "disclosure-officer")
ROLE_MODULES = {
    "demo": "expertbus_expert.roles.demo",
    "customer-data": "expertbus_expert.roles.customer",
    **{rid: "expertbus_expert.roles.experts" for rid in EXPERT_IDS},
}


def load_role(name: str, config_path: str | None = None, **overrides: Any) -> Role:
    if name not in ROLE_MODULES:
        raise SystemExit(f"unknown role {name!r}; choose from {', '.join(ROLE_MODULES)}")
    config = json.loads(Path(config_path).read_text(encoding="utf-8")) if config_path else {}
    config.update({k: v for k, v in overrides.items() if v is not None})
    module = importlib.import_module(ROLE_MODULES[name])
    return module.create({"role": name, **config})

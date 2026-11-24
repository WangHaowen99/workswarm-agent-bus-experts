"""What the leader is told and what each board task says (runs.py builds the graph from it).

Two flows share one graph engine:

* steps (contracts §9.6): the leader splits the task into 1–12 steps, one
  capability each; the graph has one row per step. Wording and validation of
  steps live here.
* the six stations of the annual report (§4.2), used when no steps are given:
  task topics, ids and duties per station.

wait_team / wait_check return the graph id (the card shows the graph and the
「确认开工」 button); start_plan, after the user confirmed, returns who to spawn
and the unconditional tasks. Revisions and re-checks are never the leader's to
create: the member that commits a failed check puts them on the board.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# ---- steps (contracts §9.1, §9.6) -------------------------------------------------------------------

CAPABILITIES_PATH = Path(__file__).resolve().parents[1] / "capabilities.json"
STEP_KEY = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
MAX_STEPS = 12
# rows the graph adds after a check step; a step may not take their names
RESERVED_KEYS = ("revise", "recheck", "review")


def load_capabilities(path: Path | None = None) -> list[dict[str, Any]]:
    """The platform's capability catalog; empty when it cannot be read."""
    try:
        raw = json.loads((path or CAPABILITIES_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    caps = raw.get("capabilities") if isinstance(raw, dict) else None
    return [c for c in caps or [] if isinstance(c, dict) and isinstance(c.get("id"), str)]


def order_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Steps in dependency order; among ready steps the one given first goes first.

    Raises ValueError on an unknown dependency or a cycle."""
    keys = {s["key"] for s in steps}
    for s in steps:
        for d in s.get("depends_on") or []:
            if d not in keys:
                raise ValueError(f"「{s['key']}」依赖的「{d}」不存在")
    placed: set[str] = set()
    pending, out = list(steps), []
    while pending:
        ready = next((s for s in pending if set(s.get("depends_on") or []) <= placed), None)
        if ready is None:
            raise ValueError("依赖成环：" + "、".join(s["key"] for s in pending))
        out.append(ready)
        placed.add(ready["key"])
        pending.remove(ready)
    return out


def check_steps(steps: list[dict[str, Any]], capabilities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The leader's steps, normalized to ``{key, title, capability, depends_on, duty}``.

    Raises ValueError with what to fix (the leader reads it and retries)."""
    if not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"steps 要 1～{MAX_STEPS} 步，现在是 {len(steps)} 步")
    known = {c["id"] for c in capabilities}
    if not known:
        raise ValueError("能力目录读不到，现在不能按步骤组队；不给 steps 可按年报六工位组队")
    out: list[dict[str, Any]] = []
    for s in steps:
        if not isinstance(s, dict):
            raise ValueError("steps 的每一项是一个对象：key、title、capability、depends_on、duty")
        key = str(s.get("key") or "")
        if not STEP_KEY.match(key):
            raise ValueError(f"key「{key}」不合规：小写字母开头，只用小写字母、数字和 -，最长 24 位")
        if key in RESERVED_KEYS:
            raise ValueError(f"key「{key}」是保留字，换一个")
        if any(o["key"] == key for o in out):
            raise ValueError(f"key「{key}」重复")
        title, duty = str(s.get("title") or "").strip(), str(s.get("duty") or "").strip()
        if not title:
            raise ValueError(f"「{key}」缺 title")
        if not duty:
            raise ValueError(f"「{key}」缺 duty：写这一步要交什么")
        cap = str(s.get("capability") or "")
        if cap not in known:
            raise ValueError(f"「{key}」的 capability「{cap}」不在能力目录里")
        deps = s.get("depends_on") or []
        if isinstance(deps, str):
            deps = [deps]
        if not isinstance(deps, list):
            raise ValueError(f"「{key}」的 depends_on 要写成 key 的列表")
        deps = list(dict.fromkeys(str(d) for d in deps))
        if key in deps:
            raise ValueError(f"「{key}」不能依赖自己")
        out.append({"key": key, "title": title, "capability": cap, "depends_on": deps, "duty": duty})
    order_steps(out)
    return out


def step_content(duty: str, goal: str) -> str:
    """A step's board task: what this step hands over, then the user's request word for word."""
    return f"{duty}\n用户原话：{goal}" if goal else duty


def revise_duty(title: str) -> str:
    return f"按核验意见修订「{title}」的交付：逐条改正下列问题，其余内容不动。"


def recheck_duty(title: str) -> str:
    return f"复核修订后的「{title}」，逐条给出规则结论、问题数字和正确写法。"


# ---- six stations (contracts §4.2) ------------------------------------------------------------------

# Task topic per demo expert (task.png); other experts use their first skill name.
TOPICS = {
    "material": "经营指标与原文页码",
    "finance-analyst": "盈利能力与净息差",
    "fin-insight": "财务要点速览",
    "risk-analyst": "资产质量与拨备",
    "capital-analyst": "资本充足与分红",
    "chart": "表格与图表",
    "visualizer": "趋势图与数据表",
    "writer": "经营分析章节初稿",
    "numeric-checker": "数值规则 N1–N7",
    "citation-checker": "引用规则 C1–C2",
    "editor-in-chief": "汇总交付",
}
# ASCII task ids: station key + agent id.
KEYS = {"查数": "data", "分析": "ana", "图表": "chart", "写作": "draft", "核验": "check", "主编": "final"}
DUTY = {
    "查数": "查齐本章要用的经营指标（当年与上年），每个数字给出年报原文页码，整理成数据底稿。",
    "分析": "基于查数底稿，写本主题的分析结论：先结论、再数字与同比变化、再原文中的原因，数字带原文页码。",
    "图表": "把分析用到的关键指标排成对比表并出图，图注写明数据来源页码。",
    "写作": "按分析结论和图表写成章节初稿：小标题加 2–4 段正文，每个数字紧跟原文页码。",
    "核验": "核验写作专家的章节初稿，逐条给出规则结论、问题数字和正确写法。",
    "主编": "汇总各工位产出与两项核验结论，给出定稿意见和必须修改的问题清单。这是交给用户批准的终稿意见，团队不再返工。",
}

# ---- what the leader is told -----------------------------------------------------------------------

SAY_EXPLORED = "编排图已出，确认后开工。"
SAY_CHECKED = "全员就绪，编排图已出，确认后开工。"
WAIT_CONFIRM = ("编排图和「确认开工」按钮已显示在卡片里。现在不建团队、不拉成员、不建任务：只回复 say 这一句，然后结束本轮。"
                "用户在卡片上点「确认开工」后，对话里会收到「确认开工」，那时调用 start_plan(plan_id)。")
WAIT_UNFILLED = ("编排图里有步骤没有可用的专家（见 unfilled），不能开工。只回复 say 这一句，然后结束本轮；"
                 "用户启动专家或开通权限后，再重新组队。")
NO_ROSTER = "没有在线专家可用：先在专家管理页启动专家，再重新 explore_team。"
# step runs: a step goes vacant for more than being offline (not granted to this person, not released)
NO_ROSTER_STEPS = ("没有一步选到可用的专家，各步的原因见 unfilled（离线要先启动专家，未开通要找管理员开通，未发布要先通过验收）。"
                   "只用一两句把原因告诉用户，然后结束本轮；不要换别的工具或自己动手绕过。")


def say_unfilled(titles: list[str]) -> str:
    return "「" + "」「".join(titles) + "」没有可用的专家，暂不能开工。"


_NEXT_HEAD = ("团队还没建就先调用 build_team（只调一次，等它返回）；再按 spawn 对每位专家调用 spawn_teammate（参数照抄，同一轮一起发出）；"
              "再调用一次 create_task(tasks=tasks)，task_id、title、assignee、depends_on、content 照抄。然后只回复 say 这一句，结束本轮——"
              "调度器会按依赖开工，每一步开工前系统都会核对编排图，不在图上的任务不会执行。")
_NEXT_BRANCH = "核验不通过时，修订和复核任务由系统自动加入任务板，不要自己建、改或催。"
NEXT = (_NEXT_HEAD + "之后被唤醒时只写一行进展（如「资料专家 完成「查数」· 42 项指标」），不读成员的交付、不复核数字。"
        + _NEXT_BRANCH +
        "主编的任务完成就是终点：只回复「主编汇总完成，待你在卡片上批准。」和一句主编意见，不再调用工具。")
NEXT_STEPS = (_NEXT_HEAD + "之后被唤醒时只写一行进展（如「客户资料专家 完成「查逾期客户」· 12 户」），不读成员的交付、不复核数字。"
              + _NEXT_BRANCH +
              "全部步骤完成就是终点：只回复「全部完成，待你在卡片上批准。」和一句结论，不再调用工具。")

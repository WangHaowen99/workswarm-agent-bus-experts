"""Turn a roster into what the team leader does next: who to spawn and the station tasks.

wait_team / wait_check hand this to the leader so the six-station pipeline is
the same every run, whatever the leader model would improvise:

    查数 → 分析 (one task per analyst, in parallel) → 图表 → 写作 → 核验 (two, in parallel) → 主编

``spawn`` maps onto spawn_teammate (member_name = agent_id, cli_agent = agentbus,
contracts §6); ``tasks`` onto one create_task(tasks=[...]) call with assignee and
depends_on, so the scheduler starts each task once its upstream is done.
"""
from __future__ import annotations

from typing import Any

from .catalog import STATIONS, Profile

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


def _topic(agent_id: str, profile: Profile | None) -> str:
    if agent_id in TOPICS:
        return TOPICS[agent_id]
    names = [t.get("name") for t in (profile.tasks if profile else []) if t.get("name")]
    return names[0] if names else (profile.display_name if profile else agent_id)


def build_plan(roster: list[dict[str, Any]], goal: str, profiles: dict[str, Profile]) -> dict[str, Any]:
    """{spawn: [...], tasks: [...], say: str} for a roster of {station, agent_id, display_name}."""
    by_station: dict[str, list[dict[str, Any]]] = {}
    for r in roster:
        by_station.setdefault(str(r.get("station") or ""), []).append(r)
    order = [s for s in STATIONS if s in by_station] + [s for s in by_station if s not in STATIONS]
    spawn, tasks = [], []
    seen: set[str] = set()
    upstream: list[str] = []
    analyses: list[str] = []
    for station in order:
        ids: list[str] = []
        # 写作 reads the analyses directly as well as the chart
        needs = list(dict.fromkeys(analyses + upstream)) if station == "写作" else list(upstream)
        for r in by_station[station]:
            aid = str(r["agent_id"])
            prof = profiles.get(aid)
            name = str(r.get("display_name") or (prof.display_name if prof else aid))
            if aid not in seen:
                seen.add(aid)
                duty = prof.description if prof and prof.description else DUTY.get(station, "")
                spawn.append({"member_name": aid, "display_name": name, "cli_agent": "agentbus",
                              "desc": f"{station}工位：{duty}".rstrip("：")})
            task_id = f"{KEYS.get(station, 'st')}-{aid}"
            ids.append(task_id)
            tasks.append({"task_id": task_id, "title": f"{station}：{_topic(aid, prof)}", "assignee": aid,
                          "depends_on": list(needs),
                          "content": f"任务：{goal}\n本工位（{station}）：{DUTY.get(station, '完成本工位的工作。')}"})
        if station == "分析":
            analyses = ids
        upstream = ids
    return {"spawn": spawn, "tasks": tasks}


NEXT = ("团队还没建就先调用 build_team（只调一次，等它返回）；再按 spawn 对每位专家调用 spawn_teammate（参数照抄，同一轮一起发出）；再调用一次 create_task(tasks=tasks)，"
        "task_id、title、assignee、depends_on、content 照抄。然后只回复 say 这一句，结束本轮——调度器会按依赖开工。"
        "之后被唤醒时只写一行进展（如「资料专家 完成「查数」· 42 项指标」），不读成员的交付、不复核数字。"
        "主编的任务完成就是终点：只回复「主编汇总完成，待你批准。」和一句主编意见，不再调用工具、不发起返工——返工由用户决定。")

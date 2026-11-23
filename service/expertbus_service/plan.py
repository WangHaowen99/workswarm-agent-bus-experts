"""Station wording shared by the graph (runs.py): task topics, ids and duties per station.

wait_team / wait_check return the graph id (the card shows the graph and the
「确认开工」 button); start_plan, after the user confirmed, returns who to spawn
and the unconditional tasks. Revisions and re-checks are never the leader's to
create: the member that commits a failed check puts them on the board.
"""
from __future__ import annotations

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

WAIT_CONFIRM = ("编排图和「确认开工」按钮已显示在卡片里。现在不建团队、不拉成员、不建任务：只回复 say 这一句，然后结束本轮。"
                "用户在卡片上点「确认开工」后，对话里会收到「确认开工」，那时调用 start_plan(plan_id)。")
NEXT = ("团队还没建就先调用 build_team（只调一次，等它返回）；再按 spawn 对每位专家调用 spawn_teammate（参数照抄，同一轮一起发出）；"
        "再调用一次 create_task(tasks=tasks)，task_id、title、assignee、depends_on、content 照抄。然后只回复 say 这一句，结束本轮——"
        "调度器会按依赖开工，每一步开工前系统都会核对编排图，不在图上的任务不会执行。"
        "之后被唤醒时只写一行进展（如「资料专家 完成「查数」· 42 项指标」），不读成员的交付、不复核数字。"
        "核验不通过时，修订和复核任务由系统自动加入任务板，不要自己建、改或催。"
        "主编的任务完成就是终点：只回复「主编汇总完成，待你在卡片上批准。」和一句主编意见，不再调用工具。")

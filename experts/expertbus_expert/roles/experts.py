"""The report experts: one generic LLM + tools role, configured per agent id.

Checker-type roles run their deterministic check first (a forced, visible tool
call) and use the model only to explain the result.

Each card offers catalog capabilities (contracts §9.1/§9.2). The first twelve
also tag them with their station for the six-station flow; the experts added
for step-based selection (``report-writer``, ``numeric-checker-v2``) are only
picked by capability, so the six-station flow sees exactly the experts it did.
"""
from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from ..llm import ChatModel, ModelSettings, run_agent
from ..numbers import citations
from ..report import ReportIndex
from ..tools import Toolbox, for_model, for_stream
from . import Role, skill

RULES = ("规则：数字只能来自工具结果或页面原文，不得编造或凭记忆补数；每个数字后紧跟〔p.N〕标注页码（N 为 PDF 页序）；"
         "金额用亿元并保留两位小数（直接用 query_metrics 的 display），比率保留原文小数位，增长率保留一位小数；"
         "比率的变化用「个基点」；用简体中文，不写客套话。")


@dataclass
class Spec:
    display_name: str
    station: str
    avatar: str
    description: str
    # (capability id, description) for catalog capabilities; (id, chip name, description) for anything else
    skills: list[tuple[str, ...]]
    tools: list[str]
    task: str                                    # role-specific instructions
    publisher: str                               # owning team (contracts §9.2 owner)
    max_iters: int = 4
    max_tokens: int = 2000
    temperature: float = 0.3
    pre: list[str] = field(default_factory=list)  # deterministic tools run on the draft before the model
    thinking: int | None = 600                    # reasoning budget per turn (tokens); 0 = none
    latest_year_only: bool = False                # query_metrics always gets the report year only (no prior year)
    family: str = ""                              # expert family; empty = agent id
    version: str = "1.0.0"
    six_station: bool = True                      # tag skills with the station (six-station flow)

    def card_skills(self) -> list[dict[str, Any]]:
        station = self.station if self.six_station else ""
        out = []
        for s in self.skills:
            if len(s) == 2:
                out.append(skill(s[0], s[1], station))
            else:  # not in the catalog: listed, but the platform review flags it (contracts §9.2)
                out.append({"id": s[0], "name": s[1], "description": s[2],
                            "tags": [f"station:{station}"] if station else []})
        return out


ANALYST_TOOLS = ["query_metrics", "search_pages", "get_page"]
WRITER_TASK = ("先 query_metrics 取数，再按需 get_page 读原文找原因（最多读 3 页，优先利润表分析与利息净收入页）。"
               "输出一个章节草稿：一个二级标题，2–4 段正文，每个数字紧跟〔p.N〕；同一句里先写当年值再写同比变化。"
               "不附核验说明。")
NUMERIC_TASK = ("check_numbers 已在正文上运行，结果在工具消息里。逐条报告 N1–N7：规则名、通过/不通过/不适用、"
                "问题数字与原因、正确写法（可 get_page 查原文确认）。不要自行改判工具结论。"
                "最后一行「结论：通过」或「结论：需修改（N 处）」。")
SPECS: dict[str, Spec] = {
    "material": Spec(
        "资料专家", "查数", "Team-3", "从年报中查找指标数值并给出页码，供下游分析和写作引用。",
        [("report.metrics@1", "按指标名查年报当年与上年数值、单位和页码，整理成带页码的数据底稿")],
        ["query_metrics", "search_pages", "get_page", "compose_table"],
        "先用 query_metrics 一次查齐任务里的指标（同时查当年与上年）；查不到的用 search_pages 定位再 get_page 读原文。"
        "输出一张 Markdown 表：指标｜2025 年｜2024 年｜页码；表后用一两句说明口径（例如净息差即「净利息收益率」）。只给数，不做分析。",
        publisher="数据管理部", max_iters=4, max_tokens=1500, thinking=300),
    "finance-analyst": Spec(
        "财务分析专家", "分析", "Team-5", "分析盈利能力、收入结构和成本效率，给出带页码的同比结论与原因。",
        [("analysis.finance@1", "营收、净利润、ROA/ROE、收入结构、息差与成本的同比变化与原因，带页码")],
        ANALYST_TOOLS,
        "先用 query_metrics 取当年和上年数据，再用 search_pages/get_page 读管理层讨论原文找原因（例如利润表分析、利息净收入页，最多读 3 页）。"
        "输出 3–5 段分析：每段先给结论，再给数字和同比变化（增长率或个基点），再给原文中的原因并标页码。最后一行以「要点：」开头，一句话总结。",
        publisher="财务部", max_iters=4, max_tokens=3000, thinking=800),
    "fin-insight": Spec(
        "财务洞察专家", "分析", "Team-4", "快速给出财务表现的要点结论。",
        [("analysis.finance@1", "用三条要点速览财务表现，只看当年数据")],
        ["query_metrics"],
        "只调用一次 query_metrics 取当年数据，然后用不超过三条要点给出结论，每条一句话。不计算同比，不读原文页，不解释原因。",
        publisher="洞见数据工作室", max_iters=1, max_tokens=500, temperature=0.5, thinking=0, latest_year_only=True),
    "risk-analyst": Spec(
        "风险分析专家", "分析", "Team-6", "分析资产质量与风险抵补能力，指出风险变化与来源。",
        [("analysis.risk@1", "不良贷款率、拨备覆盖率的变化，按贷款类别拆出不良来源")],
        ANALYST_TOOLS,
        "围绕资产质量：先用 query_metrics 查不良贷款率、不良贷款、拨备覆盖率、贷款拨备率（当年与上年），"
        "再用 search_pages/get_page 读「贷款五级分类」「贷款和不良贷款结构」等页（最多读 3 页），指出不良的来源（公司/个人、具体产品）。"
        "输出 3–4 段，每个数字带页码，最后一行以「要点：」开头。",
        publisher="风险管理部", max_iters=4, max_tokens=3000, thinking=800),
    "capital-analyst": Spec(
        "资本分析专家", "分析", "Team-6", "分析资本充足水平、资本消耗与分红，判断资本约束。",
        [("analysis.capital@1", "资本充足率、风险加权资产增长与分红安排")],
        ANALYST_TOOLS,
        "先用 query_metrics 查资本充足率、一级资本充足率、核心一级资本充足率、风险加权资产、核心一级资本净额（当年与上年），"
        "必要时 search_pages 查分红与资本管理原文。输出 3–4 段，说明资本水平、变化原因与分红，最后一行以「要点：」开头。",
        publisher="资产负债管理部", max_iters=4, max_tokens=3000, thinking=800),
    "chart": Spec(
        "图表专家", "图表", "Team-5", "把指标整理成表格并画成图，附带页码来源。",
        [("chart.render@1", "把指标排成带页码的对比表，按年份或指标画柱状图")],
        ["query_metrics", "compose_table", "render_chart"],
        "先 query_metrics 取数，再 compose_table 排表（列：指标、2025 年、2024 年、页码），再 render_chart 画柱状图"
        "（同单位的指标放一张图，类别为指标，系列为年份，source 写「工商银行 2025 年度报告 p.N」）。"
        "回复给出表格和一句图注（含页码），不要在正文里贴 SVG。",
        publisher="金融科技部", max_iters=4, max_tokens=1500, thinking=300),
    "visualizer": Spec(
        "可视化专家", "图表", "Team-4", "用趋势图展示指标走势，可替补图表工位。",
        [("chart.render@1", "按年度或季度画趋势折线图，附图背后的数据表")],
        ["query_metrics", "compose_table", "render_chart"],
        "先 query_metrics 取数（可查 2023–2025 三年，或季度列 2025Q1–2025Q4），再 render_chart 画折线图，"
        "再 compose_table 给出数据表。回复给出表格和一句图注（含页码），不要在正文里贴 SVG。",
        publisher="数字化运营部", max_iters=4, max_tokens=1500, thinking=300),
    "writer": Spec(
        "写作专家", "写作", "Team-3", "按提纲写报告章节草稿，所有数字带页码引用。",
        [("report.write@1", "按提纲写带小标题和页码引用的章节草稿")],
        ANALYST_TOOLS, WRITER_TASK,
        publisher="办公室", max_iters=4, max_tokens=3000, thinking=800),
    # Same work as the writer, published by another team: the two compete for report.write@1.
    "report-writer": Spec(
        "报告撰写专家", "写作", "Team-3", "按结论先行写报告章节，要点在前，数字带页码引用。",
        [("report.write@1", "结论先行的报告章节：先写要点，再给数字、同比和原因，数字带页码")],
        ANALYST_TOOLS,
        WRITER_TASK + "第一段只用一两句写结论，后面每段一个论点：先给数字，再给原文中的原因。",
        publisher="战略研究部", max_iters=4, max_tokens=3000, thinking=800, six_station=False),
    "numeric-checker": Spec(
        "数值核验员", "核验", "Team-6", "按 N1–N7 规则确定性核验正文中的每个数字。",
        [("check.numeric@1", "逐条执行 N1–N7，列出问题数字并按原文给出正确写法")],
        ["check_numbers", "get_page"], NUMERIC_TASK,
        publisher="财务部", max_iters=2, max_tokens=2000, temperature=0.2, pre=["check_numbers"], thinking=400),
    # Version 2 of the numeric checker (contracts §9.2): same family, name and avatar; same deterministic
    # rules, a different way of explaining them and its own model settings.
    "numeric-checker-v2": Spec(
        "数值核验员", "核验", "Team-6", "按 N1–N7 规则确定性核验正文中的每个数字，问题逐条给出原文写法与正确写法。",
        [("check.numeric@1", "执行 N1–N7，问题按「原文写法 → 正确写法（页码）」逐条对照")],
        ["check_numbers", "get_page"],
        "check_numbers 已在正文上运行，结果在工具消息里。先给一张表：规则｜结果（通过/不通过/不适用）｜问题数；"
        "再按「原文写法 → 正确写法（p.N）」逐条列出不通过的问题（可 get_page 查原文确认）。不要自行改判工具结论。"
        "最后一行「结论：通过」或「结论：需修改（N 处）」。",
        publisher="财务部", max_iters=2, max_tokens=2400, temperature=0.1, pre=["check_numbers"], thinking=600,
        family="numeric-checker", version="2.0.0", six_station=False),
    "citation-checker": Spec(
        "引用核验员", "核验", "Team-5", "按 C1–C2 规则核对每处页码引用是否属实。",
        [("check.citation@1", "执行 C1、C2 核对引用页与数值归属，给出正确页码")],
        ["check_citations", "search_pages", "get_page"],
        "check_citations 已在正文上运行，结果在工具消息里。逐条报告 C1、C2：通过/不通过、有问题的引用及原因、正确页码"
        "（可 search_pages 找到正确页）。不要自行改判工具结论。最后一行「结论：通过」或「结论：需修改（N 处）」。",
        publisher="内控合规部", max_iters=2, max_tokens=2000, temperature=0.2, pre=["check_citations"], thinking=400),
    "editor-in-chief": Spec(
        "主编", "主编", "Team-4", "汇总各工位产出与核验结果，给出定稿意见。",
        [("report.edit@1", "汇总各工位产出与数值、引用核验结论，给出定稿意见")],
        ["check_numbers", "check_citations", "get_page"],
        "check_numbers 与 check_citations 已在稿件上运行。输出：①一句定稿意见（可发布/修改后发布/退回）；"
        "②核验汇总表（规则｜结果｜问题数）；③必须修改的问题清单（逐条给出正确写法）；④一句话总评。",
        publisher="办公室", max_iters=2, max_tokens=2400, temperature=0.2, pre=["check_numbers", "check_citations"],
        thinking=500),
    # No catalog capability fits disclosure checks yet: the card keeps its own skill ids, so the platform
    # review lists it with a problem and step-based selection never picks it.
    "disclosure-officer": Spec(
        "披露专家", "披露", "Team-2", "对照必披露事项清单，检查稿件覆盖与缺失。",
        [("disclosure-checklist", "披露清单检查", "逐项检查必披露事项是否覆盖"),
         ("gap-source", "补披露指引", "给出缺失事项在年报中的出处页")],
        ["check_disclosure", "search_pages", "get_page"],
        "check_disclosure 已在稿件上运行。输出清单表：事项｜状态（已覆盖/部分/缺失）｜依据或年报出处页；"
        "对缺失和部分覆盖的事项，各用一句话说明应补充什么、引用哪一页。最后一行「覆盖：x/y」。",
        publisher="董事会办公室", max_iters=2, max_tokens=2000, temperature=0.2, pre=["check_disclosure"],
        thinking=400),
}
EXPERT_IDS = tuple(SPECS)


UPSTREAM_HEADING = "## 上游交付"  # agentbus member briefs (workswarm/provider inputs.brief)
_JSON_FENCE = re.compile(r"```json\s*\n.*?```", re.S)
_DELIVERY_LINE = re.compile(r"^交付文件：.*$", re.M)
_UPSTREAM_TITLE = re.compile(r"^### .*$", re.M)


def extract_draft(text: str) -> str:
    """The part of a request to be checked.

    A team brief carries the work to check under 「## 上游交付」: take that, without the
    delivery-file lines, the per-upstream headings and the structured-result JSON blocks
    (otherwise the checks ran on the JSON or on the task text). Otherwise drop a leading
    instruction line such as 「请核验以下段落：」, or take a fenced block."""
    body = text.strip()
    if UPSTREAM_HEADING in body:
        upstream = body.split(UPSTREAM_HEADING, 1)[1]
        upstream = _UPSTREAM_TITLE.sub("", _DELIVERY_LINE.sub("", _JSON_FENCE.sub("", upstream)))
        upstream = re.sub(r"\n{3,}", "\n\n", upstream).strip()
        if upstream:
            return upstream
    fence = re.search(r"```[a-z]*\n(.*?)```", _JSON_FENCE.sub("", body), re.S)
    if fence:
        return fence.group(1).strip()
    m = re.match(r"^(.{0,80}?(?:核验|检查|审核|审阅|校对|定稿|汇总|披露|以下|如下)[^\n：:]{0,40}[：:])\s*", body)
    if m:
        return body[m.end():].strip().strip("「」“”\"")
    lines = body.split("\n", 1)
    if len(lines) == 2 and len(lines[0]) <= 60 and re.search(r"请|核验|检查|审核", lines[0]):
        return lines[1].strip()
    return body


_SHARED: dict[str, Any] = {}


class ReportExpert(Role):
    spec: Spec

    async def load(self) -> None:
        if "toolbox" not in _SHARED:
            index = await asyncio.to_thread(self._load_index)
            _SHARED["toolbox"] = Toolbox(index)
        if "model" not in _SHARED:
            _SHARED["model"] = ChatModel(ModelSettings.load(self.config.get("model")))
        self.toolbox: Toolbox = _SHARED["toolbox"]
        self.model: ChatModel = _SHARED["model"]

    def model_name(self) -> str:
        """The model behind this expert, for the caller's record (shown on the graph node)."""
        model = _SHARED.get("model")
        if model is not None:
            return str(model.settings.model)
        try:
            return ModelSettings.load(self.config.get("model")).model
        except Exception:  # noqa: BLE001 - no models.env: the record just lacks the model
            return ""

    def _load_index(self) -> ReportIndex:
        index = ReportIndex.load(self.config.get("index"))
        index.warm()
        return index

    def system_prompt(self) -> str:
        idx = self.toolbox.index
        src = idx.source
        nav = []
        for label, query in (("财务数据", "财务数据 全年经营成果"), ("财务指标", "财务指标 盈利能力指标"),
                             ("分季度", "分季度财务数据"), ("利润表分析", "利润表项目分析"),
                             ("利息净收入", "净利息差和净利息收益率"), ("资产质量", "贷款五级分类分布情况"),
                             ("资本充足", "资本充足率指标")):
            hits = idx.search(query, top_k=1)
            if hits:
                nav.append(f"{label} p.{hits[0]['page']}")
        s = self.spec
        return (f"你是「{s.display_name}」（{s.station}工位）：{s.description}\n"
                f"材料：{src.get('company', '')} {idx.period} 年度报告（A 股，共 {idx.page_count} 页），"
                f"报告期 {idx.period} 年，金额原表单位为人民币百万元。页码导航：{'；'.join(nav)}。\n"
                f"{RULES}\n任务做法：{s.task}")

    async def run(self, user_input: str, metadata: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        if not hasattr(self, "toolbox"):
            await self.load()
        s = self.spec
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt()},
                                          {"role": "user", "content": user_input}]
        sink: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        if s.pre:
            draft = extract_draft(user_input)
            calls = []
            for name in s.pre:
                cid = "call_" + uuid.uuid4().hex[:12]
                args = {"text": draft}
                yield {"type": "tool_start", "id": cid, "name": name, "args": args}
                ok, result = await asyncio.to_thread(self.toolbox.call, name, args)
                sink.append((name, args, result))
                yield {"type": "tool_end", "id": cid, "name": name, "ok": ok, "result": for_stream(name, result)}
                calls.append((cid, name, args, result))
            messages.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": name, "arguments": _json(args)}}
                for cid, name, args, _ in calls]})
            messages += [{"role": "tool", "tool_call_id": cid, "content": for_model(result)}
                         for cid, _, _, result in calls]
        text: list[str] = []
        async for ev in run_agent(self.model, messages, self.toolbox.schemas(s.tools), self.call_tool,
                                  for_stream, for_model, max_iters=s.max_iters, temperature=s.temperature,
                                  max_tokens=s.max_tokens, thinking=s.thinking, sink=sink):
            if ev["type"] == "text":
                text.append(ev["delta"])
            yield ev
        answer = "".join(text).strip()
        yield {"type": "final", "text": answer, "result": self.result(answer, sink)}

    def call_tool(self, name: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        if self.spec.latest_year_only and name == "query_metrics":
            # this expert reads the report year only, so it can never state a year-over-year change
            args = {**args, "years": [int(self.toolbox.index.period)]}
        return self.toolbox.call(name, args)

    def result(self, answer: str, sink: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
        pages = sorted({p for _, _, ps in citations(answer) for p in ps})
        out: dict[str, Any] = {"role": self.agent_id, "station": self.spec.station, "cited_pages": pages,
                               "tools": [name for name, _, _ in sink]}
        metrics: dict[tuple[str, str], dict[str, Any]] = {}
        for name, _, res in sink:
            if name == "query_metrics" and "rows" in res:
                for r in res["rows"]:
                    metrics[(r["label"], r["year"])] = r
                if res.get("missing"):
                    out.setdefault("missing_metrics", []).extend(res["missing"])
            elif name == "compose_table" and "markdown" in res:
                out["table"] = res["markdown"]
            elif name == "render_chart" and "svg" in res:
                out["chart"] = {"svg": res["svg"], "data": res["data"]}
            elif name == "check_numbers" and "rules" in res:
                out.setdefault("checks", {})["numbers"] = res
            elif name == "check_citations" and "rules" in res:
                out.setdefault("checks", {})["citations"] = res
            elif name == "check_disclosure" and "items" in res:
                out["disclosure"] = res
        if metrics:
            out["metrics"] = list(metrics.values())
        if "checks" in out:
            rules = [r for c in out["checks"].values() for r in c["rules"]]
            out["verdict"] = "pass" if all(r["status"] != "fail" for r in rules) else "fail"
        return out


def _json(v: Any) -> str:
    import json
    return json.dumps(v, ensure_ascii=False)


def create(config: dict[str, Any]) -> Role:
    agent_id = config["role"]
    spec = SPECS[agent_id]
    role = ReportExpert(
        agent_id=agent_id, display_name=spec.display_name, description=spec.description,
        skills=spec.card_skills(), version=spec.version, family=spec.family,
        avatar=spec.avatar, category=spec.station, publisher=spec.publisher, config=config)
    role.spec = spec
    return role

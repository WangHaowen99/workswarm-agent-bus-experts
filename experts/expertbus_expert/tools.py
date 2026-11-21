"""The experts' tools: JSON schemas for the model and a dispatcher that runs them.

All tools are deterministic and local; results are JSON-serialisable dicts.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .checks import Checker, check_disclosure
from .render import compose_table, render_chart
from .report import ReportIndex

SCHEMAS: dict[str, dict[str, Any]] = {
    "search_pages": {
        "description": "在年报全文中按关键词检索，返回最相关的页码与片段。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "关键词，多个用空格分隔，如「净息差 下降」"},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 8}}, "required": ["query"]}},
    "get_page": {
        "description": "读取年报某一页的原文（页码为 PDF 页序）。",
        "parameters": {"type": "object", "properties": {"page": {"type": "integer"}}, "required": ["page"]}},
    "query_metrics": {
        "description": "按指标名查年报表格中的数值，返回每年的值、单位与页码（金额另给亿元换算）。",
        "parameters": {"type": "object", "properties": {
            "names": {"type": "array", "items": {"type": "string"},
                      "description": "指标名，如 营业收入、净利润、净息差、不良贷款率、拨备覆盖率、资本充足率"},
            "years": {"type": "array", "items": {"type": "integer"}, "description": "年份，默认 [2025, 2024]"}},
            "required": ["names"]}},
    "compose_table": {
        "description": "把若干行数据排成 Markdown 表格。",
        "parameters": {"type": "object", "properties": {
            "rows": {"type": "array", "items": {"type": "object"}, "description": "每行一个对象，键为列名"},
            "columns": {"type": "array", "items": {"type": "string"}},
            "title": {"type": "string"}, "unit": {"type": "string"}}, "required": ["rows"]}},
    "render_chart": {
        "description": "画一张小图（柱状或折线），返回 SVG 与数据。",
        "parameters": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["bar", "line"]}, "title": {"type": "string"},
            "categories": {"type": "array", "items": {"type": "string"}},
            "series": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "values": {"type": "array", "items": {"type": "number"}}}}},
            "unit": {"type": "string"}, "source": {"type": "string"}},
            "required": ["categories", "series"]}},
    "check_numbers": {
        "description": "确定性数值核验 N1–N7（单位、复算、同比方向、合计、报告期、材料外数字、小数位）。",
        "parameters": {"type": "object", "properties": {"text": {"type": "string", "description": "待核验正文"}},
                       "required": ["text"]}},
    "check_citations": {
        "description": "确定性引用核验 C1（引用页含该数字/原句）、C2（数值归属的主体与原文一致）。",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    "check_disclosure": {
        "description": "按必披露事项清单检查正文覆盖情况。",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
}


class Toolbox:
    def __init__(self, index: ReportIndex) -> None:
        self.index = index
        self.checker = Checker(index)
        self.fns: dict[str, Callable[..., dict[str, Any]]] = {
            "search_pages": lambda query, top_k=5: {"results": index.search(query, int(top_k))},
            "get_page": lambda page: index.get_page(int(page)),
            "query_metrics": lambda names, years=None: index.query_metrics(
                [names] if isinstance(names, str) else names, years),
            "compose_table": lambda rows, columns=None, title="", unit="": compose_table(rows, columns, title, unit),
            "render_chart": lambda **spec: render_chart(spec),
            "check_numbers": lambda text: self.checker.check_numbers(text),
            "check_citations": lambda text: self.checker.check_citations(text),
            "check_disclosure": lambda text: check_disclosure(index, text),
        }

    def schemas(self, names: list[str]) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": n, **SCHEMAS[n]}} for n in names]

    def call(self, name: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        fn = self.fns.get(name)
        if fn is None:
            return False, {"error": f"unknown tool {name}"}
        try:
            return True, fn(**args)
        except TypeError as exc:
            return False, {"error": f"参数错误：{exc}"}
        except Exception as exc:  # a tool bug must not end the conversation
            return False, {"error": f"{type(exc).__name__}: {exc}"}


def for_model(result: dict[str, Any], limit: int = 6000) -> str:
    """Tool result as the model sees it (SVG bodies replaced by a note)."""
    slim = dict(result)
    if "svg" in slim:
        slim["svg"] = f"（SVG {len(result['svg'])} 字节，已生成）"
    text = json.dumps(slim, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…(截断)"


def for_stream(name: str, result: dict[str, Any], limit: int = 1200) -> str:
    """Short tool result for the tool_end event (what a tool card shows)."""
    if "error" in result:
        return result["error"]
    if name == "query_metrics":
        rows = [f"{r['label']} {r['year']}: {r.get('display', r['text'])}（p.{r['page']}）" for r in result["rows"]]
        if result.get("missing"):
            rows.append("未找到：" + "、".join(result["missing"]))
        text = "\n".join(rows)
    elif name == "search_pages":
        text = "\n".join(f"p.{r['page']}（{r['score']}）{r['snippet'][:60]}" for r in result["results"])
    elif name == "get_page":
        text = f"p.{result['page']}：" + result.get("text", "")[:300]
    elif name == "compose_table":
        text = result.get("markdown", "")
    elif name == "render_chart":
        text = result["svg"] if len(result["svg"]) <= 6000 else f"SVG {len(result['svg'])} 字节"
        return text
    elif name in ("check_numbers", "check_citations"):
        lines = [result["summary"]]
        for r in result["rules"]:
            mark = {"pass": "通过", "fail": "不通过", "n/a": "不适用"}[r["status"]]
            lines.append(f"{r['id']} {r['name']}：{mark}（{r['checked']} 项，{r['failed']} 处问题）")
            lines += [f"  · {i['text']}：{i['detail']}" for i in r["issues"][:3]]
        text = "\n".join(lines)
    elif name == "check_disclosure":
        text = result["summary"] + "\n" + "\n".join(
            f"{i['id']} {i['item']}：{ {'covered': '已覆盖', 'partial': '部分', 'missing': '缺失'}[i['status']]}"
            for i in result["items"])
    else:
        text = json.dumps(result, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"

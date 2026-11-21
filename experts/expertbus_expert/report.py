"""The annual report as data: page text, numbers per page, year-column table rows, metrics.

Built from ``pages.json`` (see experts/data/build_index.py). Everything here is
deterministic; the experts' tools and the checkers sit on top of it.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Iterable

from .numbers import Num, fmt_number, scan, to_yi

DATA_HOME = Path(os.environ.get("EXPERT_BUS_DATA", Path.home() / ".cache/expert-bus/data"))
DEFAULT_INDEX = DATA_HOME / "icbc-2025/pages.json"

# Words a writer uses → the row label the report prints. Values are tried in order.
ALIASES: dict[str, list[str]] = {
    "营收": ["营业收入"], "收入": ["营业收入"], "总收入": ["营业收入"],
    "净利": ["净利润"], "利润": ["净利润"],
    "归母净利润": ["归属于母公司股东的净利润"], "母公司股东": ["归属于母公司股东的净利润"], "归属于母公司股东净利润": ["归属于母公司股东的净利润"],
    "归属于本行股东的净利润": ["归属于母公司股东的净利润"],
    "扣非净利润": ["扣除非经常性损益后归属于母公司股东的净利润"],
    "扣非归母净利润": ["扣除非经常性损益后归属于母公司股东的净利润"],
    "净息差": ["净利息收益率"], "nim": ["净利息收益率"], "净利差": ["净利息差"],
    "不良率": ["不良贷款率"], "npl": ["不良贷款率"], "不良贷款余额": ["不良贷款"], "不良": ["不良贷款率"],
    "拨备率": ["贷款拨备率"], "拨贷比": ["贷款拨备率"],
    "roa": ["平均总资产回报率"], "总资产回报率": ["平均总资产回报率"], "资产回报率": ["平均总资产回报率"],
    "roe": ["加权平均净资产收益率"], "净资产收益率": ["加权平均净资产收益率"],
    "核心一级资本充足率": ["核心一级资本充足率"], "cet1": ["核心一级资本充足率"],
    "总资本充足率": ["资本充足率"], "资本充足率": ["资本充足率"],
    "总资产": ["资产总额"], "总负债": ["负债总额"], "资产规模": ["资产总额"],
    "贷款总额": ["客户贷款及垫款总额"], "客户贷款及垫款": ["客户贷款及垫款总额"], "各项贷款": ["客户贷款及垫款总额"], "贷款": ["客户贷款及垫款总额"],
    "客户贷款": ["客户贷款及垫款总额"], "存款": ["客户存款"], "存款总额": ["客户存款"], "各项存款": ["客户存款"],
    "中间业务收入": ["手续费及佣金净收入"], "手续费净收入": ["手续费及佣金净收入"], "手续费收入": ["手续费及佣金净收入"],
    "非息收入": ["非利息收入"], "利息收入净额": ["利息净收入"],
    "管理费": ["业务及管理费"], "成本收入比率": ["成本收入比"],
    "信用减值": ["信用减值损失"], "减值损失": ["资产减值损失"],
    "eps": ["基本每股收益"], "每股收益": ["基本每股收益"], "bvps": ["每股净资产"],
    "rwa": ["风险加权资产"], "风险加权资产总额": ["风险加权资产"],
    "核心一级资本": ["核心一级资本净额"], "一级资本": ["一级资本净额"], "总资本": ["总资本净额"],
    "生息资产": ["总生息资产"], "平均生息资产": ["总生息资产"],
    "公司贷款": ["公司类贷款"], "对公贷款": ["公司类贷款"], "零售贷款": ["个人贷款"],
    "股东权益": ["归属于母公司股东的权益"], "净资产": ["归属于母公司股东的权益"],
    "经营现金流": ["经营活动产生的现金流量净额"],
}
NOISE = re.compile(r"中国工商银行|工商银行|工行|icbc|本行|本集团|集团|(19|20)\d{2}\s*年?(度|末)?|全年|年末|年度|的值|数据|指标|"
                   r"[（(][^）)]*[）)]|\s")
LABEL_PREFIX = re.compile(r"^(其中|减|加|合计|小计|归属于)[:：]\s*")
YEAR_TOKEN = re.compile(r"(?:19|20)\d{2}")
UNIT_HINTS = (("人民币百万元", "百万元"), ("百万元", "百万元"), ("人民币千元", "千元"), ("人民币亿元", "亿元"),
              ("人民币元", "元"), ("（%）", "%"), ("(%)", "%"))


def norm_label(label: str) -> str:
    label = re.sub(r"（\d{1,2}）|\(\d{1,2}\)|\s", "", label)
    label = LABEL_PREFIX.sub("", label)
    return label.strip("：:、，,-—–")


@dataclass
class Row:
    """One line of a year-column table on a page: label + numbers (+ the column each belongs to)."""
    page: int
    label: str
    numbers: list[Num]
    unit: str | None
    columns: dict[str, Num] = field(default_factory=dict)   # "2025" / "2025Q4" / "增减额" / "增长率(%)" → number
    header: str = ""


@dataclass
class Token:
    """A number printed on a page, with what it is about."""
    page: int
    num: Num
    unit: str | None          # explicit unit, else the table unit, else None
    label: str                # row label (tables) or the words just before it (prose)
    column: str = ""          # year / quarter / other header of a table column
    in_table: bool = False
    row: Row | None = None


class ReportIndex:
    def __init__(self, data: dict[str, Any]) -> None:
        self.source = data.get("source", {})
        self.pages: dict[int, str] = {int(k): v["text"] for k, v in data["pages"].items()}
        self.labels: dict[int, str] = {int(k): v.get("label", "") for k, v in data["pages"].items()}
        self.period = str(self.source.get("period", "2025"))
        self._tokens: dict[int, list[Token]] = {}
        self._rows: dict[int, list[Row]] = {}
        self._state: dict[int, dict[str, Any]] = {}

    # ---- loading -------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None = None) -> "ReportIndex":
        p = Path(path) if path else DEFAULT_INDEX
        if not p.exists():
            raise FileNotFoundError(f"{p} missing; run experts/data/build_index.py first")
        return cls(json.loads(p.read_text(encoding="utf-8")))

    @classmethod
    def from_pages(cls, pages: dict[int, str], period: str = "2025", company: str = "示例银行") -> "ReportIndex":
        return cls({"source": {"period": period, "company": company, "short": company, "pages": len(pages)},
                    "pages": {str(k): {"text": v, "label": ""} for k, v in pages.items()}})

    def warm(self) -> None:
        for p in self.pages:
            self.rows(p)
            self.tokens(p)
        _ = self.metric_labels

    @property
    def page_count(self) -> int:
        return max(self.pages) if self.pages else 0

    # ---- page structure -------------------------------------------------
    def rows(self, page: int) -> list[Row]:
        """Table rows of a page. A table that runs over a page break keeps the previous page's header."""
        if page not in self._rows:
            state: dict[str, Any] = {}
            for p in sorted(self.pages):
                if p > page:
                    break
                if p in self._rows:
                    state = self._state.get(p, {})
                    continue
                self._rows[p], state = parse_rows(p, self.pages[p], state)
                self._state[p] = state
        return self._rows.get(page, [])

    def tokens(self, page: int) -> list[Token]:
        if page in self._tokens:
            return self._tokens[page]
        text = self.pages.get(page, "")
        rows = self.rows(page)
        by_pos: dict[int, tuple[Row, str]] = {}
        line_starts = _line_starts(text)
        for row in rows:
            for col, n in row.columns.items():
                by_pos[n.extra["abs"]] = (row, col)
            for n in row.numbers:
                by_pos.setdefault(n.extra["abs"], (row, ""))
        units = page_units(text)
        out: list[Token] = []
        for n in scan(text):
            if n.kind in ("year", "date"):
                continue
            hit = by_pos.get(n.start)
            if hit:
                row, col = hit
                unit = n.unit or (column_unit(col, row.unit) if col else None)
                out.append(Token(page, n, unit, norm_label(row.label), col, True, row))
            else:
                line = _line_of(line_starts, n.start)
                label = prose_label(text, n.start)
                out.append(Token(page, n, n.unit or (units[0] if units and _looks_tabular(text, line) else None),
                                 label, "", False))
        self._tokens[page] = out
        return out

    # ---- tools ---------------------------------------------------------
    def get_page(self, page: int, max_chars: int = 3500) -> dict[str, Any]:
        if page not in self.pages:
            return {"page": page, "error": f"页码超出范围（1–{self.page_count}）"}
        text = self.pages[page]
        out = {"page": page, "printed_page": self.labels.get(page, ""), "text": text[:max_chars]}
        if len(text) > max_chars:
            out["truncated"] = True
        return out

    def search(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        terms = [t for t in re.split(r"[\s,，、;；。/|]+", query) if t]
        terms = [NOISE.sub("", t) or t for t in terms]
        scored = []
        for page, text in self.pages.items():
            flat = re.sub(r"\s", "", text)
            score = 0.0
            first = -1
            for t in terms:
                c = flat.count(t)
                if c:
                    score += 3 * min(c, 5) + len(t) / 2
                    pos = flat.find(t)
                    first = pos if first < 0 else min(first, pos)
                elif len(t) >= 4:
                    grams = {t[i:i + 2] for i in range(len(t) - 1)}
                    hit = sum(1 for g in grams if g in flat)
                    score += 2 * hit / len(grams) if hit / len(grams) >= 0.5 else 0
            if score > 0:
                scored.append((score, page, first))
        scored.sort(key=lambda x: (-x[0], x[1]))
        out = []
        for score, page, first in scored[:top_k]:
            flat = re.sub(r"\s", "", self.pages[page])
            a = max(0, first - 40) if first >= 0 else 0
            out.append({"page": page, "printed_page": self.labels.get(page, ""), "score": round(score, 1),
                        "snippet": flat[a:a + 160]})
        return out

    @cached_property
    def summary_pages(self) -> set[int]:
        """Pages of the headline tables (财务概要): early pages that carry year-column rows."""
        early = sorted({r.page for r in self.metric_rows if r.page <= 30})
        return set(early[:4])

    @cached_property
    def metric_rows(self) -> list[Row]:
        """Rows that map numbers to years, in page order (财务概要 comes first)."""
        out = []
        for page in sorted(self.pages):
            for row in self.rows(page):
                if any(YEAR_TOKEN.fullmatch(c[:4]) for c in row.columns):
                    out.append(row)
        return out

    @cached_property
    def metric_labels(self) -> set[str]:
        labels = {norm_label(r.label) for r in self.metric_rows}
        labels |= {v for vs in ALIASES.values() for v in vs}
        return {x for x in labels if 2 <= len(x) <= 30}

    def resolve(self, name: str) -> list[str]:
        """Candidate row labels for a name a person or a model wrote."""
        raw = name.strip()
        key = NOISE.sub("", raw).lower()
        cands: list[str] = []
        if key in ALIASES:
            cands += ALIASES[key]
        cands.append(NOISE.sub("", raw))
        return [c for i, c in enumerate(cands) if c and c not in cands[:i]]

    def find_rows(self, name: str) -> list[Row]:
        cands = self.resolve(name)
        for cand in cands:
            exact = [r for r in self.metric_rows if norm_label(r.label) == cand]
            if exact:
                return exact
        for cand in cands:
            loose = [r for r in self.metric_rows if cand in norm_label(r.label) and len(norm_label(r.label)) <= len(cand) + 4]
            if loose:
                loose.sort(key=lambda r: (len(norm_label(r.label)) - len(cand), r.page))
                return loose
        return []

    def metric(self, name: str, year: str | int, pages: set[int] | None = None) -> tuple[Row, Num] | None:
        """First row (in page order) for ``name`` that has a ``year`` column, optionally only on ``pages``."""
        col = str(year)
        for row in self.find_rows(name):
            if col in row.columns and (pages is None or row.page in pages):
                return row, row.columns[col]
        return None

    def query_metrics(self, names: Iterable[str], years: Iterable[int | str] | None = None) -> dict[str, Any]:
        years = [str(y) for y in (years or [self.period, str(int(self.period) - 1)])]
        rows_out: list[dict[str, Any]] = []
        missing: list[str] = []
        for name in names:
            found = False
            for y in years:
                hit = self.metric(name, y)
                if not hit:
                    continue
                row, n = hit
                unit = column_unit(y, row.unit)
                rows_out.append(metric_record(name, row, y, n, unit))
                found = True
            if not found:
                missing.append(name)
        return {"rows": rows_out, "missing": missing,
                "note": "page 为 PDF 页序；金额原表单位人民币百万元，display 已换算为亿元"}


def metric_record(name: str, row: Row, year: str, n: Num, unit: str | None) -> dict[str, Any]:
    rec: dict[str, Any] = {"name": name, "label": norm_label(row.label), "year": year, "value": n.value,
                           "text": n.raw, "unit": unit_text(unit), "page": row.page}
    if unit == "百万元":
        rec["display"] = to_yi(n.value)
    elif unit == "%":
        rec["display"] = f"{fmt_number(n.value, n.decimals)}%"
    elif unit:
        rec["display"] = f"{fmt_number(n.value, n.decimals)}{unit}"
    return rec


def unit_text(unit: str | None) -> str:
    return {"百万元": "人民币百万元", "元": "人民币元", "千元": "人民币千元", "亿元": "人民币亿元"}.get(unit or "", unit or "")


def column_unit(column: str, table_unit: str | None) -> str | None:
    if "%" in column or "率" in column:
        return "%"
    return table_unit


# ---- page parsing ------------------------------------------------------
def _line_starts(text: str) -> list[int]:
    starts = [0]
    for i, ch in enumerate(text):
        if ch == "\n":
            starts.append(i + 1)
    return starts


def _line_of(starts: list[int], pos: int) -> int:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= pos:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _looks_tabular(text: str, line_no: int) -> bool:
    lines = text.splitlines()
    if line_no >= len(lines):
        return False
    nums = [n for n in scan(lines[line_no]) if n.kind not in ("year", "date")]
    return len(nums) >= 2 and not re.search(r"[，。；]", lines[line_no])


def page_units(text: str) -> list[str]:
    found = []
    for hint, unit in UNIT_HINTS:
        if hint in text and unit not in found:
            found.append(unit)
    return found


def prose_label(text: str, pos: int, width: int = 24) -> str:
    """The words right before a number in running text, cut at the previous clause boundary."""
    window = text[max(0, pos - width):pos]
    window = re.split(r"[，,；;。：:\n]", window)[-1]
    return re.sub(r"\s", "", window)


def header_columns(line: str, prev_year: str | None) -> list[str] | None:
    """Column keys of a table header line, or None if the line is not a header."""
    s = line.strip()
    s = re.sub(r"(19|20)(\d{2})\s*年(?:\s*(?:12\s*月\s*31\s*日|末|度|上半年))?", r"\1\2", s)
    s = re.sub(r"^(项目|指标|人民币百万元[^ ]*|单位[:：]\S*)\s+", "", s)
    toks = s.split()
    if len(toks) < 2:
        return None
    years = [t for t in toks if YEAR_TOKEN.fullmatch(t)]
    quarters = [t for t in toks if re.fullmatch(r"[一二三四]季度", t)]
    if len(years) >= 2 and len(years) >= len(toks) - 3:
        others = [t for t in toks if not YEAR_TOKEN.fullmatch(t)]
        if all(re.fullmatch(r"(增减额|增减|增长率\(%\)|增长率（%）|增减\(%\)|增减（%）|变动|变动\(%\)|增幅\(%\)|比上年末增减)", o)
               for o in others):
            return toks
    if len(quarters) == 4 and len(toks) == 4 and prev_year:
        return [f"{prev_year}Q{'一二三四'.index(q[0]) + 1}" for q in toks]
    return None


RATE_LABEL = re.compile(r"(率|比率|收入比|息差|利息差|回报率|收益率|占比|%|％)$")
FOOTNOTE_TAIL = re.compile(r"（\d{1,2}）|\(\d{1,2}\)")


def row_unit(label: str, table_unit: str | None) -> str | None:
    if table_unit == "百万元" and RATE_LABEL.search(norm_label(label)):
        return "%"
    return table_unit


def parse_rows(page: int, text: str, carry: dict[str, Any] | None = None) -> tuple[list[Row], dict[str, Any]]:
    """Rows of year-column tables: a header such as "2025 2024 2023" or "项目 2025 年 2024 年 增减额 增长率(%)",
    then lines "label n1 n2 ...". Labels wrapped onto two lines and footnote markers on their own line are joined.

    ``carry`` is the table state left at the end of the previous page (a table continued over a page
    break has no header of its own); the state at the end of this page is returned with the rows."""
    rows: list[Row] = []
    lines = text.splitlines()
    starts = _line_starts(text)
    carry = carry or {}
    columns: list[str] | None = carry.get("columns")
    unit: str | None = carry.get("unit")
    last_year: str | None = None
    pending_label = ""
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        nums = [n for n in scan(line) if n.kind not in ("year", "date")]
        if not nums or "人民币百万元" in stripped:
            for hint, u in UNIT_HINTS:
                if hint in stripped and (u != "%" or (stripped.endswith(hint) and " " not in stripped)):
                    unit = u
                    break
        if re.fullmatch(r"(19|20)\d{2}(\s*年)?", stripped):
            last_year = stripped[:4]
            continue
        cols = header_columns(stripped, last_year)
        if cols:
            columns = cols
            pending_label = ""
            continue
        if not nums:
            # A label-only line: a label wrapped onto the next line, or a caption.
            if columns and len(stripped) <= 40 and not re.search(r"[。；，]", stripped):
                pending_label = stripped
            elif len(stripped) > 40 or re.search(r"[。；]", stripped):
                pending_label = ""
                if len(stripped) > 20 and re.search(r"[。；，]", stripped):
                    columns = None  # running text resumed: the table has ended
            continue
        first = nums[0]
        label = FOOTNOTE_TAIL.sub("", line[:first.start]).strip()
        label = re.sub(r"\s*[(（]$", "", label)
        if not label and pending_label:
            label = pending_label
        elif label and len(pending_label) >= 8 and len(label) <= 8 and not re.search(r"[（(%）)：:]", pending_label):
            label = pending_label + label
        pending_label = ""
        if not label or len(label) > 40 or re.search(r"[，。；]", stripped):
            if len(stripped) > 20 and re.search(r"[，。；]", stripped):
                columns = None  # running text resumed: the table has ended
            continue  # running text, not a table row
        for n in nums:
            n.extra["abs"] = starts[i] + n.start
        row = Row(page=page, label=label, numbers=nums, unit=row_unit(label, unit))
        if columns:
            row.header = " ".join(columns)
            if len(nums) == len(columns):
                row.columns = dict(zip(columns, nums))
            else:
                year_cols = [c for c in columns if YEAR_TOKEN.fullmatch(c[:4])]
                if year_cols and len(year_cols) == len(columns) and len(nums) % len(year_cols) == 0 \
                        and len(nums) // len(year_cols) <= 4:
                    step = len(nums) // len(year_cols)
                    row.columns = {c: nums[k * step] for k, c in enumerate(year_cols)}
        rows.append(row)
    return rows, {"columns": columns, "unit": unit}


__all__ = ["ReportIndex", "Row", "Token", "ALIASES", "norm_label"]

"""Deterministic checks of a draft against the report (no model).

check_numbers  N1 金额与单位一致   N2 比率可由原值复算   N3 同比方向与数值一致   N4 合计等于分项之和
               N5 口径与报告期一致  N6 无材料外数字       N7 小数位与原文一致
check_citations C1 引用的页确实含该数字/原句   C2 数值归属的主体与原文一致
check_disclosure  mandatory disclosure items covered or missing

A number is "found" when a number printed on one of its cited pages equals it
within the draft's own rounding (half a unit of its last decimal), after unit
conversion (838,270 人民币百万元 = 8,382.70 亿元). Citations look like 〔p.14〕
and apply to the numbers before them in the same sentence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .numbers import (BANKS, MONEY, QUARTER, REL_YEAR, YEAR_WORD, Num, citations,
                      decimals_after_conversion, kind_of, norm_unit, scan)
from .report import ALIASES, ReportIndex, Token, norm_label, page_units

RULES_N = {"N1": "金额与单位一致", "N2": "比率可由原值复算", "N3": "同比方向与数值一致", "N4": "合计等于分项之和",
           "N5": "口径与报告期一致", "N6": "无材料外数字", "N7": "小数位与原文一致"}
RULES_C = {"C1": "引用的页确实含该数字/原句", "C2": "数值归属的主体与原文一致"}

UP = ("增长", "增加", "上升", "提高", "上涨", "扩大", "回升", "提升", "多增")
DOWN = ("下降", "减少", "降低", "下滑", "回落", "收窄", "缩小", "少增", "下跌")
TO_VERBS = ("增至", "升至", "提升至", "上升至", "提高至", "降至", "减至", "下降至", "降低至", "达到", "达")
CHANGE_BEFORE = re.compile(r"(同比|比上年末?|较上年末?|较年初|比年初)?(分别)?(" + "|".join(UP + DOWN) + r")(了)?(约)?$")
SHARE_BEFORE = re.compile(r"占(?P<den>[一-鿿A-Za-z及和与、]{0,24}?)(的)?(比重|比例|比)?"
                          r"(为|达|约|" + "|".join(TO_VERBS) + r")?$")
TOTAL_BEFORE = re.compile(r"(合计|共计|总计|合共|总额)(为|达|约)?(人民币)?$")
FORMULAS = {
    "成本收入比": ("业务及管理费", "营业收入"),
    "不良贷款率": ("不良贷款", "客户贷款及垫款总额"),
    "拨备覆盖率": ("贷款减值准备", "不良贷款"),
    "贷款拨备率": ("贷款减值准备", "客户贷款及垫款总额"),
    "资本充足率": ("总资本净额", "风险加权资产"),
    "一级资本充足率": ("一级资本净额", "风险加权资产"),
    "核心一级资本充足率": ("核心一级资本净额", "风险加权资产"),
    "净利息收益率": ("利息净收入", "总生息资产"),
    "手续费及佣金净收入比营业收入": ("手续费及佣金净收入", "营业收入"),
    "风险加权资产占总资产比率": ("风险加权资产", "资产总额"),
}
IDENTITIES = {
    "营业收入": ("利息净收入", "非利息收入"),
    "客户贷款及垫款总额": ("公司类贷款", "个人贷款", "票据贴现"),
    "净利润": ("归属于母公司股东的净利润", "少数股东"),
    "资产减值损失": ("信用减值损失", "其他资产减值损失"),
    "客户存款": ("公司存款", "个人存款", "其他存款", "应计利息"),
}
GENERIC_LABELS = {"合计", "小计", "总计", "其他", "正常", "关注", "次级", "可疑", "损失", "资产", "负债", "项目", "金额",
                  "占比", "增长", "下降", "其中", "境内", "境外"}
CHECKABLE = ("amount", "percent", "pp", "bp", "count", "times", "plain")
GENERIC_ALIASES = {"贷款", "存款", "收入", "利润", "不良", "净利"}   # too generic to name a metric inside a phrase
PAIR_PATTERN = re.compile(r"(?:(?:由|从)\s*(?P<a1>[\d,.]+\s*(?:%|亿元|万亿元)?)[^，。；\d]{0,6}?至\s*(?P<b1>[\d,.]+)"
                          r"|(?P<a2>[\d,.]+\s*(?:%|亿元|万亿元)?)\s*(?:→|->|—>|➝)\s*(?P<b2>[\d,.]+))")


@dataclass
class Mention:
    num: Num
    sentence: int
    pages: list[int]
    year: str
    term: str | None = None          # metric words in the draft, canonical
    role: str = "level"              # level | growth | change | share | total
    direction: str | None = None     # up | down
    denominator: str | None = None   # for share
    table_label: str = ""
    found: list[Token] = field(default_factory=list)
    derived: bool = False
    paired: "Mention | None" = None   # the level number a growth/change refers to, same sentence
    notes: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.num.raw


class Checker:
    def __init__(self, index: ReportIndex) -> None:
        self.index = index
        self.period = index.period
        terms = {t for t in index.metric_labels if len(t) >= 3 and t not in GENERIC_LABELS}
        terms |= {k for k in ALIASES if not k.isascii() and len(k) >= 2 and k not in GENERIC_ALIASES}
        terms |= {k for k in FORMULAS} | {x for v in IDENTITIES.values() for x in v} | set(IDENTITIES)
        self.terms = sorted(terms, key=len, reverse=True)
        self._first = {}
        for t in self.terms:
            self._first.setdefault(t[0], []).append(t)

    # ---- metric words ------------------------------------------------------
    def canonical(self, term: str | None) -> str | None:
        if not term:
            return None
        key = term.lower()
        if key in ALIASES:
            return ALIASES[key][0]
        return norm_label(term)

    def find_terms(self, text: str) -> list[tuple[int, int, str]]:
        """Longest-match metric terms in ``text`` as (start, end, canonical)."""
        out, i, flat = [], 0, text
        while i < len(flat):
            hit = None
            for t in self._first.get(flat[i], ()):
                if flat.startswith(t, i):
                    hit = t
                    break
            if hit:
                out.append((i, i + len(hit), self.canonical(hit)))
                i += len(hit)
            else:
                i += 1
        return out

    def last_term(self, text: str) -> str | None:
        found = self.find_terms(re.sub(r"\s", "", text))
        return found[-1][2] if found else None

    # ---- reading the draft ----------------------------------------------------
    def mentions(self, text: str) -> tuple[list[Mention], list[dict[str, Any]]]:
        """Numbers of the draft with cited pages, period, metric and role; plus markdown table blocks."""
        tables = markdown_tables(text)
        table_spans = [(t["start"], t["end"]) for t in tables]
        cites = citations(text)
        sentences = sentence_spans(text)
        out: list[Mention] = []
        for t in tables:
            out.extend(self.table_mentions(t, text, cites))
        for n in scan(text):
            if n.kind not in CHECKABLE or any(a <= n.start < b for a, b in table_spans):
                continue
            s_idx, s_start, s_end = next(((i, a, b) for i, (a, b) in enumerate(sentences) if a <= n.start < b),
                                         (len(sentences), 0, len(text)))
            pages = pages_for(n.start, n.end, cites, s_start, s_end)
            before_sentence = text[s_start:n.start]
            clause_start = max(before_sentence.rfind(c) for c in "，,；;：:、") + 1
            clause = before_sentence[clause_start:]
            m = Mention(num=n, sentence=s_idx, pages=pages, year=self.period)
            self.classify(m, clause, before_sentence)
            prev = out[-1] if out and out[-1].sentence == s_idx else None
            if prev and m.direction is None and m.role in ("level", "change") and prev.num.kind == n.kind and prev.role in ("growth", "change") \
                    and re.fullmatch(r"\s*[和、及与,，]?\s*", text[prev.num.end:n.start]):
                m.role, m.direction = prev.role, prev.direction  # "下降 8 个基点和 14 个基点"
            out.append(m)
        out.sort(key=lambda m: m.num.start)
        for m in out:
            if m.role in ("growth", "change") and m.sentence >= 0:
                kinds = ("percent",) if m.num.kind in ("pp", "bp") else ("amount", "count", "plain")
                cands = [x for x in out if x.sentence == m.sentence and x.num.start < m.num.start
                         and x.role in ("level", "total", "share") and x.num.kind in kinds]
                prev_year = str(int(m.year[:4]) - 1) + m.year[4:] if m.year[:4].isdigit() else ""
                same = [x for x in cands if x.year == m.year]
                older = [x for x in cands if x.year == prev_year]
                if same and older and older[-1].term == same[-1].term \
                        and same[-1].num.start < older[-1].num.start:
                    m.notes["pair"] = (same[-1], older[-1])   # "31.0%，较2024年的31.3%下降0.3个百分点"
                m.paired = (same or cands or [None])[-1]
        self.assign_respectively(text, out, sentences)
        self.assign_from_to(text, out)
        return out, tables

    def classify(self, m: Mention, clause: str, sentence_before: str) -> None:
        flat_clause = re.sub(r"\s", "", clause)
        tail = flat_clause[-14:]
        n = m.num
        if n.kind in ("pp", "bp"):
            m.role = "change"
        if CHANGE_BEFORE.search(tail):
            verb = CHANGE_BEFORE.search(tail).group(3)
            m.direction = "up" if verb in UP else "down"
            m.role = "growth" if n.kind == "percent" else "change"
        elif n.value < 0 and n.kind == "percent" and re.search(r"(增长|变动|增幅)(率)?(为)?$", tail):
            m.role, m.direction = "growth", "down"
        share = SHARE_BEFORE.search(flat_clause)
        if m.role == "level" and n.kind == "percent" and share:
            m.role = "share"
            m.denominator = self.last_term(share.group("den")) if share.group("den") else None
            numerator_text = flat_clause[:share.start()] or re.sub(r"\s", "", sentence_before)[:-len(flat_clause) or None]
            m.term = self.last_term(numerator_text)
        if m.role in ("growth", "change") and m.direction is None:
            if n.value < 0:
                m.direction = "down"          # "同比-0.3个百分点"
            elif re.search(r"(同比|较上年|比上年|较年初|比年初)?[+＋]$", tail) or \
                    re.search(r"(同比|较上年|比上年|较年初|比年初)$", tail):
                m.direction = "up"
        if TOTAL_BEFORE.search(flat_clause[-8:]):
            m.role = "total" if m.role == "level" else m.role
        if m.term is None:
            m.term = self.last_term(flat_clause)
            if m.term is None:
                m.term = self.last_term(sentence_before[-80:])
                m.notes["term_from_sentence"] = True
        m.year = self.year_of(flat_clause, re.sub(r"\s", "", sentence_before), m.role)
        if m.role == "level" and re.search(r"(由|从)(人民币)?$", flat_clause):
            m.year = str(int(m.year[:4]) - 1) + m.year[4:]  # "由 9.42 亿元降至 3.24 亿元": the from-value is last year

    def year_of(self, clause: str, sentence: str, role: str) -> str:
        """Period of a number: an explicit year or 上年 in its clause, else the last explicit year earlier
        in the sentence, else the report period."""
        def scan_year_explicit(s: str) -> str | None:
            found = None
            for ym in YEAR_WORD.finditer(s):
                if role in ("growth", "change") and re.search(r"(较|比|相比|相较|对比)(于)?$", s[:ym.start()]):
                    continue  # "较2024年…下降": the comparison base, not the period of the change
                found = ym.group("y")
                q = QUARTER.search(ym.group("rest") or "")
                if q:
                    found += "Q" + str("一二三四1234".index(q.group("q")) % 4 + 1)
            return found

        def scan_year(s: str) -> str | None:
            best: tuple[int, str] | None = None
            for ym in YEAR_WORD.finditer(s):
                if role in ("growth", "change") and re.search(r"(较|比|相比|相较|对比)(于)?$", s[:ym.start()]):
                    continue
                rest = ym.group("rest") or ""
                key = ym.group("y")
                q = QUARTER.search(rest)
                if q:
                    key += "Q" + str("一二三四1234".index(q.group("q")) % 4 + 1)
                best = (ym.start(), key)
            if role in ("level", "total", "share"):
                for rm in REL_YEAR.finditer(s):
                    if rm.group(0) in ("年初",):
                        continue
                    if best is None or rm.start() > best[0]:
                        best = (rm.start(), str(int(self.period) - 1))
            q = None
            for q in QUARTER.finditer(s):
                pass
            if q and best and "Q" not in best[1] and q.start() > best[0]:
                best = (q.start(), best[1][:4] + "Q" + str("一二三四1234".index(q.group("q")) % 4 + 1))
            elif q and not best:
                best = (q.start(), self.period + "Q" + str("一二三四1234".index(q.group("q")) % 4 + 1))
            return best[1] if best else None
        return scan_year(clause) or scan_year_explicit(sentence) or self.period

    def assign_from_to(self, text: str, mentions: list[Mention]) -> None:
        """"由 1.34% 降至 1.31%" / "（14.10%→13.57%）": the first value is last year's, and a change written
        right next to the pair (before or after it) is recomputed from the pair itself."""
        at = {m.num.start: m for m in mentions}
        for pm in PAIR_PATTERN.finditer(text):
            ga, gb = ("a1", "b1") if pm.group("a1") else ("a2", "b2")
            a, b = at.get(pm.start(ga)), at.get(pm.start(gb))
            if not a or not b:
                continue
            if b.num.unit is None and a.num.unit:
                b.num.unit, b.num.kind = a.num.unit, a.num.kind
            for x in (a, b):
                x.role, x.direction = "level", None
            a.year = str(int(b.year[:4]) - 1) + b.year[4:]
            for m in mentions:
                if m.role in ("growth", "change") and m.sentence == b.sentence and (
                        0 <= pm.start() - m.num.end <= 3 or 0 <= m.num.start - pm.end() <= 12):
                    m.notes["pair"] = (b, a)
                    m.paired = b

    def assign_respectively(self, text: str, mentions: list[Mention], sentences: list[tuple[int, int]]) -> None:
        """"A和B分别为 x和y" → x belongs to A, y to B."""
        for s_idx, (a, b) in enumerate(sentences):
            sent = text[a:b]
            pos = sent.find("分别")
            if pos < 0:
                continue
            head = re.split(r"[，,：:；;]", sent[:pos])[-1]   # the subjects sit in the clause before 分别
            terms = [t for _, _, t in self.find_terms(re.sub(r"\s", "", head))]
            if len(terms) < 2:
                continue
            groups: dict[tuple[str, str], list[Mention]] = {}
            for m in mentions:
                if m.sentence == s_idx and m.num.start >= a + pos:
                    groups.setdefault((m.role, m.num.kind), []).append(m)
            for group in groups.values():
                if len(group) == len(terms):
                    for m, t in zip(sorted(group, key=lambda x: x.num.start), terms):
                        m.term = t
        for s_idx, (a, b) in enumerate(sentences):
            pos = text.find("分别", a, b)
            while pos >= 0:
                after = [m for m in mentions if m.sentence == s_idx and m.num.start > pos
                         and m.role == "change" and m.num.kind in ("bp", "pp")]
                before = [m for m in mentions if m.sentence == s_idx and m.num.start < pos
                          and m.role in ("level", "share") and m.num.kind == "percent"]
                nxt = text.find("分别", pos + 2, b)
                after = [m for m in after if nxt < 0 or m.num.start < nxt]
                if after and len(before) >= len(after):
                    for lv, ch in zip(before[-len(after):], after):
                        ch.paired = lv
                pos = nxt

    def table_mentions(self, table: dict[str, Any], text: str, cites: list) -> list[Mention]:
        out: list[Mention] = []
        header = table["header"]
        col_year = [ym.group("y") if (ym := YEAR_WORD.search(h)) else (re.search(r"(?:19|20)\d{2}", h) or [None])[0]
                    for h in header]
        col_unit = [unit_in(h) for h in header]
        table_pages = [p for (s, e, ps) in cites if table["caption_start"] <= s < table["start"]
                       or table["end"] <= s < table["after_end"] for p in ps]
        for r_i, row in enumerate(table["rows"]):
            label = re.sub(r"[（(][^）)]*[）)]", "", row["cells"][0]).strip()
            row_unit = unit_in(row["cells"][0])
            row_pages = [p for (s, e, ps) in cites if row["start"] <= s < row["end"] for p in ps] or table_pages
            term = self.last_term(label) if label else None
            for c_i, cell in enumerate(row["cells"][1:], start=1):
                if re.search(r"[pP]\.\s?\d|〔|页", header[c_i] if c_i < len(header) else ""):
                    continue
                for n in scan(cell):
                    if n.kind in ("year", "date"):
                        continue
                    unit = n.unit or row_unit or (col_unit[c_i] if c_i < len(col_unit) else None) or table.get("unit")
                    n2 = Num(value=n.value, raw=n.raw + ("" if n.unit or not unit else unit), decimals=n.decimals,
                             unit=unit, start=row["cell_starts"][c_i] + n.start, end=row["cell_starts"][c_i] + n.end,
                             kind=kind_of(unit), approx=n.approx)
                    year = (col_year[c_i] if c_i < len(col_year) and col_year[c_i] else None) or self.period
                    head = header[c_i] if c_i < len(header) else ""
                    m = Mention(num=n2, sentence=-1 - r_i, pages=row_pages, year=year, term=term, table_label=label)
                    if re.search(r"增长|增幅|同比|变动|增减", head):
                        m.role = "growth" if n2.kind == "percent" else "change"
                        m.direction = "down" if n2.value < 0 else "up"
                        m.year = self.period
                    if re.fullmatch(r"(合计|总计|小计|总额)", label):
                        m.role = "total"
                    out.append(m)
        return out

    # ---- matching against pages ----------------------------------------------
    def match(self, m: Mention, tok: Token, page_money_units: list[str]) -> str | None:
        n, t = m.num, tok.num
        tol = n.tolerance()
        if n.kind == "amount":
            units = [tok.unit] if tok.unit in MONEY else ([u for u in page_money_units] if tok.unit is None else [])
            for u in units:
                if abs(n.base() - t.value * MONEY[u]) <= tol:
                    return "exact"
            if tok.unit in MONEY or tok.unit is None:
                if abs(n.value - t.value) <= 0.5 * 10 ** (-n.decimals) + 1e-9 and t.value >= 1:
                    return "unit"
            return None
        if n.kind == "percent":
            return "exact" if tok.unit in ("%", None) and abs(n.value - t.value) <= tol else None
        if n.kind == "pp":
            if tok.unit == "个百分点" and abs(n.value - t.value) <= tol:
                return "exact"
            if tok.unit == "个基点" and abs(n.value * 100 - t.value) <= tol * 100:
                return "exact"
            return None
        if n.kind == "bp":
            if tok.unit == "个基点" and abs(n.value - t.value) <= tol:
                return "exact"
            if tok.unit == "个百分点" and abs(n.value / 100 - t.value) <= tol / 100:
                return "exact"
            return None
        if n.kind in ("count", "times"):
            if tok.unit in (n.unit, None) and abs(n.base() - t.value * (1 if tok.unit is None else 1)) <= tol:
                return "exact"
            return None
        return "exact" if abs(n.value - t.value) <= tol else None

    def locate(self, m: Mention, pages: list[int]) -> tuple[list[Token], list[Token]]:
        exact, unit = [], []
        for p in pages:
            units = [u for u in page_units(self.index.pages.get(p, "")) if u in MONEY] or ["百万元"]
            for tok in self.index.tokens(p):
                r = self.match(m, tok, units)
                if r == "exact":
                    exact.append(tok)
                elif r == "unit":
                    unit.append(tok)
        return exact, unit

    def elsewhere(self, m: Mention, limit: int = 3) -> list[int]:
        if m.num.decimals == 0 and abs(m.num.value) < 100:
            return []  # too common to say where it comes from
        pages = []
        for p in sorted(self.index.pages):
            if p in m.pages:
                continue
            exact, _ = self.locate(m, [p])
            if exact:
                pages.append(p)
                if len(pages) > limit:
                    break
        return pages

    # ---- recomputation ----------------------------------------------------------
    def value(self, metric: str | None, year: str, pages: list[int] | None = None) -> tuple[float, str | None, int] | None:
        """(value in base units, unit, page) from the headline tables or the cited pages."""
        if not metric:
            return None
        hit = self.index.metric(metric, year, self.index.summary_pages | set(pages or []))
        if not hit:
            return None
        row, n = hit
        unit = "%" if row.unit == "%" else row.unit
        if row.unit in MONEY:
            return n.value * MONEY[row.unit], unit, row.page
        return n.value, unit, row.page

    def row_pair(self, p: Mention, pages: list[int]) -> tuple[float, float, str | None, int] | None:
        """(current, previous, unit, page) for a level number printed in a year-column table row.
        A row where the quoted number sits under the draft's year is preferred; otherwise the row's
        value for the draft's year is used (the quoted number then belongs to another year, see N5)."""
        exact, _ = self.locate(p, pages)
        candidates = []
        for tok in exact:
            row = tok.row
            if not row or not row.columns:
                continue
            cols = row.header.split()
            idx = next((i for i, x in enumerate(row.numbers) if x.extra.get("abs") == tok.num.start), None)
            if idx is None:
                continue
            if len(row.numbers) == len(cols):      # one number per header column
                own = cols[idx]
                col = p.year if p.year in cols else own
                prev_col = str(int(col[:4]) - 1) + col[4:] if col[:4].isdigit() else ""
                if prev_col not in cols:
                    continue
                cur, old = row.numbers[cols.index(col)], row.numbers[cols.index(prev_col)]
            else:                                  # groups of numbers under each year
                years = [c for c in cols if c[:4].isdigit()]
                if len(years) < 2 or len(years) != len(cols) or len(row.numbers) % len(years):
                    continue
                step = len(row.numbers) // len(years)
                own = years[idx // step]
                if p.year in years:
                    idx = years.index(p.year) * step + idx % step
                if idx // step + 1 >= len(years):
                    continue
                cur, old = row.numbers[idx], row.numbers[idx + step]
            unit = "%" if p.num.kind == "percent" else (tok.unit or row.unit)
            scale = MONEY.get(unit or "", 1.0)
            candidates.append((own != p.year, cur.value * scale, old.value * scale, unit, tok.page))
        if not candidates:
            return None
        candidates.sort(key=lambda c: c[0])
        return candidates[0][1:]

    def page_has(self, lo: float, hi: float, unit: str | None, pages: list[int]) -> int | None:
        """First page with a number in [lo, hi] (base units) of the given unit family."""
        for p in pages:
            money = [u for u in page_units(self.index.pages.get(p, "")) if u in MONEY] or ["百万元"]
            for tok in self.index.tokens(p):
                if unit in MONEY:
                    scales = [MONEY[tok.unit]] if tok.unit in MONEY else ([MONEY[u] for u in money] if tok.unit is None else [])
                elif unit == "%":
                    scales = [1.0] if tok.unit in ("%", None) else []
                else:
                    scales = [1.0] if tok.unit in (unit, None) else []
                if any(lo - 1e-9 <= tok.num.value * sc <= hi + 1e-9 for sc in scales):
                    return p
        return None

    def recompute(self, m: Mention) -> dict[str, Any] | None:
        """Recompute growth / change / share / formula ratios.

        Returns {status, detail, direction_ok?, pages} or None when there is nothing to recompute from.
        The level number a change refers to (same sentence) is preferred over the headline tables."""
        n = m.num
        year = m.year if m.year[:4].isdigit() else self.period
        prev = str(int(year[:4]) - 1) + year[4:]
        stated = (-1 if m.direction == "down" else 1) * abs(n.value)
        tol = 0.5 * 10 ** (-n.decimals) + 1e-6   # in the draft's own unit (%, 个基点, 亿元 …)
        pages = list(dict.fromkeys(m.pages + (m.paired.pages if m.paired else [])))
        if m.role in ("growth", "change"):
            pair = None
            if "pair" in m.notes:
                b, a = m.notes["pair"]
                unit = "%" if b.num.kind == "percent" else b.num.unit
                pair = (b.num.base(), a.num.base(), unit, (m.pages or b.pages or [0])[0])
            elif m.paired and pages:
                pair = self.row_pair(m.paired, pages)
                if pair is None:
                    prose = self.prose_pair(m, pages)
                    if prose:
                        return prose
            from_headline = False
            if pair is None and m.term and not m.notes.get("term_from_sentence"):
                from_headline = True
                cur, old = self.value(m.term, year, m.pages), self.value(m.term, prev, m.pages)
                # a paired level that differs from the headline value is a segment figure (e.g. 个人贷款不良率)
                segment = m.paired is not None and cur is not None and \
                    abs(m.paired.num.base() - cur[0]) > m.paired.num.tolerance()
                if cur and old and not segment:
                    pair = (cur[0], old[0], cur[1], cur[2])
            if pair is None:
                return None
            cur_v, old_v, unit, page = pair
            label = m.term or (m.paired.term if m.paired else "") or ""
            direction_ok = None if cur_v == old_v else (cur_v > old_v) == (m.direction != "down")
            if m.role == "growth":
                if unit == "%" or not old_v:
                    return None  # growth of a ratio is ambiguous (relative vs points)
                calc = (cur_v / old_v - 1) * 100
                ok = abs(abs(calc) - abs(stated)) <= tol
                return {"status": "pass" if ok else "fail", "direction_ok": direction_ok, "pages": [page],
                        "detail": f"{label} {prev}→{year} 复算 {calc:+.2f}%（p.{page}），正文 {stated:+.{n.decimals}f}%"}
            d = cur_v - old_v
            if n.kind == "bp" and unit == "%":
                calc, u = d * 100, "个基点"
            elif n.kind == "pp" and unit == "%":
                calc, u = d, "个百分点"
            elif n.kind == "amount" and unit in MONEY:
                calc, u = d / MONEY[n.unit], n.unit
            else:
                return None
            ok = abs(abs(calc) - abs(stated)) <= tol + (0.011 if n.kind == "pp" else 0)
            if not ok and n.kind == "amount" and (m.found or (from_headline and self.elsewhere(m))):
                return None  # printed as such in the report: a different quantity (e.g. 规模因素影响), not a yoy change
            return {"status": "pass" if ok else "fail", "direction_ok": direction_ok, "pages": [page],
                    "detail": f"{label} {prev}→{year} 变动复算 {calc:+,.2f}{u}（p.{page}），正文 {stated:+,.{n.decimals}f}{u}"}
        if m.role == "share" and m.term and m.denominator:
            num, den = self.value(m.term, year, m.pages), self.value(m.denominator, year, m.pages)
            if num and den and den[0]:
                r = num[0] / den[0] * 100
                ok = abs(r - n.value) <= tol + 0.02
                return {"status": "pass" if ok else "fail", "pages": [num[2], den[2]],
                        "detail": f"{m.term}/{m.denominator} 复算 {r:.2f}%，正文 {n.value:g}%"}
        if m.role == "level" and n.kind == "percent" and m.term in FORMULAS:
            a, b = FORMULAS[m.term]
            num, den = self.value(a, year, m.pages), self.value(b, year, m.pages)
            if num and den and den[0]:
                r = num[0] / den[0] * 100
                ok = abs(r - n.value) <= tol + 0.02
                return {"status": "pass" if ok else "fail", "pages": [num[2], den[2]],
                        "detail": f"{m.term} = {a}/{b} 复算 {r:.2f}%，正文 {n.value:g}%"}
        return None

    def prose_pair(self, m: Mention, pages: list[int]) -> dict[str, Any] | None:
        """A change next to a level printed in running text: the earlier value implied by the stated
        change must itself be printed on the cited pages (e.g. 1.58%，上升 43 个基点 → 1.15%)."""
        p, n = m.paired, m.num
        if p is None:
            return None
        cur = p.num.base()
        down = m.direction == "down"
        if m.role == "growth" and n.kind == "percent" and p.num.kind == "amount":
            g, gh = n.value / 100, 0.5 * 10 ** (-n.decimals) / 100
            options = []
            for d_ok, sign in ((True, -1 if down else 1), (False, 1 if down else -1)):
                lo, hi = sorted((cur / (1 + sign * g + gh), cur / (1 + sign * g - gh)))
                options.append((d_ok, lo, hi))
            unit = p.num.unit
        elif m.role == "change" and n.kind in ("bp", "pp") and p.num.kind == "percent":
            delta = n.value / 100 if n.kind == "bp" else n.value
            half = 0.5 * 10 ** (-p.num.decimals) + 1e-9
            options = [(d_ok, old - half, old + half) for d_ok, old in
                       ((True, cur + delta if down else cur - delta), (False, cur - delta if down else cur + delta))]
            unit = "%"
        elif m.role == "change" and n.kind == "amount" and p.num.kind == "amount":
            delta, half = n.base(), p.num.tolerance() + n.tolerance()
            options = [(d_ok, old - half, old + half) for d_ok, old in
                       ((True, cur + delta if down else cur - delta), (False, cur - delta if down else cur + delta))]
            unit = p.num.unit
        else:
            return None
        for d_ok, lo, hi in options:
            hit = self.page_has(lo, hi, unit, pages)
            if hit:
                return {"status": "pass", "direction_ok": d_ok, "pages": [hit],
                        "detail": f"按 p.{hit} 所载上年值可复算" + ("" if d_ok else "，但实际方向与正文相反")}
        return None

    # ---- the checks -------------------------------------------------------------
    def check_numbers(self, text: str) -> dict[str, Any]:
        mentions, tables = self.mentions(text)
        res = {k: Rule(k, v) for k, v in RULES_N.items()}
        for m in mentions:
            exact, unit_hits = self.locate(m, m.pages) if m.pages else ([], [])
            m.found = exact
            rc = self.recompute(m)
            # N2 recompute (a printed ratio that disagrees with the headline formula is usually a segment ratio)
            if rc and not (rc["status"] == "fail" and m.role == "level" and exact):
                res["N2"].add(m, rc["status"] == "pass", rc["detail"])
                m.derived = rc["status"] == "pass" and m.role in ("growth", "change", "share")
            # N3 direction
            if rc and m.direction and rc.get("direction_ok") is not None:
                said = "上升" if m.direction == "up" else "下降"
                res["N3"].add(m, rc["direction_ok"], f"{rc['detail']}；正文写「{said}」" if not rc["direction_ok"]
                              else rc["detail"])
            # N1 amount ↔ unit
            if m.num.kind == "amount":
                if exact:
                    res["N1"].add(m, True, "")
                elif unit_hits:
                    t = unit_hits[0]
                    res["N1"].add(m, False, f"p.{t.page} 原文为 {t.num.raw}（{t.unit or '人民币百万元'}），"
                                            f"单位与正文「{m.num.unit}」不符")
            elif m.num.kind == "plain" and m.table_label == "" and exact and any(t.unit in MONEY for t in exact):
                res["N1"].add(m, False, f"金额缺少单位（原文单位 {exact[0].unit}）")
            # N5 period
            if exact:
                cols = [t.column for t in exact]
                if all(c[:4].isdigit() for c in cols) and m.role in ("level", "total"):
                    ok = any(c == m.year or c.startswith(m.year) and "Q" not in m.year and len(c) == 4 for c in cols)
                    res["N5"].add(m, ok, "" if ok else f"p.{exact[0].page} 该数在「{exact[0].column}」列，正文口径为 {m.year}")
                else:
                    res["N5"].add(m, True, "")
            if m.year[:4].isdigit() and int(m.year[:4]) > int(self.period):
                res["N5"].add(m, False, f"正文期间 {m.year} 超出报告期 {self.period}")
            # N6 material
            if exact or m.derived:
                res["N6"].add(m, True, "")
            else:
                if not m.pages:
                    detail = "未标注引用页"
                else:
                    detail = f"引用页 p.{','.join(map(str, m.pages))} 中找不到该数"
                where = self.elsewhere(m)
                if where:
                    detail += f"；材料中出现在 p.{','.join(map(str, where[:3]))}"
                elif m.pages or not where:
                    detail += "；材料中未找到" if not where else ""
                if not (m.num.kind == "amount" and unit_hits):
                    res["N6"].add(m, False, detail)
                else:
                    res["N6"].add(m, True, "")
            # N7 decimals
            if exact and not m.num.approx:
                want = sorted({expected_decimals(t, m.num) for t in exact})
                ok = m.num.decimals in want
                res["N7"].add(m, ok, "" if ok else
                              f"原文 p.{exact[0].page}「{exact[0].num.raw}」，应保留 {want[0]} 位小数，正文 {m.num.decimals} 位")
        self.check_totals(text, mentions, tables, res["N4"])
        return report(res, mentions)

    def check_totals(self, text: str, mentions: list[Mention], tables: list[dict[str, Any]], rule: "Rule") -> None:
        # (a) a 合计 row in a markdown table
        for t_i, table in enumerate(tables):
            rows = [m for m in mentions if m.sentence < 0 and table["start"] <= m.num.start < table["end"]]
            totals = [m for m in rows if m.role == "total"]
            for tot in totals:
                same_col = [m for m in rows if m is not tot and m.role != "total" and m.year == tot.year
                            and m.num.kind == tot.num.kind and m.num.unit == tot.num.unit
                            and abs(_col(m, table) - _col(tot, table)) == 0 and not m.table_label.startswith("其中")]
                if len(same_col) >= 2:
                    s = sum(m.num.value for m in same_col)
                    tol = sum(m.num.tolerance(None) / max(MONEY.get(m.num.unit or "", 1), 1) for m in same_col) \
                        + tot.num.tolerance(None) / max(MONEY.get(tot.num.unit or "", 1), 1)
                    ok = abs(s - tot.num.value) <= tol
                    rule.add(tot, ok, f"分项之和 {s:,.{tot.num.decimals}f}，合计 {tot.num.raw}")
        # (b) "合计/共计 X" in prose with same-unit parts earlier in the sentence
        for tot in (m for m in mentions if m.role == "total" and m.sentence >= 0 and m.num.kind in ("amount", "count")):
            parts = [m for m in mentions if m.sentence == tot.sentence and m.num.start < tot.num.start
                     and m.role == "level" and m.num.unit == tot.num.unit]
            if len(parts) >= 2:
                s = sum(m.num.value for m in parts)
                tol = sum(m.num.tolerance() for m in parts) / max(MONEY.get(tot.num.unit or "", 1), 1) + 1e-9
                ok = abs(s - tot.num.value) <= tol + tot.num.tolerance() / max(MONEY.get(tot.num.unit or "", 1), 1)
                rule.add(tot, ok, f"分项之和 {s:,.{tot.num.decimals}f}，合计 {tot.num.raw}")
        # (c) known identities when one paragraph states the total and every part for the same year
        paragraphs = [(a.start(), a.end()) for a in re.finditer(r"[^\n]+", text)]
        levels = [m for m in mentions if m.role in ("level", "total") and m.num.kind == "amount" and m.term]
        for (pa, pb), (total, parts) in ((p, i) for p in paragraphs for i in IDENTITIES.items()):
            here = [m for m in levels if pa <= m.num.start < pb]
            for year in sorted({m.year for m in here}):
                tot = next((m for m in here if m.term == total and m.year == year), None)
                got = [next((m for m in here if m.term == p and m.year == year), None) for p in parts]
                if tot and all(got):
                    s = sum(m.num.base() for m in got)
                    tol = sum(m.num.tolerance() for m in got) + tot.num.tolerance()
                    ok = abs(s - tot.num.base()) <= tol
                    unit = tot.num.unit
                    rule.add(tot, ok, f"{total} = {' + '.join(parts)}：分项之和 {s / MONEY[unit]:,.{tot.num.decimals}f}{unit}，"
                                      f"正文 {tot.num.raw}")

    def check_citations(self, text: str) -> dict[str, Any]:
        mentions, _ = self.mentions(text)
        cites = citations(text)
        sentences = sentence_spans(text)
        res = {k: Rule(k, v) for k, v in RULES_C.items()}
        prev_end = 0
        for c_start, c_end, pages in cites:
            s_start = next((a for a, b in sentences if a <= c_start < b), 0)
            scope_start = max(prev_end, s_start)
            scope = text[scope_start:c_start]
            prev_end = c_end
            label = text[c_start:c_end]
            bad = [p for p in pages if p not in self.index.pages]
            if bad:
                res["C1"].add_raw(label, False, f"页码 {bad} 超出材料范围（1–{self.index.page_count}）")
                continue
            nums = [m for m in mentions if scope_start <= m.num.start < c_start and m.sentence >= 0]
            quotes = [q for q in re.findall(r"[“\"「『]([^”\"」』]{6,})[”\"」』]", scope)]
            problems = []
            for m in nums:
                exact, _ = self.locate(m, pages)
                if exact:
                    continue
                if m.role in ("growth", "change", "share"):
                    rc = self.recompute(m)
                    if rc and rc["status"] == "pass" and set(rc.get("pages", [])) & set(pages):
                        continue  # derived from numbers printed on the cited page
                problems.append(f"{label} 中找不到「{m.text}」")
            page_flat = "".join(re.sub(r"\s", "", self.index.pages[p]) for p in pages)
            for q in quotes:
                if re.sub(r"\s", "", q) not in page_flat:
                    problems.append(f"{label} 中没有原句「{q[:24]}」")
            if not nums and not quotes:
                overlap = bigram_overlap(re.split(r"[，,：:；;]", scope)[-1] or scope, page_flat)
                if overlap < 0.3:
                    problems.append(f"{label} 与引文内容重合度 {overlap:.0%}")
            res["C1"].add_raw(label + " " + scope.strip()[-24:], not problems, "；".join(problems))
        # C2: the metric / entity a number is attributed to (the page's row label, or its words before the number)
        for m in mentions:
            if not m.pages:
                continue
            exact, _ = self.locate(m, m.pages)
            sent = sentence_text(text, sentences, m)
            other = [b for b in BANKS if b in sent]
            if other and exact:
                res["C2"].add(m, False, f"正文主体为「{other[0]}」，引用页是 {self.index.source.get('short', '本报告')} 的数据")
                continue
            if not exact or not m.term or m.role not in ("level", "total") or m.notes.get("term_from_sentence"):
                continue
            page_terms = {self.page_term(t) for t in exact}
            before = re.sub(r"\s", "", text[max(0, m.num.start - 40):m.num.start]) if m.sentence >= 0 else m.table_label
            if None in page_terms or m.term in page_terms or any(
                    t.in_table and t.label and label_overlap(t.label, before) >= 0.6 for t in exact):
                res["C2"].add(m, True, "")
            else:
                t = exact[0]
                res["C2"].add(m, False, f"p.{t.page} 中「{t.num.raw}」属于「{self.page_term(t)}」，正文写的是「{m.term}」")
        return report(res, mentions, citations=len(cites))

    def page_term(self, tok: Token) -> str | None:
        if tok.in_table:
            return self.canonical(tok.label) if tok.label not in GENERIC_LABELS else None
        text = self.index.pages[tok.page]
        window = re.sub(r"\s", "", text[max(0, tok.num.start - 90):tok.num.start])
        window = re.split(r"[。；]", window)[-1]
        pos = window.rfind("分别")
        if pos >= 0:  # "A和B分别为 x和y": the k-th number after 分别 belongs to the k-th term
            head = re.split(r"[，,：:]", window[:pos])[-1]
            terms = [t for _, _, t in self.find_terms(head)]
            k = sum(1 for n in scan(window[pos:]) if n.kind == tok.num.kind)
            if len(terms) >= 2 and k < len(terms):
                return terms[k]
        return self.last_term(window)


class Rule:
    def __init__(self, rid: str, name: str) -> None:
        self.id, self.name = rid, name
        self.checked = 0
        self.issues: list[dict[str, Any]] = []
        self.passes: list[str] = []

    def add(self, m: Mention, ok: bool, detail: str) -> None:
        self.checked += 1
        if not ok:
            self.issues.append({"text": m.text, "pages": m.pages, "detail": detail})
        elif detail and len(self.passes) < 3:
            self.passes.append(f"{m.text}: {detail}")

    def add_raw(self, text: str, ok: bool, detail: str) -> None:
        self.checked += 1
        if not ok:
            self.issues.append({"text": text, "detail": detail})

    def as_dict(self) -> dict[str, Any]:
        status = "n/a" if self.checked == 0 else ("fail" if self.issues else "pass")
        d: dict[str, Any] = {"id": self.id, "name": self.name, "status": status, "checked": self.checked,
                             "failed": len(self.issues), "issues": self.issues[:8]}
        if self.passes:
            d["examples"] = self.passes
        return d


def report(rules: dict[str, Rule], mentions: list[Mention], **extra: Any) -> dict[str, Any]:
    items = [r.as_dict() for r in rules.values()]
    mark = {"pass": "✓", "fail": "✗", "n/a": "–"}
    summary = " ".join(f"{r['id']}{mark[r['status']]}" + (f"({r['failed']})" if r["failed"] else "") for r in items)
    return {"rules": items, "numbers": len(mentions), "passed": all(r["status"] != "fail" for r in items),
            "summary": summary, **extra}


# ---- helpers ----------------------------------------------------------------------
def label_overlap(label: str, before: str) -> float:
    """Share of the page label's character pairs found in the words before the draft's number."""
    lab = re.sub(r"[^\u4e00-\u9fffA-Za-z]", "", label)
    grams = {lab[i:i + 2] for i in range(len(lab) - 1)}
    return sum(1 for g in grams if g in before) / len(grams) if grams else 0.0


def expected_decimals(tok: Token, n: Num) -> int:
    """Decimals the draft should show for a printed number, after unit conversion (百万元→亿元 adds 2)."""
    if n.kind == "amount":
        if tok.unit not in MONEY and abs(tok.num.value - n.value) <= 0.5 * 10 ** (-n.decimals) + 1e-9:
            return tok.num.decimals   # same digits: the unit was printed in a header we did not read
        return decimals_after_conversion(tok.num.decimals, tok.unit if tok.unit in MONEY else "百万元", n.unit)
    if n.kind == "bp" and tok.unit == "个百分点":
        return max(0, tok.num.decimals - 2)
    if n.kind == "pp" and tok.unit == "个基点":
        return tok.num.decimals + 2
    return tok.num.decimals


def unit_in(text: str) -> str | None:
    m = re.search(r"[（(]\s*(?:单位[:：])?\s*(?:人民币)?\s*(万亿元|亿元|百万元|千元|万元|元|%|％|个百分点|个基点|BP|倍|家|户|人)\s*[）)]", text)
    if m:
        return norm_unit(m.group(1))
    m = re.search(r"单位[:：]\s*(?:人民币)?\s*(万亿元|亿元|百万元|千元|万元|元|%)", text)
    return norm_unit(m.group(1)) if m else None


def sentence_spans(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for m in re.finditer(r"[。！？\n]", text):
        spans.append((start, m.end()))
        start = m.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def sentence_text(text: str, sentences: list[tuple[int, int]], m: Mention) -> str:
    if m.sentence < 0:
        return ""
    for a, b in sentences:
        if a <= m.num.start < b:
            return text[a:b]
    return ""


def pages_for(start: int, end: int, cites: list[tuple[int, int, list[int]]], s_start: int, s_end: int) -> list[int]:
    after = [c for c in cites if end <= c[0] < s_end + 12 and c[0] >= s_start]
    if after:
        return after[0][2]
    before = [c for c in cites if s_start <= c[0] < start]
    return before[-1][2] if before else []


def bigram_overlap(scope: str, page_flat: str) -> float:
    s = re.sub(r"[^一-鿿]", "", scope)
    grams = {s[i:i + 2] for i in range(len(s) - 1)}
    if not grams:
        return 1.0
    return sum(1 for g in grams if g in page_flat) / len(grams)


def markdown_tables(text: str) -> list[dict[str, Any]]:
    """Markdown tables as {start, end, header[], rows[{cells, cell_starts, start, end}], unit, caption_start, after_end}."""
    tables = []
    lines = text.splitlines(keepends=True)
    pos, i = 0, 0
    offsets = []
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)
    while i < len(lines):
        if lines[i].lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            start = offsets[i]
            header = split_cells(lines[i], offsets[i])[0]
            j = i + 2
            rows = []
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                cells, starts = split_cells(lines[j], offsets[j])
                rows.append({"cells": cells, "cell_starts": starts, "start": offsets[j],
                             "end": offsets[j] + len(lines[j])})
                j += 1
            end = offsets[j] if j < len(lines) else len(text)
            caption_start = offsets[i - 1] if i > 0 else start
            after_end = offsets[j + 1] if j + 1 < len(lines) else len(text)
            caption = text[caption_start:start] + text[end:after_end]
            tables.append({"start": start, "end": end, "header": header, "rows": rows,
                           "unit": unit_in(caption) or unit_in(" ".join(header)) if not any(unit_in(h) for h in header[1:]) else None,
                           "caption_start": caption_start, "after_end": after_end})
            i = j
        else:
            i += 1
    return tables


def split_cells(line: str, offset: int) -> tuple[list[str], list[int]]:
    cells, starts = [], []
    body = line.rstrip("\n")
    idx = [k for k, ch in enumerate(body) if ch == "|"]
    for a, b in zip(idx, idx[1:]):
        cells.append(body[a + 1:b].strip())
        starts.append(offset + a + 1 + (len(body[a + 1:b]) - len(body[a + 1:b].lstrip())))
    return cells, starts


def _col(m: Mention, table: dict[str, Any]) -> int:
    for row in table["rows"]:
        for k, s in enumerate(row["cell_starts"]):
            nxt = row["cell_starts"][k + 1] if k + 1 < len(row["cell_starts"]) else row["end"]
            if s <= m.num.start < nxt:
                return k
    return -1


DISCLOSURE_ITEMS = [
    ("D1", "报告期与币种", ("2025 年", "2025年", "报告期", "年度"), ("人民币",), "财务概要"),
    ("D2", "编制基础与合并口径", ("中国会计准则", "合并", "本集团", "集团"), (), "按照中国会计准则编制"),
    ("D3", "经营成果（营业收入、净利润）", ("营业收入", "营收"), ("净利润",), "营业收入"),
    ("D4", "归母与扣非净利润", ("归属于母公司股东的净利润", "归母净利润"), ("非经常性损益", "扣非", "扣除非经常性"), "扣除非经常性损益后归属于母公司股东的净利润"),
    ("D5", "资产负债规模（总资产、贷款、存款）", ("资产总额", "总资产"), ("贷款", "存款"), "资产总额"),
    ("D6", "盈利能力（ROA、ROE、净息差）", ("回报率", "ROA", "净资产收益率", "ROE"), ("净利息收益率", "净息差"), "平均总资产回报率"),
    ("D7", "资产质量（不良率、拨备覆盖率）", ("不良贷款率", "不良率"), ("拨备覆盖率",), "不良贷款率"),
    ("D8", "资本充足（资本充足率、核心一级）", ("资本充足率",), ("核心一级",), "核心一级资本充足率"),
    ("D9", "利润分配（现金股息）", ("股息", "分红", "派息", "利润分配"), (), "现金股息"),
    ("D10", "审计意见", ("审计", "无保留意见"), (), "标准无保留意见"),
    ("D11", "风险提示与前瞻性陈述", ("前瞻性", "风险提示", "风险因素", "主要风险"), (), "前瞻性陈述"),
]


def check_disclosure(index: ReportIndex, text: str) -> dict[str, Any]:
    flat = re.sub(r"\s", "", text)
    items, missing = [], []
    for did, name, any_of, also, anchor in DISCLOSURE_ITEMS:
        hit = next((k.replace(" ", "") for k in any_of if k.replace(" ", "") in flat), None)
        hit2 = next((k for k in also if k in flat), None) if also else "–"
        covered = bool(hit) and bool(hit2)
        partial = bool(hit) != bool(hit2) and bool(hit or (hit2 and hit2 != "–"))
        pages = [r["page"] for r in index.search(anchor, top_k=2)]
        status = "covered" if covered else ("partial" if partial else "missing")
        evidence = "、".join(x for x in (hit, hit2 if hit2 != "–" else None) if x)
        items.append({"id": did, "item": name, "status": status, "evidence": evidence, "report_pages": pages})
        if status != "covered":
            missing.append(f"{did} {name}")
    covered = sum(1 for i in items if i["status"] == "covered")
    return {"items": items, "covered": covered, "total": len(items), "missing": missing,
            "summary": f"{covered}/{len(items)} 项已覆盖"}

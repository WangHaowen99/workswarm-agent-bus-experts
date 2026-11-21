"""Find numbers, units, years and page citations in Chinese financial text.

Shared by the report index (numbers printed on a page) and the checkers
(numbers written in a draft), so both sides are read the same way.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

MONEY = {"元": 1.0, "千元": 1e3, "万元": 1e4, "百万元": 1e6, "亿元": 1e8, "万亿元": 1e12}
COUNT_UNITS = {"家": 1.0, "名": 1.0, "人": 1.0, "户": 1.0, "个": 1.0, "笔": 1.0, "项": 1.0, "只": 1.0,
               "万户": 1e4, "亿户": 1e8, "万人": 1e4, "亿人": 1e8}
UNIT_ALIASES = {"％": "%", "百分点": "个百分点", "基点": "个基点", "BP": "个基点", "bp": "个基点", "bps": "个基点",
                "BPS": "个基点"}
UNIT_PATTERN = ("万亿元|亿元|百万元|千元|万元|元|%|％|个百分点|百分点|个基点|基点|BPS|BP|bps|bp|倍|"
                "万户|亿户|万人|亿人|家|名|人|户|个|笔|项|只")

# One number: thousands-separated or plain, optional decimals, optional sign or
# accounting parentheses, then an optional unit (spaces allowed before it).
NUM = re.compile(
    r"(?P<lead>[(（]?)(?P<sign>(?<![\dA-Za-z])[-−])?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?P<close>[)）]?)"
    r"(?:[ \t]*(?P<unit>" + UNIT_PATTERN + r")|[ \t]*\n[ \t]*(?P<unit2>万亿元|亿元|百万元|千元|万元|元|%|％|个百分点|个基点))?")
CITATION = re.compile(
    r"[〔\[［(（]\s*(?:[pP]\.?|第)\s*(?P<pages>\d{1,3}(?:\s*(?:[-–—~～至]|[,，、]\s*(?:[pP]\.?)?)\s*\d{1,3})*)\s*页?\s*[〕\]］)）]")
BARE_PAGE = re.compile(r"(?:[pP]\.\s?\d{1,3}(?:\s*[-–—]\s*\d{1,3})?|第\s*\d{1,3}\s*页)")
YEAR_WORD = re.compile(r"(?P<y>(?:19|20)\d{2})\s*年(?P<rest>度|末|初|上半年|下半年|全年|第?[一二三四1-4]季度)?")
REL_YEAR = re.compile(r"上年同期|上年末|上一年|上年|去年|年初")
QUARTER = re.compile(r"(?P<q>[一二三四1-4])\s*季度")
SENT_SPLIT = re.compile(r"(?<=[。！？；\n])")
CLAUSE_SPLIT = re.compile(r"(?<=[，,；;。！？\n])")
BANKS = ("建设银行", "建行", "农业银行", "农行", "中国银行", "中行", "交通银行", "交行", "招商银行", "招行",
         "邮储银行", "兴业银行", "浦发银行", "中信银行", "民生银行", "平安银行", "光大银行")
OWN_ENTITY = ("工商银行", "工行", "中国工商银行", "本行", "本集团", "ICBC")


@dataclass
class Num:
    value: float
    raw: str
    decimals: int
    unit: str | None
    start: int
    end: int
    kind: str  # amount | percent | pp | bp | count | times | plain | year | date
    approx: bool = False
    context: str = ""
    extra: dict = field(default_factory=dict)

    def base(self, unit: str | None = None) -> float:
        """Value in base units (元 for money, % for percent; 个基点 → percentage points × 100)."""
        u = unit if unit is not None else self.unit
        if u in MONEY:
            return self.value * MONEY[u]
        if u in COUNT_UNITS:
            return self.value * COUNT_UNITS[u]
        return self.value

    def tolerance(self, unit: str | None = None) -> float:
        u = unit if unit is not None else self.unit
        scale = MONEY.get(u or "", COUNT_UNITS.get(u or "", 1.0))
        return 0.5 * 10 ** (-self.decimals) * scale * (1 + 1e-9) + 1e-12


def norm_unit(unit: str | None) -> str | None:
    if not unit:
        return None
    return UNIT_ALIASES.get(unit, unit)


def kind_of(unit: str | None) -> str:
    if unit in MONEY:
        return "amount"
    if unit == "%":
        return "percent"
    if unit == "个百分点":
        return "pp"
    if unit == "个基点":
        return "bp"
    if unit == "倍":
        return "times"
    if unit in COUNT_UNITS:
        return "count"
    return "plain"


def mask_spans(text: str, patterns: list[re.Pattern]) -> str:
    chars = list(text)
    for pat in patterns:
        for m in pat.finditer(text):
            for i in range(m.start(), m.end()):
                if chars[i] != "\n":
                    chars[i] = " "
    return "".join(chars)


FOOTNOTE = re.compile(r"（\d{1,2}）|(?<=[一-鿿）)])\(\d{1,2}\)|注\s*[（(]\d{1,2}[）)]")
ORDINAL = re.compile(r"(?m)^\s*(?:\d{1,2}[.、．]\s*(?=[\u4e00-\u9fffA-Za-z“\"《（(])|\d{1,2}(?:\.\d{1,2}){1,3}\s+"
                     r"(?!(?:" + UNIT_PATTERN + r"))(?=[\u4e00-\u9fff])|\(\d{1,2}\)|（\d{1,2}）)")
SECTION = re.compile(r"\b\d{1,2}(?:\.\d{1,2}){2,}\b")
RULE_ID = re.compile(r"(?<![A-Za-z])[A-Za-z]{1,3}\d{1,3}(?![\d,.])")
CODE = re.compile(r"(?:代码|代号)[：:\s]*\d{4,6}|\d{2,4}-\d{6,8}|\d{2,3}-\d{2,3}-\d{4,8}")
PER_SHARE = re.compile(r"每\s*\d+\s*股")


def scan(text: str, *, mask_citations: bool = True) -> list[Num]:
    """All numbers in ``text`` with unit, kind and approximate flag (positions refer to ``text``)."""
    patterns = [FOOTNOTE, ORDINAL, SECTION, RULE_ID, CODE, PER_SHARE]
    if mask_citations:
        patterns = [CITATION, BARE_PAGE, *patterns]
    masked = mask_spans(text, patterns)
    out: list[Num] = []
    for m in NUM.finditer(masked):
        raw = m.group("num")
        start, end = m.start("num"), m.end()
        before = masked[max(0, m.start() - 2):m.start()]
        after = masked[m.end("num"):m.end("num") + 3]
        if before[-1:].isalpha() and before[-1:].isascii():
            continue  # part of an identifier such as Q1, A1, N7
        unit = norm_unit(m.group("unit") or m.group("unit2"))  # a unit may wrap onto the next line
        digits = raw.replace(",", "")
        value = float(digits)
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        lead, close = m.group("lead"), m.group("close")
        negative = bool(m.group("sign")) or (lead == "(" and close == ")" and unit is None)
        if negative:
            value = -value
        tail = masked[m.end("num"):m.end("num") + 4].lstrip()
        if re.fullmatch(r"(19|20)\d{2}", raw) and (tail.startswith("年") or unit is None):
            kind = "year"
        elif tail[:1] in ("月", "日") or (unit is None and re.match(r"\s*[-/]\s*\d", after)):
            kind = "date"
        elif digits.isdigit() and tail.startswith("季度"):
            kind = "date"
        else:
            kind = kind_of(unit)
        approx = bool(re.search(r"(约|近|超过|超|逾|余|大约|接近|左右|突破)\s*(人民币)?\s*$", masked[max(0, start - 6):start])) \
            or masked[end:end + 2].startswith(("余", "左右", "多"))
        out.append(Num(value=value, raw=m.group(0).strip(), decimals=decimals, unit=unit, start=start, end=end,
                       kind=kind, approx=approx))
    return out


def citations(text: str) -> list[tuple[int, int, list[int]]]:
    """(start, end, pages) for every citation mark such as 〔p.14〕, 〔p.14、16〕, (p.14-15)."""
    found = []
    for m in CITATION.finditer(text):
        found.append((m.start(), m.end(), expand_pages(m.group("pages"))))
    return found


def expand_pages(spec: str) -> list[int]:
    pages: list[int] = []
    for part in re.split(r"[,，、]", spec):
        part = re.sub(r"[pP]\.?", "", part).strip()
        if not part:
            continue
        rng = re.split(r"\s*[-–—~～至]\s*", part)
        if len(rng) == 2 and rng[0].isdigit() and rng[1].isdigit():
            a, b = int(rng[0]), int(rng[1])
            if a <= b <= a + 20:
                pages.extend(range(a, b + 1))
                continue
        if part.isdigit():
            pages.append(int(part))
    return pages


def fmt_number(value: float, decimals: int) -> str:
    return f"{value:,.{max(decimals, 0)}f}"


def decimals_after_conversion(decimals: int, from_unit: str | None, to_unit: str | None) -> int:
    if from_unit in MONEY and to_unit in MONEY:
        return max(0, decimals + round(math.log10(MONEY[to_unit] / MONEY[from_unit])))
    return decimals


def to_yi(value_million: float) -> str:
    """838270 (人民币百万元) → '8,382.70亿元'."""
    return f"{value_million / 100:,.2f}亿元"

from __future__ import annotations

import os
from pathlib import Path

import pytest

from expertbus_expert.numbers import citations, scan
from expertbus_expert.report import DEFAULT_INDEX, ReportIndex


def kinds(text):
    return [(n.raw.replace("\n", ""), n.value, n.unit, n.kind) for n in scan(text)]


def test_scan_units_signs_years_and_noise():
    got = kinds("2025 年，营业收入 8,382.70 亿元，增长 2.0%〔p.26〕；下降 14 个基点、3BP；(2,279) 每 10 股 1.689 元，代码：601398，N7")
    assert ("2025", 2025.0, None, "year") in got
    assert ("8,382.70 亿元", 8382.7, "亿元", "amount") in got
    assert ("2.0%", 2.0, "%", "percent") in got
    assert ("14 个基点", 14.0, "个基点", "bp") in got
    assert ("3BP", 3.0, "个基点", "bp") in got
    assert ("(2,279)", -2279.0, None, "plain") in got
    values = [g[1] for g in got]
    assert 10.0 not in values and 601398.0 not in values and 7.0 not in values and 26.0 not in values


def test_scan_footnotes_and_wrapped_units():
    got = kinds("资产减值损失（1） 134,860\n增加 395.10\n亿元，少数股东 1,083\n个人贷款")
    assert ("395.10亿元", 395.1, "亿元", "amount") in got
    assert ("1,083", 1083.0, None, "plain") in got        # 个人贷款 on the next line is not a unit
    assert all(g[1] != 1.0 for g in got)                   # footnote （1）


def test_citations_forms():
    assert [c[2] for c in citations("见〔p.14〕、〔p.14、16〕、(p.20-22)、［p.5,p.7］")] == [[14], [14, 16], [20, 21, 22], [5, 7]]


def test_rows_join_wrapped_labels_and_carry_header(index):
    rows = {r.label: r for r in index.rows(14)}
    assert rows["资产减值损失"].columns["2025"].value == 134860
    assert rows["扣除非经常性损益后归属于母公司股东的净利润"].columns["2024"].value == 364277
    assert rows["营业收入"].unit == "百万元"
    carried = {r.label: r for r in index.rows(15)}           # table continues over the page break
    assert carried["票据贴现"].columns["2025"].value == 2661807
    assert carried["贷款减值准备"].columns["2023"].value == 756391


def test_rows_with_change_columns_and_grouped_years(index):
    r26 = {r.label: r for r in index.rows(26)}
    assert r26["利息净收入"].columns["增减额"].value == -2279
    assert r26["利息净收入"].columns["增长率(%)"].value == -0.4
    r85 = {r.label: r for r in index.rows(85)}
    assert r85["不良贷款"].columns == {"2025": r85["不良贷款"].numbers[0], "2024": r85["不良贷款"].numbers[2]}
    r27 = {r.label: r for r in index.rows(27)}
    assert r27["总生息资产"].columns["2024"].value == 44980961


def test_query_metrics_aliases_units_and_pages(index):
    out = index.query_metrics(["工商银行2025年营业收入", "净息差", "不良率", "ROA", "没有的指标"], [2025, 2024])
    by = {(r["label"], r["year"]): r for r in out["rows"]}
    assert by[("营业收入", "2025")]["display"] == "8,382.70亿元" and by[("营业收入", "2025")]["page"] == 14
    assert by[("净利息收益率", "2024")]["display"] == "1.42%" and by[("净利息收益率", "2024")]["page"] == 16
    assert by[("不良贷款率", "2025")]["value"] == 1.31
    assert by[("平均总资产回报率", "2025")]["unit"] == "%"
    assert out["missing"] == ["没有的指标"]


def test_search_and_get_page(index):
    hits = index.search("净利息收益率 下降")
    assert hits and hits[0]["page"] in (16, 27)
    assert "分别为" in index.search("净利息差和净利息收益率分别为")[0]["snippet"]
    assert index.get_page(16)["text"].startswith("财务指标")
    assert "error" in index.get_page(999)


@pytest.mark.skipif(not Path(os.environ.get("EXPERT_BUS_INDEX", DEFAULT_INDEX)).exists(), reason="real index not built")
def test_real_index_headline_metrics():
    idx = ReportIndex.load(os.environ.get("EXPERT_BUS_INDEX"))
    assert idx.page_count == 408
    out = idx.query_metrics(["营业收入", "净利润", "净息差", "不良贷款率", "客户存款", "资本充足率"], [2025])
    got = {r["label"]: (r["display"], r["page"]) for r in out["rows"]}
    assert got["营业收入"] == ("8,382.70亿元", 14)
    assert got["净利润"] == ("3,707.66亿元", 14)
    assert got["净利息收益率"] == ("1.28%", 16)
    assert got["不良贷款率"] == ("1.31%", 16)
    assert got["客户存款"] == ("373,117.78亿元", 15)
    assert got["资本充足率"] == ("18.76%", 16)

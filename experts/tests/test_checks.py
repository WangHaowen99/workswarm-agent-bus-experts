from __future__ import annotations

import pytest

from expertbus_expert.checks import Checker, check_disclosure

GOOD = """2025 年，本集团营业收入 8,382.70 亿元〔p.14〕，同比增长 2.0%〔p.26〕；净利润 3,707.66 亿元〔p.14〕，比上年增加 38.20 亿元，增长 1.0%〔p.26〕。
净利息差和净利息收益率分别为 1.15%和 1.28%，比上年分别下降 8 个基点和 14 个基点〔p.27〕。不良贷款率 1.31%〔p.16〕；拨备覆盖率 213.60%〔p.16〕。
利息净收入 6,351.26 亿元，占营业收入的 75.8%〔p.27〕。成本收入比 28.05%〔p.16〕。个人不良贷款率 1.58%，上升 43 个基点〔p.85〕。
客户贷款及垫款平均收益率 2.81%，同比下降 59 个基点〔p.27〕。"""


@pytest.fixture(scope="module")
def checker(index):
    return Checker(index)


def rule(out, rid):
    return next(r for r in out["rules"] if r["id"] == rid)


def failed_texts(out, rid):
    return [i["text"].replace("\n", "") for i in rule(out, rid)["issues"]]


def test_good_draft_passes_every_rule(checker):
    nums, cites = checker.check_numbers(GOOD), checker.check_citations(GOOD)
    assert nums["passed"], nums["summary"] + str([r["issues"] for r in nums["rules"]])
    assert cites["passed"], cites["summary"] + str([r["issues"] for r in cites["rules"]])
    for rid in ("N1", "N2", "N3", "N5", "N6", "N7"):
        assert rule(nums, rid)["status"] == "pass", rid
    assert rule(nums, "N2")["checked"] >= 8          # growth, changes, share and formula ratios recomputed


def test_n1_amount_and_unit(checker):
    out = checker.check_numbers("营业收入 838,270 亿元〔p.14〕。")
    assert failed_texts(out, "N1") == ["838,270 亿元"]
    assert "百万元" in rule(out, "N1")["issues"][0]["detail"]


def test_n2_ratio_recompute(checker):
    out = checker.check_numbers("资本充足率 19.76%〔p.16〕。营业收入 8,382.70 亿元，增长 3.0%〔p.26〕。")
    assert set(failed_texts(out, "N2")) == {"19.76%", "3.0%"}


def test_n3_direction(checker):
    out = checker.check_numbers("营业收入 8,382.70 亿元，同比下降 2.0%〔p.26〕。不良贷款率 1.31%，较上年上升 3 个基点〔p.16〕。")
    assert set(failed_texts(out, "N3")) == {"2.0%", "3 个基点"}
    assert rule(out, "N2")["status"] == "pass"       # the magnitude is right, only the direction is wrong


def test_n4_totals(checker):
    out = checker.check_numbers("利息净收入 6,351.26 亿元、非利息收入 2,031.44 亿元，营业收入 8,482.70 亿元〔p.26〕。")
    assert failed_texts(out, "N4") == ["8,482.70 亿元"]
    table = ("| 项目 | 2025 年（亿元） |\n|---|---:|\n| 公司类贷款 | 188,416.71 |\n| 个人贷款 | 90,026.36 |\n"
             "| 票据贴现 | 26,618.07 |\n| 合计 | 305,061.14 |\n\n数据来源：〔p.14〕〔p.15〕")
    good = checker.check_numbers(table)
    assert rule(good, "N4")["status"] == "pass", good
    bad = checker.check_numbers(table.replace("305,061.14", "305,161.14"))
    assert rule(bad, "N4")["status"] == "fail"


def test_n5_period(checker):
    out = checker.check_numbers("2025 年营业收入 8,218.03 亿元〔p.14〕。")
    assert failed_texts(out, "N5") == ["8,218.03 亿元"]
    ok = checker.check_numbers("营业收入 8,382.70 亿元，上年为 8,218.03 亿元〔p.14〕。营业外收支净额由 9.42 亿元降至 3.24 亿元〔p.26〕。")
    assert rule(ok, "N5")["status"] == "pass"


def test_n6_numbers_outside_material(checker):
    out = checker.check_numbers("客户存款 99,999.99 亿元〔p.15〕。手续费及佣金净收入 1,111.71 亿元。")
    issues = {i["text"]: i["detail"] for i in rule(out, "N6")["issues"]}
    assert "未找到" in issues["99,999.99 亿元"]
    assert issues["1,111.71 亿元"].startswith("未标注引用页") and "p.14" in issues["1,111.71 亿元"]


def test_n7_decimals(checker):
    out = checker.check_numbers("净息差 1.3%〔p.16〕。营业收入 8,382.7 亿元〔p.14〕。净利润约 3,708 亿元〔p.14〕。")
    assert set(failed_texts(out, "N7")) == {"1.3%", "8,382.7 亿元"}   # "约" marks an intended rounding


def test_c1_cited_page_must_hold_the_number_or_quote(checker):
    out = checker.check_citations("不良贷款率 1.31%〔p.27〕。年报称“受贷款市场报价利率（LPR）下调”〔p.27〕。年报称“净息差大幅扩大”〔p.27〕。")
    issues = rule(out, "C1")["issues"]
    assert len(issues) == 2
    assert "1.31%" in issues[0]["detail"] and "净息差大幅扩大" in issues[1]["detail"]
    assert "超出" in rule(checker.check_citations("营业收入 8,382.70 亿元〔p.999〕。"), "C1")["issues"][0]["detail"]


def test_c2_subject_of_the_number(checker):
    out = checker.check_citations("净利润 3,685.62 亿元〔p.14〕。建设银行营业收入 8,382.70 亿元〔p.14〕。归属于母公司股东的净利润 3,685.62 亿元〔p.26〕。")
    issues = rule(out, "C2")["issues"]
    assert [i["text"] for i in issues] == ["3,685.62 亿元", "8,382.70 亿元"]
    assert "归属于母公司股东的净利润" in issues[0]["detail"] and "建设银行" in issues[1]["detail"]


def test_disclosure_checklist(index):
    out = check_disclosure(index, GOOD)
    status = {i["id"]: i["status"] for i in out["items"]}
    assert status["D3"] == "covered" and status["D7"] == "covered"
    assert status["D9"] == "missing" and status["D10"] == "missing"
    assert out["total"] == 11 and out["covered"] == len([s for s in status.values() if s == "covered"])
    assert any(9 in i["report_pages"] for i in out["items"] if i["id"] == "D9")


@pytest.mark.parametrize("text, ok", [
    ("不良贷款率下降 3 个基点（1.34%→1.31%）〔p.16〕。", True),
    ("不良贷款率上升 3 个基点（1.34%→1.31%）〔p.16〕。", False),
    ("净利息差 1.15%、净利息收益率 1.28%，分别同比下降 8 个基点和 14 个基点〔p.27〕。", True),
    ("不良贷款率 1.31%，较2024年的1.34%下降3个基点〔p.16〕。", True),
    ("不良贷款率 1.31%（同比-3个基点）〔p.16〕。", True),
    ("不良贷款率 1.31%（同比+3个基点）〔p.16〕。", False),
])
def test_changes_written_in_common_ways(checker, text, ok):
    out = checker.check_numbers(text)
    assert (rule(out, "N3")["status"] != "fail") is ok, out
    assert rule(out, "N2")["status"] != "fail", out


def test_tongqi_is_not_last_year(checker):
    out = checker.check_numbers("不良贷款率 1.31%〔p.16〕。同期拨备覆盖率 213.60%〔p.16〕，同比下降 131 个基点〔p.16〕。")
    assert out["passed"], out

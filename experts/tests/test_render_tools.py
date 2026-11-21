from __future__ import annotations

import json
import xml.etree.ElementTree as ET

from expertbus_expert.render import compose_table, render_chart
from expertbus_expert.tools import SCHEMAS, Toolbox, for_model, for_stream


def test_compose_table_from_dicts_and_lists():
    out = compose_table([{"指标": "营业收入", "2025 年": "8,382.70", "页码": "p.14"},
                         {"指标": "净利润", "2025 年": "3,707.66", "页码": "p.14"}], title="核心指标", unit="亿元")
    assert out["columns"] == ["指标", "2025 年", "页码"]
    assert "| 营业收入 | 8,382.70 | p.14 |" in out["markdown"] and "单位：亿元" in out["markdown"]
    listed = compose_table([["a", 1234567], ["b|c", 1.5]], columns=["k", "v"])
    assert listed["rows"] == [["a", "1,234,567"], ["b/c", "1.50"]]
    assert compose_table([])["error"]


def test_render_bar_chart_is_valid_small_svg():
    out = render_chart({"type": "bar", "title": "营业收入", "categories": ["2024", "2025"],
                        "series": [{"name": "营业收入", "values": [8218.03, 8382.70]}], "unit": "亿元",
                        "source": "p.14"})
    root = ET.fromstring(out["svg"])
    assert root.tag.endswith("svg") and len(out["svg"]) < 6000
    titles = [t.text for t in root.iter() if t.tag.endswith("title")]
    assert titles == ["营业收入 2024 8,218亿元", "营业收入 2025 8,383亿元"]
    assert out["data"]["series"][0]["values"] == [8218.03, 8382.70]


def test_render_line_chart_multi_series_has_legend():
    out = render_chart({"type": "line", "title": "比率", "categories": ["2023", "2024", "2025"],
                        "series": [{"name": "净息差", "values": [1.61, 1.42, 1.28]},
                                   {"name": "不良率", "values": [1.36, 1.34, 1.31]}], "unit": "%"})
    svg = out["svg"]
    assert svg.count("<path") == 2 and svg.count("<circle") == 6 and ">净息差<" in svg and ">不良率<" in svg
    assert render_chart({"categories": [], "series": []})["error"]


def test_toolbox_dispatch_and_schemas(index):
    tb = Toolbox(index)
    assert set(SCHEMAS) == set(tb.fns)
    ok, res = tb.call("query_metrics", {"names": "营业收入"})
    assert ok and res["rows"][0]["page"] == 14
    ok, res = tb.call("get_page", {"page": 16, "bogus": 1})
    assert not ok and "参数错误" in res["error"]
    ok, res = tb.call("nope", {})
    assert not ok
    ok, res = tb.call("check_numbers", {"text": "营业收入 8,382.70 亿元〔p.14〕。"})
    assert ok and res["passed"]
    assert for_stream("query_metrics", tb.call("query_metrics", {"names": ["净息差"]})[1]).startswith("净利息收益率 2025: 1.28%（p.16）")
    chart = render_chart({"categories": ["a"], "series": [{"name": "x", "values": [1]}]})
    assert "<svg" not in json.loads(for_model(chart))["svg"]
    assert "N1" in for_stream("check_numbers", tb.call("check_numbers", {"text": "营业收入 8,382.70 亿元〔p.14〕。"})[1])

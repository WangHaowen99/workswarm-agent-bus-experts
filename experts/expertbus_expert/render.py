"""compose_table and render_chart: deterministic table and small-SVG builders."""
from __future__ import annotations

import html
import math
from typing import Any

SERIES = ("#2a78d6", "#eb6834", "#1baf7a", "#eda100")   # categorical slots, fixed order
SURFACE, INK, INK2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"


def compose_table(rows: list[Any], columns: list[str] | None = None, title: str = "", unit: str = "") -> dict[str, Any]:
    """Rows (dicts or lists) → markdown table + normalised {columns, rows}."""
    if not rows:
        return {"markdown": "", "columns": columns or [], "rows": [], "error": "rows 为空"}
    if isinstance(rows[0], dict):
        cols = list(columns or [])
        for r in rows:
            for k in r:
                if k not in cols:
                    cols.append(k)
        body = [[r.get(c, "") for c in cols] for r in rows]
    else:
        width = max(len(r) for r in rows)
        cols = list(columns or [f"列{i + 1}" for i in range(width)])
        body = [list(r) + [""] * (len(cols) - len(r)) for r in rows]
    cells = [[_cell(v) for v in r] for r in body]
    lines = []
    if title or unit:
        lines.append(f"**{title}**" + (f"（单位：{unit}）" if unit else ""))
        lines.append("")
    lines.append("| " + " | ".join(cols) + " |")
    lines.append("|" + "|".join("---" if i == 0 else "---:" for i in range(len(cols))) + "|")
    lines += ["| " + " | ".join(r) + " |" for r in cells]
    return {"markdown": "\n".join(lines), "columns": cols, "rows": cells}


def _cell(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:,.2f}"
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:,}"
    return str(v).replace("|", "/").replace("\n", " ")


def render_chart(spec: dict[str, Any]) -> dict[str, Any]:
    """spec: {type: bar|line, title, categories: [..], series: [{name, values: [..]}], unit, source}.
    Returns {svg, data, width, height}. Each mark carries a <title> for hover."""
    kind = spec.get("type", "bar")
    cats = [str(c) for c in spec.get("categories") or []]
    series = [s for s in (spec.get("series") or []) if s.get("values")][:len(SERIES)]
    if not cats or not series:
        return {"error": "categories 与 series 不能为空"}
    for s in series:
        s["values"] = [None if v is None else float(v) for v in s["values"]][:len(cats)]
    unit = spec.get("unit", "")
    title = spec.get("title", "")
    w, h = 480, 260
    left, right, top, bottom = 56, 16, 40 + (16 if len(series) > 1 else 0), 40
    pw, ph = w - left - right, h - top - bottom
    vals = [v for s in series for v in s["values"] if v is not None]
    lo = min(0.0, min(vals))
    hi = max(vals)
    if kind == "line" and lo == 0 and min(vals) > 0:
        lo = _nice_floor(min(vals) - (hi - min(vals)) * 0.25)
    step = _nice_step((hi - lo) / 4 or 1)
    hi = math.ceil(hi / step) * step
    lo = math.floor(lo / step) * step
    y = lambda v: top + ph - (v - lo) / ((hi - lo) or 1) * ph  # noqa: E731
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" '
           f'font-family="sans-serif" font-size="11" role="img" aria-label="{html.escape(title)}">',
           f'<rect width="{w}" height="{h}" fill="{SURFACE}"/>',
           f'<text x="{left}" y="18" font-size="13" font-weight="600" fill="{INK}">{html.escape(title)}</text>']
    if unit:
        out.append(f'<text x="{w - right}" y="18" text-anchor="end" fill="{INK2}">单位：{html.escape(unit)}</text>')
    if len(series) > 1:
        x0 = left
        for i, s in enumerate(series):
            out.append(f'<rect x="{x0}" y="{top - 22}" width="10" height="10" rx="2" fill="{SERIES[i]}"/>')
            out.append(f'<text x="{x0 + 14}" y="{top - 13}" fill="{INK2}">{html.escape(s["name"])}</text>')
            x0 += 24 + 12 * len(s["name"])
    t = lo
    while t <= hi + step / 2:
        yy = y(t)
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="{GRID}" stroke-width="1"/>')
        out.append(f'<text x="{left - 6}" y="{yy + 4:.1f}" text-anchor="end" fill="{INK2}">{_fmt(t)}</text>')
        t += step
    band = pw / len(cats)
    for j, c in enumerate(cats):
        out.append(f'<text x="{left + band * (j + 0.5):.1f}" y="{h - 20}" text-anchor="middle" fill="{INK2}">'
                   f'{html.escape(c)}</text>')
    if kind == "line":
        ends: list[tuple[float, float, float]] = []
        for i, s in enumerate(series):
            pts = [(left + band * (j + 0.5), y(v), v) for j, v in enumerate(s["values"]) if v is not None]
            path = " ".join(f"{'M' if k == 0 else 'L'}{px:.1f},{py:.1f}" for k, (px, py, _) in enumerate(pts))
            out.append(f'<path d="{path}" fill="none" stroke="{SERIES[i]}" stroke-width="2" '
                       f'stroke-linejoin="round" stroke-linecap="round"/>')
            for px, py, v in pts:
                out.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" fill="{SERIES[i]}" stroke="{SURFACE}" '
                           f'stroke-width="2"><title>{html.escape(s["name"])} {_fmt(v)}{html.escape(unit)}</title></circle>')
            if pts:
                ends.append(pts[-1])
        # end labels: highest above its point, the next below it; drop any that would still collide
        placed: list[float] = []
        for k, (px, py, v) in enumerate(sorted(ends, key=lambda e: e[1])):
            ty = py - 9 if k == 0 else py + 18
            if all(abs(ty - other) >= 12 for other in placed):
                placed.append(ty)
                out.append(f'<text x="{px:.1f}" y="{ty:.1f}" text-anchor="middle" fill="{INK}">{_fmt(v)}</text>')
    else:
        n = len(series)
        bw = min(24.0, (band * 0.7 - 2 * (n - 1)) / n)
        base = y(max(lo, 0.0))
        for j in range(len(cats)):
            x0 = left + band * (j + 0.5) - (n * bw + 2 * (n - 1)) / 2
            for i, s in enumerate(series):
                v = s["values"][j] if j < len(s["values"]) else None
                if v is None:
                    continue
                top_y, bot_y = (y(v), base) if v >= 0 else (base, y(v))
                out.append(f'<path d="{_bar_path(x0 + i * (bw + 2), top_y, bw, bot_y - top_y, v >= 0)}" '
                           f'fill="{SERIES[i]}"><title>{html.escape(s["name"])} {html.escape(cats[j])} '
                           f'{_fmt(v)}{html.escape(unit)}</title></path>')
                # one direct label per bar only where it fits; otherwise the first series only (no collisions)
                if j == len(cats) - 1 and (bw >= 6.5 * len(_fmt(v)) or i == 0):
                    out.append(f'<text x="{x0 + i * (bw + 2) + bw / 2:.1f}" y="{top_y - 5:.1f}" text-anchor="middle" '
                               f'fill="{INK}">{_fmt(v)}</text>')
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{base:.1f}" y2="{base:.1f}" stroke="{INK2}" stroke-width="1"/>')
    if spec.get("source"):
        out.append(f'<text x="{w - right}" y="{h - 1}" text-anchor="end" font-size="9" fill="{INK2}">'
                   f'{html.escape(str(spec["source"]))}</text>')
    out.append("</svg>")
    data = {"type": kind, "title": title, "unit": unit, "categories": cats,
            "series": [{"name": s["name"], "values": s["values"]} for s in series]}
    return {"svg": "".join(out), "data": data, "width": w, "height": h}


def _bar_path(x: float, y: float, w: float, h: float, up: bool) -> str:
    r = min(4.0, w / 2, abs(h))
    if up:  # rounded data-end on top, square at the baseline
        return (f"M{x:.1f},{y + h:.1f}V{y + r:.1f}Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f}H{x + w - r:.1f}"
                f"Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f}V{y + h:.1f}Z")
    return (f"M{x:.1f},{y:.1f}V{y + h - r:.1f}Q{x:.1f},{y + h:.1f} {x + r:.1f},{y + h:.1f}H{x + w - r:.1f}"
            f"Q{x + w:.1f},{y + h:.1f} {x + w:.1f},{y + h - r:.1f}V{y:.1f}Z")


def _nice_step(raw: float) -> float:
    mag = 10 ** math.floor(math.log10(abs(raw)))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def _nice_floor(v: float) -> float:
    if v <= 0:
        return 0.0
    step = _nice_step(v / 4)
    return math.floor(v / step) * step


def _fmt(v: float) -> str:
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    if abs(v - round(v)) < 1e-9:
        return f"{v:.0f}"
    return f"{v:,.2f}".rstrip("0").rstrip(".")

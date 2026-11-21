"""Build the page-indexed text of a public annual report PDF.

    python experts/data/build_index.py                      # ICBC 2025 defaults
    python experts/data/build_index.py --pdf X.pdf --out pages.json --company 中国工商银行 --period 2025

Output (UTF-8 JSON):
    {"source": {company, short, period, file, sha256, pages, built_at},
     "pages": {"1": {"text": str, "label": str}, ...}}

`page` is the 1-based PDF page index (what a viewer jumps to); `label` is the
page number printed in the running header when one is found (ICBC prints
"中国工商银行股份有限公司 2025 年度报告（A 股） 12" on PDF page 13).
Experts cite pages as 〔p.N〕 with the PDF index.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path

DATA_HOME = Path(os.environ.get("EXPERT_BUS_DATA", Path.home() / ".cache/expert-bus/data"))
HEADER = re.compile(r"^\s*(?P<title>.{4,40}?年度报告[^\n]{0,12}?)\s+(?P<label>\d{1,3})\s*$")


def page_label(text: str) -> tuple[str, str]:
    """Split the running header off a page; return (label, text-without-header)."""
    lines = text.splitlines()
    if lines:
        m = HEADER.match(lines[0])
        if m:
            return m.group("label"), "\n".join(lines[1:])
    return "", text


def clean(text: str) -> str:
    text = re.sub("[-]", "•", text.replace("　", " "))  # private-use bullets, ideographic space
    lines = [ln.rstrip() for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if ln.strip() or (out and out[-1].strip()):
            out.append(ln)
    return "\n".join(out).strip()


def build(pdf: Path, company: str, short: str, period: str) -> dict:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf))
    pages: dict[str, dict[str, str]] = {}
    for i, page in enumerate(reader.pages, start=1):
        raw = page.extract_text() or ""
        label, body = page_label(raw)
        pages[str(i)] = {"label": label, "text": clean(body)}
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    return {"source": {"company": company, "short": short, "period": period, "file": pdf.name,
                       "sha256": digest, "pages": len(pages),
                       "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")},
            "pages": pages}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pdf", type=Path, default=DATA_HOME / "icbc-2025/icbc-2025.pdf")
    p.add_argument("--out", type=Path, default=DATA_HOME / "icbc-2025/pages.json")
    p.add_argument("--company", default="中国工商银行股份有限公司")
    p.add_argument("--short", default="工商银行")
    p.add_argument("--period", default="2025")
    args = p.parse_args()
    index = build(args.pdf, args.company, args.short, args.period)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=0), encoding="utf-8")
    tmp.replace(args.out)
    chars = sum(len(v["text"]) for v in index["pages"].values())
    empty = [k for k, v in index["pages"].items() if len(v["text"]) < 20]
    print(json.dumps({"out": str(args.out), "pages": index["source"]["pages"], "chars": chars,
                      "near_empty_pages": len(empty)}, ensure_ascii=False))


if __name__ == "__main__":
    main()

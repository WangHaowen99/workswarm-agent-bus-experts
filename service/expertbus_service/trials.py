"""Trial questions for competing candidates and their deterministic scoring.

trials.json maps a station (or "*") to {"question": str, "expect": [token | [alternatives...]]}.
Score = share of expected tokens found in the answer (text + structured result), 0..100.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gateway import Answer

GENERIC = {"question": "试答：用一句话说明你会如何完成本工位的任务，并给出一个关键数字。", "expect": []}


@dataclass
class Trial:
    station: str
    question: str
    expect: list[list[str]] = field(default_factory=list)


def load_trials(path: Path | None) -> dict[str, Trial]:
    raw: dict[str, Any] = {}
    if path and path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
    raw.setdefault("*", GENERIC)
    out: dict[str, Trial] = {}
    for station, spec in raw.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("question"), str):
            continue
        expect = [[str(x) for x in (e if isinstance(e, list) else [e])] for e in spec.get("expect") or []]
        out[station] = Trial(station, spec["question"], expect)
    return out


def trial_for(trials: dict[str, Trial], station: str) -> Trial:
    return trials.get(station) or trials["*"]


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)  # 1,234.5 -> 1234.5
    return re.sub(r"\s+", "", text).lower()


def score(trial: Trial, ans: Answer) -> tuple[int, str]:
    if ans.error:
        return 0, ans.error
    if ans.state == "TASK_STATE_REJECTED":
        return 0, "实例忙，拒绝了试答"
    body = ans.text + (json.dumps(ans.result, ensure_ascii=False) if ans.result else "")
    if not body.strip():
        return 0, "没有给出答案"
    if not trial.expect:
        return 60, f"有答案，{ans.seconds:g} 秒"
    hay = normalize(body)
    hits = [alts[0] for alts in trial.expect if any(normalize(a) in hay for a in alts)]
    miss = [alts[0] for alts in trial.expect if alts[0] not in hits]
    s = round(100 * len(hits) / len(trial.expect))
    if not miss:
        note = f"关键数值全部答对（{'、'.join(hits)}），{ans.seconds:g} 秒"
    elif hits:
        note = f"答对 {'、'.join(hits)}，缺 {'、'.join(miss)}"
    else:
        note = f"没答出 {'、'.join(miss)}"
    return s, note

"""Decide whether a member input hands this member a task, and build the expert brief.

A team member's inputs are XML-ish blocks rendered by openJiuwen
(``inbound_render``): ``<team-context>`` (standing team facts, sent first),
``<team-clock/>``, ``<team-inbound from=... >`` (mailbox messages, including
the scheduler's templated handoffs) and ``<team-event kind=...>`` (framework
notices). Only these hand over work:

* scheduled dispatch: a ``<team-inbound>`` whose body starts with
  ``[任务开工]`` / ``[任务继续]`` / ``[任务修改]`` (``[Task Started]`` ...);
* autonomous dispatch: ``<team-event kind="task-assigned">``, the
  ``task-board`` survey and the ``stale-claim`` nudge;
* ``<team-event kind="task-revised">`` for an edited task.

Everything else (the team-context announcement, chat, plan-mode starts) is
not a task for a remote expert. The team database has the final say on
whether a named task is still this member's work (see ``team.py``).
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from collections.abc import Mapping
from typing import Any

from openjiuwen.harness_protocol import HarnessInput

_BLOCK = re.compile(r"<(team-inbound|team-event)\b([^>]*)>\n?(.*?)\n?</\1>", re.S)
_ATTR = re.compile(r'([\w-]+)="([^"]*)"')
_NOTE = re.compile(r"<team-note\b.*?</team-note>\n?", re.S)
_TEAM_MARKUP = re.compile(r"<team-[a-z-]+\b")
_HEADER = re.compile(r"^\s*\[([^\]\n]+)\]")
_BRACKET_ID = re.compile(r"\[([^\[\]\s]+)\]")
_LINE_ID = re.compile(r"^\s*-\s+([^\s·]+)\s+·", re.M)
_TITLE = re.compile(r"「([^」]*)」|\"([^\"\n]*)\"")
START_TAGS = frozenset({"任务开工", "任务继续", "任务修改", "Task Started", "Task Resumed", "Task Revised"})
EVENT_KINDS = frozenset({"task-assigned", "task-board", "stale-claim", "task-revised"})
DELIVERY_HEADINGS = ("## 交付方式", "## How to deliver", "## 如何完成")
# The <team-context> block names the team's shared deliverables directory.
_OUTPUTS_DIR = re.compile(r"^\s*-\s*(?:最终产物目录|Final deliverables directory)\s*[:：]\s*`([^`\n]+)`", re.M)


@dataclass
class Signal:
    """Work handed to this member: candidate task ids, most specific first."""

    kind: str  # start | task-assigned | task-board | stale-claim | task-revised | direct
    task_ids: list[str] = field(default_factory=list)
    title: str = ""
    body: str = ""  # the notice text with the header line removed (fallback brief)


def _plain(value: Any) -> Any:
    # Protocol values arrive frozen (mappingproxy / tuple).
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def input_text(content: HarnessInput) -> str:
    value = _plain(content.content)
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in value):
        return "\n\n".join(str(b.get("text") or "") for b in value)
    return json.dumps(value, ensure_ascii=False, default=str)


def outputs_dir(text: str) -> str | None:
    """The team's shared deliverables directory announced in ``<team-context>``, if this input has it."""
    m = _OUTPUTS_DIR.search(text)
    return m.group(1).strip() if m else None


def parse(text: str, *, in_team: bool) -> Signal | None:
    """Return the work this input hands over, or ``None`` when there is none.

    Outside a team (no join descriptor) an input without any team markup is a
    direct request and is passed through whole.
    """
    signals: list[Signal] = []
    for tag, attrs_raw, body_raw in _BLOCK.findall(text):
        attrs = dict(_ATTR.findall(attrs_raw))
        body = html.unescape(_NOTE.sub("", body_raw))
        signal = _block_signal(tag, attrs, body)
        if signal is not None:
            signals.append(signal)
    if signals:
        first = signals[0]
        for extra in signals[1:]:
            first.task_ids.extend(i for i in extra.task_ids if i not in first.task_ids)
        return first
    if not in_team and text.strip() and not _TEAM_MARKUP.search(text):
        return Signal(kind="direct", body=text.strip())
    return None


def _block_signal(tag: str, attrs: dict[str, str], body: str) -> Signal | None:
    header = _HEADER.match(body)
    label = header.group(1).strip() if header else ""
    if tag == "team-inbound":
        if label not in START_TAGS:
            return None  # chat, plan-mode starts ("[任务开工·计划阶段]"), reviews ...
        kind = "start"
    else:
        kind = html.unescape(attrs.get("kind", ""))
        if kind not in EVENT_KINDS:
            return None
    ids: list[str] = []
    if attrs.get("task_id"):
        ids.append(html.unescape(attrs["task_id"]))
    first_line, _, rest = body.partition("\n")
    title_match = _TITLE.search(first_line)
    title = next((g for g in title_match.groups() if g), "") if title_match else ""
    if kind in ("start", "task-assigned", "stale-claim"):
        after_label = first_line[header.end() :] if header else first_line
        id_match = _BRACKET_ID.search(after_label)
        if id_match and id_match.group(1) not in ids:
            ids.append(id_match.group(1))
    elif kind == "task-board":
        ids.extend(i for i in _BRACKET_ID.findall(body) if i not in ids)
    elif kind == "task-revised":
        ids.extend(i for i in _LINE_ID.findall(body) if i not in ids)
    if not ids:
        return None
    return Signal(kind=kind, task_ids=ids, title=title, body=_strip_delivery(rest).strip())


def _strip_delivery(body: str) -> str:
    """Drop the "how to submit" section: it addresses the team member, not the expert."""
    cut = min((body.find(h) for h in DELIVERY_HEADINGS if h in body), default=-1)
    return body[:cut] if cut >= 0 else body


@dataclass
class Upstream:
    title: str
    assignee: str
    text: str


MAX_UPSTREAM_CHARS = 20000


def brief(title: str, body: str, upstream: list[Upstream] | None = None) -> str:
    """The task description sent to the expert as the A2A message text."""
    parts = [f"# {title}" if title else "", body.strip()]
    if upstream:
        parts.append("## 上游交付")
        for item in upstream:
            head = f"### {item.title}" + (f"（{item.assignee}）" if item.assignee else "")
            text = item.text if len(item.text) <= MAX_UPSTREAM_CHARS else item.text[:MAX_UPSTREAM_CHARS] + "…"
            parts.append(f"{head}\n\n{text.strip() or '（无交付说明）'}")
    return "\n\n".join(p for p in parts if p)


SUMMARY_CHARS = 200
MAX_NOTE_CHARS = 60000


def deliverable_name(task_id: str, agent_id: str) -> str:
    """File name in the shared deliverables directory: members' outputs are told apart by name."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", task_id).strip("-.") or "task"
    if agent_id and agent_id not in stem:
        stem = f"{stem}-{agent_id}"
    return f"{stem[:80]}.md"


def completion(answer: str, result: dict[str, Any] | None, file: str | None = None) -> tuple[str, str]:
    """``(summary, note)`` for completing the task: one line, then the full delivery.

    With ``file`` (the delivery written to the team's deliverables directory) the note
    starts with its path, as WorkSwarm members hand over finished work."""
    lines = [ln.strip() for ln in answer.splitlines() if ln.strip()]
    line = next((ln for ln in lines if not ln.startswith("#")), lines[0].lstrip("#").strip() if lines else "")
    summary = " ".join(line.split())
    if len(summary) > SUMMARY_CHARS:
        summary = summary[: SUMMARY_CHARS - 1] + "…"
    note = answer.strip()
    if file:
        note = f"交付文件：`{file}`\n\n{note}"
    if result:
        note += "\n\n```json\n" + json.dumps(result, ensure_ascii=False, indent=1, default=str) + "\n```"
    if len(note) > MAX_NOTE_CHARS:
        note = note[:MAX_NOTE_CHARS] + "…"
    return summary or "（专家未返回正文）", note

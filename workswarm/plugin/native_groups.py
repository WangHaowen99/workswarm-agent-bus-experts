"""Saved expert teams as native WorkSwarm 专家团 (agent_group packages).

A team saved in the expert-bus service (contracts §4 /teams) becomes an
agent_group package so it shows in 专家管理 → 我的专家 → 专家团 and in the chat
input's group picker. The package holds only the ``leader`` template, whose
AGENT.md binds the team id: the leader runs the readiness check (check_team)
first and spawns the roster it returns (spawn_teammate, cli_agent agentbus),
so an offline member is replaced before anyone joins (contracts §6).

Members are deliberately not templates. This WorkSwarm registers a bound
group's members as a predefined roster at build_team even under scheduled
dispatch, so they would join before the readiness check, an offline one could
not be swapped out, the leader's spawn_teammate for them fails ("already
exists"), and in this build most of them started as native model members
instead of on the agentbus provider. ``build(with_members=True)`` still writes
one template per member (``runtime.provider_name = agentbus``,
``runtime.config.env.EXPERT_AGENT_ID = <agent_id>``) for a host whose binding
does not pre-register members.

Package ids are ``eb-<team id>``; README.md carries a digest of the generated
files so an unchanged team is not reinstalled. Pure functions here; the plugin
installs and removes packages through the Agent Server (agent_groups.*).
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

PREFIX = "eb-"
DIGEST = re.compile(r"<!-- expert-bus team=(\S+) digest=([0-9a-f]+) -->")
LEADER = "leader"
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{0,63}")


def package_id(team_id: str) -> str:
    return PREFIX + re.sub(r"[^a-z0-9-]+", "-", team_id.lower()).strip("-")


def members_of(team: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(station, member) in station order, each agent once, ids the package can use."""
    seen: set[str] = set()
    out = []
    for st in team.get("stations") or []:
        for m in st.get("members") or []:
            aid = str(m.get("agent_id") or "")
            if AGENT_ID.fullmatch(aid) and aid != LEADER and aid not in seen:
                seen.add(aid)
                out.append((str(st.get("station") or ""), m))
    return out


def leader_md(team: dict[str, Any], display_name: str) -> str:
    roster = "、".join(f"{st}·{m.get('display_name') or m['agent_id']}" for st, m in members_of(team))
    return (f"# {display_name} · 团队负责人\n\n"
            f"本专家团由 expert-bus 保存，专家团 id `{team['id']}`，成员是 Agent Bus 上的在线专家：{roster}。\n\n"
            "用户在这个专家团里提出的任务，都按「二、已有专家团」执行。**不要调用 explore_team**：这个团已经探索并保存过，"
            "要做的是检查它现在是否就绪。\n\n"
            f"1. 第一步调用 `check_team(team=\"{team['id']}\", goal=<用户原话>)`，就绪检查以卡片显示，不要复述。\n"
            "2. `wait_check(check_id)`：返回里有 `plan_id` 时，编排图和「确认开工」按钮已显示在卡片里，只回复 `say` 这一句，"
            "结束本轮；这一轮不拉成员、不建任务。\n"
            "3. 对话里收到「确认开工」后调用 `start_plan(plan_id)`，照抄返回：对 `spawn` 每一项调用 `spawn_teammate`"
            "（同一轮发出，不用 `view_experts` / `spawn_expert`；离线成员已被替补，只拉入 `spawn` 里的专家），"
            "再一次 `create_task(tasks=<tasks>)`；只回复 `say` 这一句，结束本轮。修订和复核任务由系统加入任务板，不要自己建。\n")


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    elif isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build(team: dict[str, Any], experts: dict[str, dict[str, Any]], img_dir: Path, root: Path,
          display_name: str | None = None, with_members: bool = False) -> tuple[Path, str]:
    """Write the package for ``team`` under ``root``; return (package dir, digest)."""
    pid = package_id(team["id"])
    pkg = root / pid
    if pkg.exists():
        shutil.rmtree(pkg)
    name = display_name or str(team.get("name") or pid)
    members = members_of(team)

    # PNG: WorkSwarm inlines package SVGs only up to 64 KB, and the Team-* faces are larger.
    def avatar(file_stem: str) -> bytes:
        f = img_dir / f"{file_stem}.png"
        return f.read_bytes() if f.is_file() else (img_dir / "teamleader.png").read_bytes()

    _write(pkg / "avatar.png", avatar("teamleader"))
    _write(pkg / "manifest.json", {
        "package_type": "agent_group", "name": pid,
        "display_name": {"zh": name, "en": name},
        "description": str(team.get("description") or ""),
        "instruction": "成员是 Agent Bus 上的在线专家；先做就绪检查，再按六个工位组队。",
        "agents": [LEADER, *([m["agent_id"] for _, m in members] if with_members else [])],
        "avatar": "avatar.png", "tags": ["expert-bus"], "category": "Agent Bus", "skills": [],
    })
    lead = pkg / "agents" / LEADER
    _write(lead / "manifest.json", {
        "package_type": "agent_template", "name": LEADER,
        "display_name": {"zh": "团队负责人", "en": "Team Leader"},
        "description": "做就绪检查，拉入在线专家并按工位派任务。",
        "avatar": "avatar.png", "persona": {"dir": "persona"},
    })
    _write(lead / "avatar.png", avatar("teamleader"))
    _write(lead / "AGENT.md", leader_md(team, name))
    _write(lead / "persona" / "leader.md", f"# 团队负责人\n\n{name}的团队负责人：先用 check_team 检查专家团 `{team['id']}` 是否就绪"
                                            "（不调用 explore_team），再拉入专家、派任务、汇报进展，不做成员的工作。\n")
    for station, m in members if with_members else []:
        aid = m["agent_id"]
        info = experts.get(aid) or {}
        label = str(m.get("display_name") or info.get("display_name") or aid)
        duty = str(info.get("description") or "")
        mdir = pkg / "agents" / aid
        _write(mdir / "manifest.json", {
            "package_type": "agent_template", "name": aid,
            "display_name": {"zh": label, "en": label},
            "description": f"{station}工位：{duty}" if duty else f"{station}工位",
            "avatar": "avatar.png", "persona": {"dir": "persona"},
            "runtime": {"provider_name": "agentbus", "config": {"env": {"EXPERT_AGENT_ID": aid}}},
        })
        _write(mdir / "avatar.png", avatar(str(m.get("avatar") or info.get("avatar") or "teamleader")))
        _write(mdir / "persona" / f"{aid}.md",
               f"# {label}\n\n{station}工位。{duty}\n\n工作由 Agent Bus 上的专家 `{aid}` 完成。\n")
    digest = tree_digest(pkg)
    _write(pkg / "README.md", f"# {name}\n\n{team.get('description') or ''}\n\n由 expert-bus 从保存的专家团生成。\n\n"
                              f"<!-- expert-bus team={team['id']} digest={digest} -->\n")
    return pkg, digest


def tree_digest(pkg: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in pkg.rglob("*") if p.is_file() and p.name != "README.md"):
        h.update(str(f.relative_to(pkg)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def installed(groups_dir: Path) -> dict[str, tuple[str, str]]:
    """package id -> (team id, digest) for the expert-bus packages installed under ``groups_dir``."""
    out: dict[str, tuple[str, str]] = {}
    if not groups_dir.is_dir():
        return out
    for d in groups_dir.iterdir():
        readme = d / "README.md"
        if d.name.startswith(PREFIX) and readme.is_file():
            m = DIGEST.search(readme.read_text(encoding="utf-8", errors="replace"))
            if m:
                out[d.name] = (m.group(1), m.group(2))
    return out


def display_names(teams: list[dict[str, Any]]) -> dict[str, str]:
    """team id -> unique group display name (WorkSwarm rejects duplicates); oldest keeps the plain name."""
    out: dict[str, str] = {}
    used: set[str] = set()
    for t in sorted(teams, key=lambda t: str(t.get("created_at") or "")):
        name = str(t.get("name") or t["id"]).strip() or t["id"]
        if name in used:
            name = f"{name} · {t['id'][-4:]}"
        used.add(name)
        out[t["id"]] = name
    return out

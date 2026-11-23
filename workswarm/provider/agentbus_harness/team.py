"""Act on the team board as the member itself (``OPENJIUWEN_TEAM_JOIN``, member scope).

The team spawns a third-party provider member with a join descriptor in its
``env``. ``ExternalTeamClient`` opens the team database and messager with the
member's identity, so claiming and completing go through the same task manager
an in-process teammate uses and publish the same events (the scheduler sees the
completion, the leader gets the summary).

The board is the source of truth: a notice only names candidate tasks; a task
is worked on only while it is assigned to this member and pending (autonomous
dispatch, claimed first) or in progress.
"""

from __future__ import annotations

import contextlib
import logging
import os
from dataclasses import dataclass
from typing import Any
from collections.abc import AsyncIterator, Mapping

from .inputs import Signal, Upstream

logger = logging.getLogger(__name__)

TEAM_JOIN_ENV = "OPENJIUWEN_TEAM_JOIN"
PENDING, IN_PROGRESS, COMPLETED = "pending", "in_progress", "completed"


@dataclass(frozen=True)
class TeamTask:
    task_id: str
    title: str
    content: str
    status: str
    revision: int


@dataclass(frozen=True)
class Completion:
    ok: bool
    status: str = ""
    reason: str = ""


class TeamLink:
    """One connected ``ExternalTeamClient`` plus the few board operations this member needs."""

    def __init__(self, client: Any, descriptor: Any) -> None:
        self._client = client
        self._descriptor = descriptor

    @property
    def member_name(self) -> str:
        return str(self._descriptor.member_name)

    @property
    def team_name(self) -> str:
        return str(self._descriptor.team_name)

    @property
    def session_id(self) -> str:
        return str(self._descriptor.session_id)

    @property
    def autonomous(self) -> bool:
        return self._descriptor.dispatch_mode == "autonomous"

    @contextlib.contextmanager
    def _bound(self):  # type: ignore[no-untyped-def]
        # Task tables are per session: every call runs under the team session id.
        from openjiuwen.agent_teams.context import reset_session_id, set_session_id
        from openjiuwen.agent_teams.i18n import set_language

        set_language(self._descriptor.language)
        token = set_session_id(self.session_id)
        try:
            yield self._client._require_tasks()  # noqa: SLF001 - the client exposes no summary-aware complete
        finally:
            reset_session_id(token)

    async def _get(self, task_id: str) -> Any:
        with self._bound() as tasks:
            return await tasks.get(task_id)

    async def pick(self, signal: Signal) -> TeamTask | None:
        """The first named task that is still this member's work, claimed if needed."""
        for task_id in signal.task_ids:
            row = await self._get(task_id)
            if row is None or row.assignee != self.member_name:
                continue
            if row.status == PENDING and self.autonomous:
                with self._bound() as tasks:
                    claimed = await tasks.claim(task_id)
                if not claimed.ok:
                    logger.info("agentbus: claim of %s refused: %s", task_id, claimed.reason)
                    continue
                row = await self._get(task_id)
            if row is None or row.status != IN_PROGRESS:
                continue
            with self._bound() as tasks:
                # The brief is built from this revision: it counts as seen.
                await tasks.observe_revision(task_id, int(row.revision or 0))
            return TeamTask(
                task_id=row.task_id,
                title=row.title or "",
                content=row.content or "",
                status=row.status,
                revision=int(row.revision or 0),
            )
        return None

    async def next_assigned(self) -> TeamTask | None:
        """The next pending task assigned to this member (autonomous dispatch), claimed."""
        with self._bound() as tasks:
            rows = await tasks.list_tasks(status=PENDING)
        ids = [r.task_id for r in rows if r.assignee == self.member_name]
        return await self.pick(Signal(kind="task-board", task_ids=ids)) if ids else None

    async def upstream(self, task_id: str) -> list[Upstream]:
        """Completed direct dependencies with their full delivery (note, else summary)."""
        from openjiuwen.agent_teams.message_template import task_links

        with self._bound():
            rows, _downstream = await task_links(self._client._require_db(), task_id)  # noqa: SLF001
        return [
            Upstream(title=r.title or r.task_id, assignee=r.assignee or "", text=r.note or r.summary or "")
            for r in rows
            if r.status == COMPLETED
        ]

    async def complete(self, task: TeamTask, *, summary: str, note: str) -> Completion:
        row = await self._get(task.task_id)
        if row is None or row.assignee != self.member_name:
            return Completion(False, reason="task is no longer assigned to this member")
        if row.status != IN_PROGRESS:
            return Completion(False, status=row.status, reason=f"task is {row.status}")
        if int(row.revision or 0) != task.revision:
            # The edit notice follows as the next input and runs the task again.
            return Completion(
                False, status=row.status, reason=f"task was revised (r{task.revision} -> r{row.revision})"
            )
        with self._bound() as tasks:
            result = await tasks.complete(task.task_id, summary=summary, note=note)
        if not result.ok:
            return Completion(False, status=row.status, reason=str(result.reason or "complete refused"))
        settled = await self._get(task.task_id)
        return Completion(True, status=settled.status if settled is not None else COMPLETED)


    async def add_tasks(self, specs: list[dict[str, Any]]) -> list[str]:
        """Put the missing tasks of a taken branch on the board in one atomic batch; returns the ids added.

        Several members may report the same branch (two checks failing): tasks already on the board are
        skipped, so the call is idempotent. ``depended_by`` makes existing tasks (the editor's) wait."""
        missing = [s for s in specs if await self._get(str(s["task_id"])) is None]
        if not missing:
            return []
        from openjiuwen.agent_teams.schema.task import TaskGraphSpec

        batch = [
            TaskGraphSpec(
                title=str(s.get("title") or s["task_id"]),
                content=str(s.get("content") or ""),
                task_id=str(s["task_id"]),
                depends_on=tuple(s.get("depends_on") or ()),
                depended_by=tuple(s.get("depended_by") or ()),
                assignee=str(s.get("assignee") or "") or None,
            )
            for s in missing
        ]
        with self._bound() as tasks:
            result = await tasks.add_graph(batch)
        if not result.ok:
            raise RuntimeError(f"adding {[s['task_id'] for s in missing]} failed: {result.reason}")
        return [str(s["task_id"]) for s in missing]

    async def cancel(self, task_id: str) -> bool:
        with self._bound() as tasks:
            return await tasks.cancel(task_id) is not None

def descriptor_json(env: Mapping[str, str]) -> str:
    return env.get(TEAM_JOIN_ENV) or os.environ.get(TEAM_JOIN_ENV, "")


@contextlib.asynccontextmanager
async def open_team(env: Mapping[str, str]) -> AsyncIterator[TeamLink | None]:
    """Connect as the member named by the join descriptor; ``None`` outside a team."""
    raw = descriptor_json(env)
    if not raw:
        yield None
        return
    from openjiuwen.agent_teams.external.client import ExternalTeamClient
    from openjiuwen.agent_teams.external.descriptor import TeamJoinDescriptor

    descriptor = TeamJoinDescriptor.from_json(raw)
    client = ExternalTeamClient(descriptor)
    await client.connect()
    try:
        yield TeamLink(client, descriptor)
    finally:
        await client.close()

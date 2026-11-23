"""AgentBusHarness: a WorkSwarm team member whose work is done by an expert on the Agent Bus.

Per turn:

1. Only a task handoff is acted on (see ``inputs.py``); the first
   ``<team-context>`` announcement, chat and anything else end the turn quietly.
2. The team board (as this member) confirms the task is still ours, claims it
   under autonomous dispatch, and supplies title, content and the full
   deliveries of completed upstream tasks for the brief.
3. Gateway ``SendStreamingMessage`` to ``/a2a/agents/{agent_id}``; the stream
   profile maps onto reasoning / tool items / answer (``mapping.py``).
4. A broken stream or an unroutable call waits (at most ``failover_wait_s``)
   until the failed instance has left the registry, then retries once; the
   answer shows "实例 X 离线，已切到 Y" when the retry lands elsewhere.
5. The answer completes the task as this member (summary + full note).

Abort closes the stream: the Gateway has no CancelTask, so the remote expert
may run to its end unobserved.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections.abc import Callable

import httpx
from openjiuwen.harness_protocol import (
    AbortMode,
    ContentBlock,
    HarnessCapability,
    HarnessCard,
    HarnessContext,
    MessageRole,
    ProviderEvent,
    TurnError,
    TurnEventKind,
    TurnMessage,
    TurnResult,
    TurnStatus,
    TurnTermination,
    TurnTerminationKind,
)
from openjiuwen.harness_providers.base import PendingTurn, ProviderStartupError, SerializedTurnHarness, TurnTiming

from . import inputs
from .a2a import (Caller, GatewayError, TokenCache, UserTokenCache, online_instances, open_stream, request_body,
                  sse_frames)
from .config import AgentBusConfig
from .mapping import PROVIDER, Attempt, json_safe
from .team import Completion, TeamLink, TeamTask, descriptor_json, open_team

logger = logging.getLogger(__name__)

VERSION = "0.1.0"

AGENTBUS_CARD = HarnessCard(
    name="agentbus",
    implementation_version=VERSION,
    capabilities=frozenset({HarnessCapability.GRACEFUL_ABORT, HarnessCapability.FORCE_ABORT}),
)

TeamOpener = Callable[[dict[str, str]], "contextlib.AbstractAsyncContextManager[TeamLink | None]"]


@dataclass(frozen=True)
class _Job:
    """One expert call: ``scope`` prefixes every output and item id it produces."""

    scope: str
    brief: str
    metadata: dict[str, Any]
    title: str
    session: str


def _error(message: str, *, code: str, category: str, retryable: bool | None = None) -> TurnError:
    return TurnError(message=message[:500], code=code, category=category, retryable=retryable)


class AgentBusHarness(SerializedTurnHarness):
    card = AGENTBUS_CARD

    def __init__(self, config: AgentBusConfig, *, team_opener: TeamOpener | None = None) -> None:
        super().__init__()
        self._config = config  # no I/O until start()
        self._team_opener = team_opener or open_team
        self._agent_id = ""
        self._caller: Caller | None = None
        self._tokens: TokenCache | UserTokenCache | None = None
        self._http: httpx.AsyncClient | None = None
        self._call: asyncio.Task[Any] | None = None
        self._last_attempt: Attempt | None = None
        self._activity: asyncio.Task[None] | None = None
        self.instance: str | None = None  # last instance that served this member
        self.machine: str | None = None
        self._outputs_dir: str | None = None  # team deliverables directory, from <team-context>

    # -- lifecycle -----------------------------------------------------------

    def _env(self) -> dict[str, str]:
        return dict(self._config.env)

    def _validate_context(self, context: HarnessContext) -> None:
        super()._validate_context(context)
        if not self._config.resolve_agent_id(context.agent_name):
            raise ProviderStartupError(
                "no expert agent id",
                error=_error("expert agent id is not configured", code="AGENT_ID_MISSING", category="config"),
            )
        if not self._config.caller_config:
            raise ProviderStartupError(
                "AGENTBUS_CALLER_CONFIG is not set",
                error=_error(
                    "Agent Bus caller config is not configured", code="CALLER_CONFIG_MISSING", category="config"
                ),
            )

    async def _open_session(self, context: HarnessContext) -> str | None:
        self._agent_id = self._config.resolve_agent_id(context.agent_name)
        try:
            self._caller = Caller.load(self._config.caller_config)
        except (OSError, ValueError, KeyError) as exc:
            raise ProviderStartupError(
                f"cannot read caller config: {type(exc).__name__}: {exc}",
                error=_error("Agent Bus caller config is unreadable", code="CALLER_CONFIG_INVALID", category="config"),
            ) from exc
        if self._config.user_login:
            try:
                self._tokens = UserTokenCache.shared(self._config.user_login)
            except (OSError, ValueError) as exc:
                raise ProviderStartupError(
                    f"cannot read user login: {type(exc).__name__}: {exc}",
                    error=_error("Agent Bus user login is unreadable", code="USER_LOGIN_INVALID", category="config"),
                ) from exc
        else:
            self._tokens = TokenCache(self._caller)
        self._http = httpx.AsyncClient(
            trust_env=False, timeout=httpx.Timeout(30.0, connect=self._config.connect_timeout_s)
        )
        return f"agentbus-{self._agent_id}-{uuid.uuid4().hex[:8]}"

    async def _close_session(self) -> None:
        call, self._call = self._call, None
        if call is not None and not call.done():
            call.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await call
        activity, self._activity = self._activity, None
        if activity is not None:  # let the last "idle" report out before the client closes
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(activity), 3)
        http, self._http = self._http, None
        if http is not None:
            await http.aclose()

    # -- turn ----------------------------------------------------------------

    async def _execute_turn(self, turn: PendingTurn) -> tuple[TurnEventKind, TurnResult]:
        timing = TurnTiming()
        text = inputs.input_text(turn.content)
        self._outputs_dir = inputs.outputs_dir(text) or self._outputs_dir
        signal = inputs.parse(text, in_team=bool(descriptor_json(self._config.env)))
        if signal is None:
            logger.info("agentbus %s: not a task handoff, ignored: %.160r", self._agent_id, text)
            return self._finished(timing, text, "", ignored="not a task handoff")
        async with contextlib.AsyncExitStack() as stack:
            try:
                team = await stack.enter_async_context(self._team_opener(self._env()))
                task = await team.pick(signal) if team is not None else None
            except Exception as exc:  # noqa: BLE001 - the board is unreachable or refused
                return self._team_failure(timing, text, exc)
            if team is not None and task is None:
                logger.info("agentbus %s: none of %s is open for this member", self._agent_id, signal.task_ids)
                return self._finished(timing, text, "", ignored="no task of this member is open")
            return await self._work(turn, timing, text, signal, team, task)

    async def _work(
        self,
        turn: PendingTurn,
        timing: TurnTiming,
        text: str,
        signal: inputs.Signal,
        team: TeamLink | None,
        task: TeamTask | None,
    ) -> tuple[TurnEventKind, TurnResult]:
        answers: list[str] = []
        completions: list[dict[str, Any]] = []
        attempt: Attempt | None = None
        for index in itertools.count(1):
            try:
                job = await self._job(turn, index, signal, team, task)
            except Exception as exc:  # noqa: BLE001
                return self._team_failure(timing, text, exc)
            if turn.abort_requested:
                return self._aborted(turn, timing, text, attempt)
            outcome = await self._call_expert(turn, job)
            if outcome is None:
                return self._aborted(turn, timing, text, self._last_attempt)
            attempt, error = outcome
            if error is not None:
                if turn.abort_requested:
                    return self._aborted(turn, timing, text, attempt)
                return self._failed(
                    timing,
                    text,
                    attempt,
                    _error(
                        f"expert {self._agent_id}: {error.message}",
                        code=error.code,
                        category=error.category,
                        retryable=error.retryable,
                    ),
                )
            snapshot = attempt.snapshot()
            if snapshot is not None:
                await self._emit(snapshot.payload, turn=turn)
            answers.append(attempt.text)
            if team is None or task is None:
                break
            done = await self._complete(turn, team, task, attempt)
            completions.append({"task_id": task.task_id, "ok": done.ok, "status": done.status, "reason": done.reason})
            # A native autonomous teammate goes on to its next assigned task itself; its own
            # completion does not wake it (self events are filtered), so neither would this member.
            if not (done.ok and team.autonomous) or turn.abort_requested:
                break
            try:
                task = await team.next_assigned()
            except Exception:  # noqa: BLE001 - the work done so far stands
                logger.exception("agentbus: looking for the next task failed")
                task = None
            if task is None:
                break
        return self._finished(
            timing,
            text,
            "\n\n".join(a for a in answers if a),
            attempt=attempt,
            completion=completions[0] if len(completions) == 1 else (completions or None),
        )

    async def _job(
        self, turn: PendingTurn, index: int, signal: inputs.Signal, team: TeamLink | None, task: TeamTask | None
    ) -> _Job:
        context = self._context
        if team is not None and task is not None:
            brief = inputs.brief(task.title, task.content, await team.upstream(task.task_id))
            title = task.title
        elif signal.kind == "direct":
            brief, title = signal.body, signal.body.splitlines()[0] if signal.body else ""
        else:
            brief, title = inputs.brief(signal.title, signal.body), signal.title
        metadata = {
            "session": context.host_session_id if context else "",
            "team": team.team_name if team else "",
            "member": team.member_name if team else (context.agent_name if context else ""),
            "task_id": task.task_id if task else "",
        }
        session = team.session_id if team is not None else (context.host_session_id if context else "")
        return _Job(
            scope=turn.turn_id if index == 1 else f"{turn.turn_id}.{index}",
            brief=brief,
            metadata={k: v for k, v in metadata.items() if v},
            title=title[:60],
            session=session,
        )

    def _write_deliverable(self, task: TeamTask, answer: str) -> str | None:
        """Put the answer in the team's deliverables directory; the leader and the 产物 pane read it there."""
        if not self._outputs_dir or not answer.strip():
            return None
        try:
            folder = Path(self._outputs_dir)
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / inputs.deliverable_name(task.task_id, self._agent_id)
            path.write_text(f"# {task.title or task.task_id}\n\n{answer.strip()}\n", encoding="utf-8")
            return str(path)
        except OSError:
            logger.warning("agentbus: cannot write the deliverable of %s", task.task_id, exc_info=True)
            return None

    async def _complete(self, turn: PendingTurn, team: TeamLink, task: TeamTask, attempt: Attempt) -> Completion:
        file = self._write_deliverable(task, attempt.text)
        summary, note = inputs.completion(attempt.text, attempt.result, file)
        try:
            done = await team.complete(task, summary=summary, note=note)
        except Exception as exc:  # noqa: BLE001 - keep the answer; the task stays open on the board
            logger.exception("agentbus: completing %s failed", task.task_id)
            done = Completion(False, reason=f"{type(exc).__name__}: {exc}")
        await self._emit(
            ProviderEvent(
                provider=PROVIDER,
                event_type="task.complete",
                schema_version="1",
                payload=json_safe(
                    {"task_id": task.task_id, "ok": done.ok, "status": done.status, "reason": done.reason}
                ),
            ),
            turn=turn,
        )
        if not done.ok:
            logger.warning("agentbus: task %s not completed: %s", task.task_id, done.reason)
        return done

    def _team_failure(self, timing: TurnTiming, text: str, exc: Exception) -> tuple[TurnEventKind, TurnResult]:
        logger.error("agentbus: team board unavailable: %s: %s", type(exc).__name__, exc)
        return self._failed(
            timing,
            text,
            None,
            _error(f"team board unavailable: {type(exc).__name__}: {exc}", code="TEAM_UNAVAILABLE", category="config"),
        )

    async def _call_expert(self, turn: PendingTurn, job: _Job) -> tuple[Attempt, GatewayError | None] | None:
        """Run the call in its own task so an abort can stop it; ``None`` when it was stopped."""
        call = asyncio.create_task(self._run_expert(turn, job), name="agentbus_expert_call")
        self._call = call
        try:
            await asyncio.wait({call})
        except asyncio.CancelledError:
            call.cancel()
            raise
        finally:
            self._call = None
        return None if call.cancelled() else call.result()

    async def _run_expert(self, turn: PendingTurn, job: _Job) -> tuple[Attempt, GatewayError | None]:
        attempt = Attempt(turn_id=job.scope)
        while True:
            self._last_attempt = attempt
            try:
                error = await self._attempt(turn, attempt, job)
            finally:
                if attempt.instance:
                    self.instance, self.machine = attempt.instance, attempt.machine
                    self._report_activity(attempt.instance, busy=False, job=job)
            if error is None or not error.retryable or attempt.number > 1 or turn.abort_requested:
                return attempt, error
            old = attempt.instance
            await self._emit(
                ProviderEvent(
                    provider=PROVIDER,
                    event_type="failover.wait",
                    schema_version="1",
                    payload=json_safe({"instance": old, "code": error.code}),
                ),
                turn=turn,
            )
            await self._await_failover(old)
            attempt = Attempt(turn_id=job.scope, number=attempt.number + 1, replaces=old)

    async def _attempt(self, turn: PendingTurn, attempt: Attempt, job: _Job) -> GatewayError | None:
        assert self._http is not None and self._caller is not None and self._tokens is not None
        timeout = httpx.Timeout(self._config.read_idle_timeout_s, connect=self._config.connect_timeout_s)
        try:
            response = await open_stream(
                self._http,
                self._caller,
                self._tokens,
                self._agent_id,
                request_body(job.brief, job.metadata),
                timeout=timeout,
            )
        except GatewayError as exc:
            return exc
        except httpx.HTTPError as exc:
            return GatewayError(f"Gateway unreachable: {type(exc).__name__}", code=type(exc).__name__, retryable=True)
        try:
            async for frame in sse_frames(response):
                known = attempt.instance
                for mapped in attempt.consume(frame):
                    await self._emit(mapped.payload, turn=turn, item_id=mapped.item_id)
                if attempt.instance and attempt.instance != known:
                    self._report_activity(attempt.instance, busy=True, job=job)
                if attempt.done:
                    break
        except (httpx.HTTPError, httpx.StreamError) as exc:
            logger.info("agentbus: stream of %s broke: %s", self._agent_id, type(exc).__name__)
            if not attempt.has_answer:
                return GatewayError(
                    f"expert stream broke: {type(exc).__name__}",
                    code="STREAM_LOST",
                    retryable=True,
                    category="network_timeout",
                )
        finally:
            await response.aclose()
        return attempt.failure()

    def _report_activity(self, instance: str, *, busy: bool, job: _Job) -> None:
        """Tell the expert-bus service which instance works on what (its only busy/load source).

        Best effort and ordered: posts run one after another in the background
        and a failure is only logged.
        """
        http, url = self._http, self._config.service_url
        if http is None or not url:
            return
        previous = self._activity
        body = {"instance_id": instance, "busy": busy, "session_id": job.session or None, "task_title": job.title}

        async def post() -> None:
            if previous is not None:
                with contextlib.suppress(BaseException):
                    await previous
            try:
                response = await http.post(f"{url}/api/activity", json=body, timeout=2)
                if response.status_code >= 400:
                    logger.debug("agentbus: activity report HTTP %s", response.status_code)
            except (httpx.HTTPError, RuntimeError) as exc:  # RuntimeError: client closed during shutdown
                logger.debug("agentbus: activity report failed: %s", type(exc).__name__)

        self._activity = asyncio.create_task(post(), name="agentbus_activity")

    async def _await_failover(self, old: str | None) -> None:
        """Wait until the Gateway can route elsewhere, at most ``failover_wait_s``.

        Ready when an instance is online and the failed one is gone from the
        registry (or, with the failed instance unknown, once the online set
        changes or something comes online after none was).
        """
        assert self._http is not None and self._caller is not None
        deadline = time.monotonic() + self._config.failover_wait_s
        first: set[str] | None = None
        while deadline - time.monotonic() > 0:
            online = await online_instances(self._http, self._caller, self._config.service_url, self._agent_id)
            if online is not None:
                first = online if first is None else first
                if online and (old not in online if old else (not first or online != first)):
                    return
            await asyncio.sleep(min(self._config.probe_interval_s, max(0.0, deadline - time.monotonic())))

    async def _interrupt_turn(self, turn: PendingTurn, mode: AbortMode) -> None:
        _ = turn, mode
        call = self._call
        if call is not None and not call.done():
            call.cancel()  # stops reading; the finally in _attempt closes the stream

    # -- results -------------------------------------------------------------

    def _common(self, timing: TurnTiming, text: str, answer: str, provider_data: dict[str, Any]) -> dict[str, Any]:
        elapsed = max(0.0, time.monotonic() - timing.started_monotonic)
        messages = [
            TurnMessage(
                message_id=f"user-{uuid.uuid4().hex[:12]}",
                role=MessageRole.USER,
                content=(ContentBlock(block_id="b0", kind="text", content=text),),
            )
        ]
        if answer:
            messages.append(
                TurnMessage(
                    message_id=f"assistant-{uuid.uuid4().hex[:12]}",
                    role=MessageRole.ASSISTANT,
                    content=(ContentBlock(block_id="b0", kind="text", content=answer),),
                )
            )
        return {
            "messages": tuple(messages),
            "final_output": answer,
            "started_at": timing.started_at,
            # monotonic: the wall clock may step back mid-turn, and completed_at < started_at is rejected
            "completed_at": timing.started_at + elapsed,
            "duration_ms": int(elapsed * 1000),
            "provider_data": json_safe({"agent_id": self._agent_id, **provider_data}),
        }

    @staticmethod
    def _attempt_data(attempt: Attempt | None) -> dict[str, Any]:
        if attempt is None:
            return {}
        return {
            "attempts": attempt.number,
            "instance": attempt.instance,
            "machine": attempt.machine,
            "remote_task_id": attempt.remote_task_id,
            "tool_calls": attempt.tool_calls,
            "result": attempt.result,
        }

    def _finished(
        self,
        timing: TurnTiming,
        text: str,
        answer: str,
        *,
        ignored: str | None = None,
        attempt: Attempt | None = None,
        completion: dict[str, Any] | None = None,
    ) -> tuple[TurnEventKind, TurnResult]:
        data = {"ignored": ignored} if ignored else {**self._attempt_data(attempt), "completion": completion}
        return TurnEventKind.FINISHED, TurnResult(
            status=TurnStatus.COMPLETED, stop_reason="completed", **self._common(timing, text, answer, data)
        )

    def _failed(
        self,
        timing: TurnTiming,
        text: str,
        attempt: Attempt | None,
        error: TurnError,
    ) -> tuple[TurnEventKind, TurnResult]:
        return TurnEventKind.FAILED, TurnResult(
            status=TurnStatus.FAILED,
            error=error,
            **self._common(timing, text, attempt.text if attempt else "", self._attempt_data(attempt)),
        )

    def _aborted(
        self,
        turn: PendingTurn,
        timing: TurnTiming,
        text: str,
        attempt: Attempt | None,
    ) -> tuple[TurnEventKind, TurnResult]:
        kind = TurnTerminationKind.HARNESS_STOP if turn.stop_requested else TurnTerminationKind.USER_ABORT
        return TurnEventKind.ABORTED, TurnResult(
            status=TurnStatus.INTERRUPTED,
            termination=TurnTermination(kind=kind, message="expert stream closed; the remote call is not cancelled"),
            **self._common(timing, text, attempt.text if attempt else "", self._attempt_data(attempt)),
        )


__all__ = ["AGENTBUS_CARD", "AgentBusHarness", "VERSION"]

"""Translate Gateway SSE frames (expert-bus stream profile v1) into HarnessProtocol observations.

One protocol Turn may span two expert calls (an attempt and its failover
retry); every id carries the attempt number so the retry never collides with
what the first attempt already emitted.

Profile events ride in WORKING status updates as one data part:
``reasoning`` / ``text`` deltas, ``tool_start`` / ``tool_end``, ``phase``.
The final answer is the ``answer`` artifact (text part + optional
``{"type": "result", ...}`` data part). Unknown types are ignored.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from openjiuwen.harness_protocol import (
    ItemEventKind,
    ItemLifecycleEvent,
    OutputChannel,
    OutputEvent,
    OutputKind,
    OutputOperation,
    ProviderEvent,
)

from .a2a import GatewayError, rpc_error

PROVIDER = "agentbus"
MAX_TOOL_RESULT_CHARS = 20000
COMPLETED = "TASK_STATE_COMPLETED"
TERMINAL_STATES = frozenset(
    {
        COMPLETED,
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_CANCELLED",
        "TASK_STATE_REJECTED",
        "TASK_STATE_INPUT_REQUIRED",
        "TASK_STATE_AUTH_REQUIRED",
    }
)
SWITCH_LINE = "实例 {old} 离线，已切到 {new}"
QUERY_LINE = "连接中断，正在查询原调用，不会重做"
WAIT_LINES = {
    "upstream": "等上游完成",
    "paused": "已暂停，等你继续",
    "review": "复核仍不通过，等你审阅",
    "offline": "专家已下线，等你在卡片上换人",
}


def notice(output_id: str, line: str) -> Mapped:
    """A one-line status in the member's answer (waiting, querying)."""
    return Mapped(
        OutputEvent(
            output_id=output_id,
            kind=OutputKind.TEXT,
            content=line + "\n\n",
            operation=OutputOperation.DELTA,
            channel=OutputChannel.ANSWER,
        )
    )


def json_safe(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…[truncated]"


@dataclass
class Mapped:
    payload: Any
    item_id: str | None = None


@dataclass
class Attempt:
    """One expert call; ``replaces`` is the instance of the failed attempt before it."""

    turn_id: str
    number: int = 1
    replaces: str | None = None
    instance: str | None = None
    machine: str | None = None
    model: str | None = None
    remote_task_id: str | None = None
    state: str | None = None
    state_text: str = ""
    answer: list[str] = field(default_factory=list)
    final_text: str | None = None
    result: dict[str, Any] | None = None
    error: GatewayError | None = None
    tool_calls: int = 0

    @property
    def answer_id(self) -> str:
        return f"{self.turn_id}:a{self.number}"

    @property
    def done(self) -> bool:
        return self.error is not None or self.state in TERMINAL_STATES

    @property
    def has_answer(self) -> bool:
        return self.final_text is not None

    @property
    def text(self) -> str:
        return self.final_text if self.final_text is not None else "".join(self.answer)

    def consume(self, frame: dict[str, Any]) -> list[Mapped]:
        if "error" in frame and "result" not in frame:
            self.error = rpc_error(frame["error"])
            return []
        result = frame.get("result")
        if not isinstance(result, dict):
            return []
        if isinstance(result.get("task"), dict):
            task = result["task"]
            self.remote_task_id = str(task.get("id") or "") or self.remote_task_id
            for artifact in task.get("artifacts") or []:
                self._artifact(artifact)
            return self._status(task.get("status"))
        if isinstance(result.get("statusUpdate"), dict):
            update = result["statusUpdate"]
            self.remote_task_id = str(update.get("taskId") or "") or self.remote_task_id
            return self._status(update.get("status"))
        if isinstance(result.get("artifactUpdate"), dict):
            update = result["artifactUpdate"]
            self._artifact(update.get("artifact"), append=bool(update.get("append")))
            return []
        if isinstance(result.get("message"), dict) or result.get("role") == "ROLE_AGENT":
            # A direct message reply (no task): its text is the whole answer.
            message = result.get("message") if isinstance(result.get("message"), dict) else result
            self.final_text = "".join(p.get("text", "") for p in message.get("parts", []) if isinstance(p, dict))
            self.state = COMPLETED
        return []

    def _status(self, status: Any) -> list[Mapped]:
        if not isinstance(status, dict):
            return []
        state = status.get("state")
        parts = (status.get("message") or {}).get("parts") or []
        mapped: list[Mapped] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            data = part.get("data")
            if isinstance(data, dict) and data.get("type"):
                mapped.extend(self._event(data))
            elif state in TERMINAL_STATES and isinstance(part.get("text"), str):
                self.state_text += part["text"]
        if state:
            self.state = str(state)
        return mapped

    def _artifact(self, artifact: Any, *, append: bool = False) -> None:
        if not isinstance(artifact, dict) or artifact.get("name") not in (None, "answer"):
            return
        text = "".join(
            p["text"] for p in artifact.get("parts") or [] if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
        self.final_text = (self.final_text or "") + text if append else text
        for part in artifact.get("parts") or []:
            data = part.get("data") if isinstance(part, dict) else None
            if isinstance(data, dict) and data.get("type") == "result":
                self.result = {k: v for k, v in data.items() if k != "type"}

    def _event(self, event: dict[str, Any]) -> list[Mapped]:
        kind = event.get("type")
        if kind in ("reasoning", "text"):
            delta = str(event.get("delta") or "")
            if not delta:
                return []
            if kind == "text":
                self.answer.append(delta)
                return [
                    Mapped(
                        OutputEvent(
                            output_id=self.answer_id,
                            kind=OutputKind.TEXT,
                            content=delta,
                            operation=OutputOperation.DELTA,
                            channel=OutputChannel.ANSWER,
                        )
                    )
                ]
            return [
                Mapped(
                    OutputEvent(
                        output_id=f"{self.turn_id}:r{self.number}",
                        kind=OutputKind.TEXT,
                        content=delta,
                        operation=OutputOperation.DELTA,
                        channel=OutputChannel.REASONING,
                    )
                )
            ]
        if kind == "tool_start":
            self.tool_calls += 1
            args = event.get("args")
            return [
                Mapped(
                    ItemLifecycleEvent(
                        kind=ItemEventKind.STARTED,
                        item_type="tool",
                        data={
                            "name": str(event.get("name") or ""),
                            "arguments": json_safe(args if args is not None else {}),
                        },
                    ),
                    item_id=self._tool_id(event),
                )
            ]
        if kind == "tool_end":
            result = event.get("result")
            result = clip(result, MAX_TOOL_RESULT_CHARS) if isinstance(result, str) else json_safe(result)
            return [
                Mapped(
                    ItemLifecycleEvent(
                        kind=ItemEventKind.COMPLETED,
                        item_type="tool",
                        data={
                            "tool_name": str(event.get("name") or ""),
                            "result": result,
                            "ok": event.get("ok") is not False,
                        },
                    ),
                    item_id=self._tool_id(event),
                )
            ]
        if kind == "phase":
            name = str(event.get("name") or "")
            mapped = [
                Mapped(
                    ProviderEvent(
                        provider=PROVIDER, event_type=f"phase.{name}", schema_version="1", payload=json_safe(event)
                    )
                )
            ]
            if name == "start":
                self.instance = str(event.get("instance") or "") or None
                self.machine = str(event.get("machine") or "") or None
                self.model = str(event.get("model") or "") or self.model
                if self.replaces and self.instance and self.instance != self.replaces:
                    line = SWITCH_LINE.format(old=self.replaces, new=self.instance)
                    mapped.append(
                        Mapped(
                            OutputEvent(
                                output_id=f"{self.turn_id}:switch{self.number}",
                                kind=OutputKind.TEXT,
                                content=line + "\n\n",
                                operation=OutputOperation.DELTA,
                                channel=OutputChannel.ANSWER,
                            )
                        )
                    )
            return mapped
        return []

    def _tool_id(self, event: dict[str, Any]) -> str:
        return f"{self.turn_id}:{self.number}:{event.get('id') or event.get('name') or 'tool'}"

    def snapshot(self) -> Mapped | None:
        """The artifact text as an answer snapshot when it is not just the streamed deltas."""
        if self.final_text is None or self.final_text == "".join(self.answer):
            return None
        return Mapped(
            OutputEvent(
                output_id=self.answer_id,
                kind=OutputKind.TEXT,
                content=self.final_text,
                operation=OutputOperation.SNAPSHOT,
                channel=OutputChannel.ANSWER,
            )
        )

    def failure(self) -> GatewayError | None:
        """Why this attempt did not produce an answer, or ``None`` when it did."""
        if self.error is not None:
            return self.error
        if self.state == COMPLETED or (self.has_answer and self.state not in TERMINAL_STATES):
            return None
        if self.state is None or self.state not in TERMINAL_STATES:
            return GatewayError(
                "expert stream ended before the answer", code="STREAM_LOST", retryable=True, category="network_timeout"
            )
        detail = self.state_text.strip()
        if self.state == "TASK_STATE_REJECTED":
            # The host rejects when every slot of the chosen instance is busy.
            return GatewayError(
                detail or "expert rejected the call",
                code="EXPERT_REJECTED",
                retryable="BUSY" in detail.upper(),
                category="rate_limited",
            )
        return GatewayError(
            detail or f"expert ended in {self.state}",
            code=self.state.removeprefix("TASK_STATE_"),
            retryable=False,
            category="provider_error",
        )

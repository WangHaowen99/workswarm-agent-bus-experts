"""In-process fan-out for /api/events (SSE)."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from collections.abc import AsyncIterator

from .config import iso

Event = tuple[int, str, dict[str, Any]]


class EventBus:
    def __init__(self, queue_size: int = 2000) -> None:
        self._subs: set[asyncio.Queue[Event]] = set()
        self._size = queue_size
        self.seq = 0

    def publish(self, kind: str, data: dict[str, Any]) -> None:
        self.seq += 1
        item = (self.seq, kind, {"at": iso(time.time()), **data})
        for q in list(self._subs):
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:  # a stalled client loses events, never blocks the service
                pass

    def open(self) -> asyncio.Queue[Event]:
        q: asyncio.Queue[Event] = asyncio.Queue(self._size)
        self._subs.add(q)
        return q

    def close(self, q: asyncio.Queue[Event]) -> None:
        self._subs.discard(q)

    async def sse(self, kinds: set[str] | None = None, keepalive: float = 15.0) -> AsyncIterator[str]:
        """`kinds` filters by full kind (`explore.event`) or prefix (`instance`)."""
        q = self.open()
        try:
            yield ": expert-bus events\n\n"
            while True:
                try:
                    seq, kind, data = await asyncio.wait_for(q.get(), timeout=keepalive)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if kinds and kind not in kinds and kind.split(".")[0] not in kinds:
                    continue
                yield f"id: {seq}\nevent: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        finally:
            self.close(q)

"""A deterministic demo role used to prove the streaming chain end to end."""
from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from . import Role


class DemoRole(Role):
    async def run(self, user_input: str, metadata: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "phase", "name": "start"}
        for chunk in ("先确认要回答的问题，", "再查一下数据。"):
            yield {"type": "reasoning", "delta": chunk}
            await asyncio.sleep(0.2)
        yield {"type": "tool_start", "id": "t1", "name": "echo", "args": {"q": user_input[:80]}}
        await asyncio.sleep(0.3)
        yield {"type": "tool_end", "id": "t1", "name": "echo", "ok": True, "result": user_input[:80]}
        answer = ""
        for chunk in ("收到：", user_input[:40], "。"):
            answer += chunk
            yield {"type": "text", "delta": chunk}
            await asyncio.sleep(0.15)
        yield {"type": "final", "text": answer, "result": {"echo": user_input[:80]}}


def create(config: dict[str, Any]) -> Role:
    return DemoRole(agent_id=config.get("agent_id", "demo-expert"), display_name="演示专家",
                    description="回显输入，用于验证流式链路。",
                    skills=[{"id": "echo", "name": "回显", "description": "原样返回输入"}])

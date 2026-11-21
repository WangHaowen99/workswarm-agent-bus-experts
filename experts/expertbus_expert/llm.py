"""OpenAI-compatible streaming chat with a light tool-calling loop, as stream-profile events.

Settings come from ~/.config/expert-bus/models.env (MODEL_BASE_URL, MODEL_API_KEY,
MODEL_NAME); EXPERT_MODEL or --model overrides the model name. The key is never
logged or put into an event. Model traffic uses the system proxy (trust_env).
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import httpx

CONNECT_RETRY_DELAYS = (2.0, 5.0, 10.0)  # seconds before each retry of a request whose connection failed
MODELS_ENV = Path(os.environ.get("EXPERT_BUS_MODELS_ENV", Path.home() / ".config/expert-bus/models.env"))


class ModelError(RuntimeError):
    pass


@dataclass
class ModelSettings:
    base_url: str
    api_key: str
    model: str
    thinking_params: bool = False   # provider accepts enable_thinking / thinking_budget (DashScope-compatible)

    @classmethod
    def load(cls, model: str | None = None, path: Path = MODELS_ENV) -> "ModelSettings":
        env: dict[str, str] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip().removeprefix("export ").strip()] = v.strip().strip('"').strip("'")
        for k in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME"):
            env[k] = os.environ.get(k, env.get(k, ""))
        missing = [k for k in ("MODEL_BASE_URL", "MODEL_API_KEY") if not env.get(k)]
        if missing:
            raise ModelError(f"model settings missing: {', '.join(missing)} ({path})")
        name = model or os.environ.get("EXPERT_MODEL") or env.get("MODEL_NAME") or "deepseek-v4.1-flash"
        base = env["MODEL_BASE_URL"].rstrip("/")
        flag = os.environ.get("EXPERT_THINKING_PARAMS")
        thinking = flag == "1" if flag in ("0", "1") else ("aliyuncs.com" in base or "dashscope" in base)
        return cls(base_url=base, api_key=env["MODEL_API_KEY"], model=name, thinking_params=thinking)

    def __repr__(self) -> str:  # keep the key out of logs and tracebacks
        return f"ModelSettings(base_url={self.base_url!r}, model={self.model!r})"


class ChatModel:
    def __init__(self, settings: ModelSettings) -> None:
        self.settings = settings
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(connect=15, read=120, write=30, pool=30),
                                        trust_env=True)

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                     temperature: float = 0.3, max_tokens: int = 2000,
                     thinking: int | None = None) -> AsyncIterator[tuple[str, Any]]:
        """Yield ("reasoning", str) / ("text", str) / ("tool_calls", [..]) / ("done", {finish, usage}).

        ``thinking``: None = provider default, 0 = no reasoning, N = reasoning budget in tokens
        (only sent when the provider supports it)."""
        body: dict[str, Any] = {"model": self.settings.model, "messages": messages, "stream": True,
                                "temperature": temperature, "max_tokens": max_tokens,
                                "stream_options": {"include_usage": True}}
        if tools:
            body["tools"] = tools
        if thinking is not None and self.settings.thinking_params:
            if thinking <= 0:
                body["enable_thinking"] = False
            else:
                body["thinking_budget"] = thinking
        calls: dict[int, dict[str, str]] = {}
        finish, usage = None, None
        headers = {"Authorization": "Bearer " + self.settings.api_key}
        for attempt in range(len(CONNECT_RETRY_DELAYS) + 1):
            started = False
            try:
                async with self.client.stream("POST", self.settings.base_url + "/chat/completions", json=body,
                                              headers=headers) as resp:
                    started = True
                    if resp.status_code != 200:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:300]
                        raise ModelError(f"model HTTP {resp.status_code}: {detail}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        chunk = json.loads(data)
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if delta.get("reasoning_content"):
                                yield "reasoning", delta["reasoning_content"]
                            if delta.get("content"):
                                yield "text", delta["content"]
                            for tc in delta.get("tool_calls") or []:
                                slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                                slot["id"] = tc.get("id") or slot["id"]
                                fn = tc.get("function") or {}
                                slot["name"] += fn.get("name") or ""
                                slot["arguments"] += fn.get("arguments") or ""
                            finish = choice.get("finish_reason") or finish
                break
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # the connection never opened (proxy or network blip): nothing was streamed yet, so retry
                if started or attempt == len(CONNECT_RETRY_DELAYS):
                    raise
                await asyncio.sleep(CONNECT_RETRY_DELAYS[attempt])
        if calls:
            yield "tool_calls", [calls[k] for k in sorted(calls)]
        yield "done", {"finish": finish, "usage": usage}

    async def aclose(self) -> None:
        await self.client.aclose()


class Coalescer:
    """Merge tiny deltas so the Gateway carries tens, not hundreds, of frames."""

    def __init__(self, kind: str, min_chars: int = 24, max_wait: float = 0.25) -> None:
        self.kind, self.min_chars, self.max_wait = kind, min_chars, max_wait
        self.buf, self.last = "", time.monotonic()

    def push(self, delta: str) -> dict[str, Any] | None:
        self.buf += delta
        if len(self.buf) >= self.min_chars or time.monotonic() - self.last >= self.max_wait or "\n" in delta:
            return self.flush()
        return None

    def flush(self) -> dict[str, Any] | None:
        if not self.buf:
            return None
        out, self.buf, self.last = {"type": self.kind, "delta": self.buf}, "", time.monotonic()
        return out


async def run_agent(model: ChatModel, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                    call_tool: Callable[[str, dict[str, Any]], tuple[bool, dict[str, Any]]],
                    summarize: Callable[[str, dict[str, Any]], str], for_model: Callable[[dict[str, Any]], str],
                    max_iters: int = 4, temperature: float = 0.3, max_tokens: int = 2000,
                    thinking: int | None = None,
                    sink: list[tuple[str, dict[str, Any], dict[str, Any]]] | None = None,
                    ) -> AsyncIterator[dict[str, Any]]:
    """Stream model turns; run requested tools; stop when the model answers or iterations run out.

    Yields stream-profile events. The last turn is made without tools so the model must answer.
    Content of a turn that ends in tool calls ("我先查一下…") is held back and sent as reasoning, so
    ``text`` events carry only the answer. Tool calls and results are appended to ``sink``."""
    answered = False
    plain = False  # set after a turn that ended with reasoning only: retry once without reasoning or tools
    for it in range(max_iters + 2):
        final_turn = it >= max_iters or plain
        if plain or it > max_iters:
            if answered:
                return
            # the answer came back empty (it stayed in the reasoning): ask once more without reasoning
            messages.append({"role": "user", "content": "请直接给出最终答复。"})
            turn_thinking: int | None = 0
        else:
            turn_thinking = thinking
        reasoning, content = Coalescer("reasoning"), Coalescer("text")
        r_all, c_all, held, live, calls = "", "", "", False, []
        async for kind, payload in model.stream(messages, None if final_turn else tools, temperature,
                                                max_tokens, turn_thinking):
            if kind == "reasoning":
                r_all += payload
                ev = reasoning.push(payload)
                if ev:
                    yield ev
            elif kind == "text":
                c_all += payload
                if live:
                    ev = content.push(payload)
                    if ev:
                        yield ev
                    continue
                held += payload
                if len(held) >= 80 or final_turn:
                    ev = reasoning.flush()
                    if ev:
                        yield ev
                    live = True
                    ev = content.push(held)
                    held = ""
                    if ev:
                        yield ev
            elif kind == "tool_calls":
                calls = payload
        ev = reasoning.flush()
        if ev:
            yield ev
        if held and calls:
            yield {"type": "reasoning", "delta": held}
        elif held:
            live = True
            ev = content.push(held)  # a short answer (under the 80-char hold) must not be dropped
            if ev:
                yield ev
        ev = content.flush()
        if ev:
            yield ev
        answered = answered or live
        if not calls:
            if live or plain or it > max_iters:
                return
            plain = True  # empty answer (reasoning only) → one retry without reasoning
            continue
        assistant: dict[str, Any] = {"role": "assistant", "content": c_all or None, "tool_calls": [
            {"id": c["id"] or "call_" + uuid.uuid4().hex[:12], "type": "function",
             "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}} for c in calls]}
        if r_all:
            assistant["reasoning_content"] = r_all
        messages.append(assistant)
        for call in assistant["tool_calls"]:
            name, cid = call["function"]["name"], call["id"]
            ok, result = False, None
            try:
                args = json.loads(call["function"]["arguments"] or "{}")
                if not isinstance(args, dict):
                    raise ValueError("arguments must be an object")
            except ValueError as exc:
                args, result = {}, {"error": f"参数不是合法 JSON：{exc}"}
            yield {"type": "tool_start", "id": cid, "name": name, "args": args}
            if result is None:
                ok, result = call_tool(name, args)
            if sink is not None:
                sink.append((name, args, result))
            yield {"type": "tool_end", "id": cid, "name": name, "ok": bool(ok), "result": summarize(name, result)}
            messages.append({"role": "tool", "tool_call_id": cid, "content": for_model(result)})

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from a2a.types import Task, TaskState
from google.protobuf import json_format

from expertbus_expert.host import ExpertExecutor, build_card, card_json
from expertbus_expert.llm import ModelSettings, run_agent
from expertbus_expert.roles import EXPERT_IDS, Role, load_role
from expertbus_expert.roles.experts import SPECS, extract_draft
from expertbus_expert.stream_profile import PROFILE_EXTENSION
from expertbus_expert.tools import Toolbox, for_model, for_stream


class FakeModel:
    """Replays scripted turns: each turn is a list of ("reasoning"|"text"|"tool_calls", payload)."""

    def __init__(self, turns: list[list[tuple[str, Any]]]) -> None:
        self.turns, self.requests = list(turns), []

    async def stream(self, messages, tools=None, temperature=0.3, max_tokens=2000, thinking=None):
        self.requests.append({"tools": bool(tools), "thinking": thinking, "n": len(messages)})
        for kind, payload in self.turns.pop(0):
            yield kind, payload
        yield "done", {}


def collect(gen) -> list[dict[str, Any]]:
    async def go():
        return [ev async for ev in gen]
    return asyncio.run(go())


def test_agent_loop_runs_tools_and_streams_answer(index):
    tb = Toolbox(index)
    model = FakeModel([
        [("reasoning", "先查数。"), ("text", "我来查一下。"),
         ("tool_calls", [{"id": "c1", "name": "query_metrics", "arguments": json.dumps({"names": ["营业收入"]})}])],
        [("reasoning", "写答案。"), ("text", "营业收入 8,382.70 亿元〔p.14〕。")],
    ])
    sink: list = []
    events = collect(run_agent(model, [{"role": "user", "content": "q"}], tb.schemas(["query_metrics"]), tb.call,
                               for_stream, for_model, max_iters=3, sink=sink))
    kinds = [e["type"] for e in events]
    assert kinds == ["reasoning", "reasoning", "tool_start", "tool_end", "reasoning", "text"]
    assert events[1]["delta"] == "我来查一下。"           # pre-tool chatter is reasoning, not answer
    assert events[2]["args"] == {"names": ["营业收入"]} and events[3]["ok"] is True
    assert "8,382.70亿元（p.14）" in events[3]["result"]
    assert events[-1]["delta"] == "营业收入 8,382.70 亿元〔p.14〕。"
    assert sink[0][0] == "query_metrics" and sink[0][2]["rows"]


def test_agent_loop_caps_iterations_and_retries_empty_answer(index):
    tb = Toolbox(index)
    call = ("tool_calls", [{"id": "", "name": "get_page", "arguments": "{\"page\": 16}"}])
    model = FakeModel([[call], [call], [("reasoning", "想太多")], [("text", "答案")]])
    events = collect(run_agent(model, [{"role": "user", "content": "q"}], tb.schemas(["get_page"]), tb.call,
                               for_stream, for_model, max_iters=2, thinking=500))
    assert [r["tools"] for r in model.requests] == [True, True, False, False]
    assert model.requests[-1]["thinking"] == 0           # retry without reasoning
    assert events[-1] == {"type": "text", "delta": "答案"}
    assert sum(1 for e in events if e["type"] == "tool_start") == 2


def test_agent_loop_retries_a_first_turn_that_only_reasoned(index):
    tb = Toolbox(index)
    model = FakeModel([[("reasoning", "Answer: 1.28%, down 14 bp")], [("text", "1.28%，下降 14 个基点")]])
    events = collect(run_agent(model, [{"role": "user", "content": "q"}], tb.schemas(["query_metrics"]), tb.call,
                               for_stream, for_model, max_iters=4, thinking=800))
    assert [(r["tools"], r["thinking"]) for r in model.requests] == [(True, 800), (False, 0)]
    assert events[-1] == {"type": "text", "delta": "1.28%，下降 14 个基点"}


def test_latest_year_only_expert_never_gets_the_prior_year(index):
    from expertbus_expert.roles import experts

    role = experts.create({"role": "fin-insight"})
    role.toolbox = Toolbox(index)
    ok, res = role.call_tool("query_metrics", {"names": ["净利息收益率"], "years": [2025, 2024]})
    assert ok and {r["year"] for r in res["rows"]} == {index.period}


def test_agent_loop_keeps_a_short_answer_after_tools(index):
    tb = Toolbox(index)
    answer = "2025 年净利息收益率 1.28%〔p.16〕，同比下降 14 个基点。"  # between the 24-char flush and 80-char hold
    model = FakeModel([[("tool_calls", [{"id": "c1", "name": "get_page", "arguments": "{\"page\": 16}"}])],
                       [("reasoning", "ok"), ("text", answer)]])
    events = collect(run_agent(model, [{"role": "user", "content": "q"}], tb.schemas(["get_page"]), tb.call,
                               for_stream, for_model, max_iters=4, thinking=800))
    assert "".join(e["delta"] for e in events if e["type"] == "text") == answer


def test_agent_loop_reports_bad_tool_arguments(index):
    tb = Toolbox(index)
    model = FakeModel([[("tool_calls", [{"id": "x", "name": "get_page", "arguments": "{oops"}])], [("text", "好")]])
    events = collect(run_agent(model, [{"role": "user", "content": "q"}], tb.schemas(["get_page"]), tb.call,
                               for_stream, for_model, max_iters=2))
    end = next(e for e in events if e["type"] == "tool_end")
    assert end["ok"] is False and "JSON" in end["result"]


def test_all_report_roles_have_profile_and_skills():
    assert set(EXPERT_IDS) == set(SPECS) and len(EXPERT_IDS) == 14
    for rid in EXPERT_IDS:
        role = load_role(rid)
        assert role.agent_id == rid and role.display_name and role.description.endswith("。")
        assert 1 <= len(role.skills) <= 3
        station_tags = [f"station:{SPECS[rid].station}"] if SPECS[rid].six_station else []
        assert all(s["tags"] == station_tags for s in role.skills)
        card = card_json(build_card(role, "http://h:1/a2a/jsonrpc/"))
        assert card["name"] == rid and card["capabilities"]["streaming"] is True
        ext = card["capabilities"]["extensions"][0]
        assert ext["uri"] == PROFILE_EXTENSION
        assert ext["params"]["avatar"].startswith("Team-") and ext["params"]["publisher"]
        assert ext["params"]["stream_profile"] == "expert-bus/stream/v1"
    assert load_role("fin-insight").publisher != load_role("finance-analyst").publisher
    assert SPECS["fin-insight"].tools == ["query_metrics"] and SPECS["fin-insight"].thinking == 0


def test_extract_draft_takes_the_upstream_delivery_of_a_team_brief():
    brief = ("# 核验：数值规则 N1–N7\n\n任务：编制工行 2025 年报的「经营分析」章节。\n本工位（核验）：核验写作专家的章节初稿。\n\n"
             "## 上游交付\n\n### 写作：经营分析章节初稿（writer）\n\n交付文件：`/x/outputs/draft-writer.md`\n\n"
             "## 经营分析\n营业收入 8,382.70 亿元〔p.14〕。\n\n```json\n{\"role\": \"writer\", \"cited_pages\": [14]}\n```")
    assert extract_draft(brief) == "## 经营分析\n营业收入 8,382.70 亿元〔p.14〕。"
    assert extract_draft("请核验：\n```json\n{}\n```\n```\n正文 1.28%〔p.16〕\n```") == "正文 1.28%〔p.16〕"


def test_extract_draft():
    assert extract_draft("请核验以下段落：营业收入 8,382.70 亿元〔p.14〕。") == "营业收入 8,382.70 亿元〔p.14〕。"
    assert extract_draft("请核验\n营业收入 8,382.70 亿元") == "营业收入 8,382.70 亿元"
    assert extract_draft("核验下面这段：\n```\n净利润 3,707.66 亿元\n```") == "净利润 3,707.66 亿元"
    assert extract_draft("营业收入 8,382.70 亿元〔p.14〕。") == "营业收入 8,382.70 亿元〔p.14〕。"


def test_model_settings_never_show_the_key(tmp_path, monkeypatch):
    env = tmp_path / "models.env"
    env.write_text("MODEL_BASE_URL=https://x.aliyuncs.com/v1\nMODEL_API_KEY=sk-secret\nMODEL_NAME=qwen-plus\n")
    monkeypatch.delenv("EXPERT_MODEL", raising=False)
    s = ModelSettings.load(path=env)
    assert s.model == "qwen-plus" and s.thinking_params and "sk-secret" not in repr(s)
    assert ModelSettings.load("deepseek-v4.1-flash", path=env).model == "deepseek-v4.1-flash"


class QueueSpy:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def enqueue_event(self, event: Any) -> None:
        self.events.append(event)


class ScriptRole(Role):
    async def run(self, user_input, metadata):
        yield {"type": "phase", "name": "start"}
        yield {"type": "reasoning", "delta": "想"}
        await asyncio.sleep(0.05)
        yield {"type": "text", "delta": "答"}
        yield {"type": "final", "text": "答", "result": {"k": 1}}


def run_exec(executor, task_id="t1"):
    ctx = SimpleNamespace(current_task=Task(id=task_id, context_id="c"), message=None, metadata={},
                          get_user_input=lambda: "hi")
    q = QueueSpy()
    return ctx, q, executor.execute(ctx, q)


def status_events(q):
    out = []
    for ev in q.events:
        d = json_format.MessageToDict(ev)
        if "status" in d:
            parts = d["status"].get("message", {}).get("parts", [])
            out.append((d["status"]["state"], parts[0].get("data") if parts else None))
    return out


def test_executor_sends_phase_start_first_and_rejects_when_busy():
    role = ScriptRole(agent_id="x", display_name="X", description="x。")
    ex = ExpertExecutor(role, max_concurrency=1, machine="mac-local", instance=lambda: "i-1")

    async def go():
        _, q1, first = run_exec(ex, "t1")
        _, q2, second = run_exec(ex, "t2")
        t1 = asyncio.create_task(first)
        await asyncio.sleep(0.01)
        await second
        await t1
        return q1, q2

    q1, q2 = asyncio.run(go())
    s1 = status_events(q1)
    assert s1[0][0] == "TASK_STATE_WORKING" and s1[0][1] is None            # start_work
    assert s1[1][1] == {"type": "phase", "name": "start", "instance": "i-1", "machine": "mac-local", "model": ""}
    assert [e[1]["type"] for e in s1[2:4]] == ["reasoning", "text"]
    assert s1[-1][0] == "TASK_STATE_COMPLETED"
    assert sum(1 for e in s1 if e[1] and e[1].get("name") == "start") == 1   # the role's own start is dropped
    assert status_events(q2)[0][0] == "TASK_STATE_REJECTED"


def test_executor_fails_task_when_role_raises():
    class Boom(Role):
        async def run(self, user_input, metadata):
            yield {"type": "reasoning", "delta": "…"}
            raise RuntimeError("model HTTP 500")

    ex = ExpertExecutor(Boom(agent_id="b", display_name="B", description="b。"), 1)
    _, q, coro = run_exec(ex)
    asyncio.run(coro)
    assert status_events(q)[-1][0] == "TASK_STATE_FAILED"


@pytest.mark.parametrize("state", [TaskState.TASK_STATE_COMPLETED])
def test_task_state_names(state):
    assert TaskState.Name(state) == "TASK_STATE_COMPLETED"


def test_model_request_is_retried_when_the_connection_fails(monkeypatch):
    import httpx
    from expertbus_expert import llm

    monkeypatch.setattr(llm, "CONNECT_RETRY_DELAYS", (0.0, 0.0))
    calls = {"n": 0}

    def handle(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("proxy blip", request=request)
        sse = 'data: {"choices":[{"delta":{"content":"好"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    model = llm.ChatModel(llm.ModelSettings(base_url="http://model", api_key="k", model="m"))
    model.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    out = collect(model.stream([{"role": "user", "content": "q"}]))
    assert calls["n"] == 2 and ("text", "好") in out

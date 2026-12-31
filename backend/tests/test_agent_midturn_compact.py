"""agent 节点轮内自动压缩：只改模型可见视图，state 消息保持完整。"""

from __future__ import annotations

import queue
import time
from types import SimpleNamespace

from langchain_core.messages import AIMessageChunk, HumanMessage, SystemMessage

from app.agent.nodes.agent import _agent_node
from app.agent.state import EventBus
from _node_rt import runtime_from_state


class _FakeRag:
    def acquire_llm(self):
        pass

    def release_llm(self):
        pass


class _RecordingChat:
    def __init__(self):
        self.sent: list = []

    def bind_tools(self, tools):
        return self

    def stream(self, messages, config=None):
        self.sent.append(list(messages))

        def gen():
            yield AIMessageChunk(
                content="回答",
                usage_metadata={
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                },
            )

        return gen()


class _FakeContext:
    def __init__(self):
        self.calls: list = []

    def compact_midturn(self, body, state, *, db=None, conversation_id=None, existing_summary=None):
        self.calls.append(
            {
                "body": list(body),
                "state": state,
                "conversation_id": conversation_id,
                "existing_summary": existing_summary,
            }
        )
        # 折叠 body[0]（历史），保留当前问题
        visible = [SystemMessage(content="以下是对本会话早期内容的摘要（供参考）：\n轮内摘要")] + list(body[1:])
        return visible, {"up_to": 1, "summary": "轮内摘要"}


def test_agent_node_uses_compacted_view_and_keeps_full_state():
    bus = EventBus(queue.Queue())
    chat = _RecordingChat()
    ctx = _FakeContext()
    settings = SimpleNamespace(
        agent_max_iterations=12,
        agent_llm_stall_timeout_s=5.0,
    )
    service = SimpleNamespace(
        chat=chat,
        chat_plain=chat,
        settings=settings,
        rag=_FakeRag(),
        context=ctx,
    )
    state = {
        "service": service,
        "bus": bus,
        "db": object(),
        "conversation_id": 7,
        "runtime": {"started": time.perf_counter(), "final_text": ""},
        "messages": [SystemMessage(content="静态核心"), HumanMessage(content="当前问题")],
        "history_insert_at": 1,
        "summary_text": "旧摘要",
        "tools": [],
        "tool_calls_used": 0,
        "forced_final": False,
        "last_call_warned": False,
        "todos": [],
        "plan_map": [],
        "plan_done_count": 0,
        "plan_push_count": 0,
        "pending_tool_calls": [],
        "stop_event": None,
        "question": "当前问题",
    }
    runtime = runtime_from_state(state)
    runtime.context.prefix_messages = [HumanMessage(content="历史消息")]

    out = _agent_node(state, runtime)
    assert ctx.calls and ctx.calls[0]["conversation_id"] == 7
    assert ctx.calls[0]["existing_summary"] == "旧摘要"
    sent = chat.sent[0]
    assert sent[0].content == "静态核心"
    assert sent[1].content.startswith("以下是对本会话早期内容的摘要")
    assert sent[-1].content == "当前问题"
    assert all("历史消息" != m.content for m in sent)
    # state 返回完整消息（未折叠），供 finalize 落库
    contents = [getattr(m, "content", "") for m in out["messages"]]
    assert "当前问题" in contents and "静态核心" in contents
    assert runtime.context.turn_compact == {"up_to": 1, "summary": "轮内摘要"}
    assert state["runtime"]["midturn_compactions"] == 1

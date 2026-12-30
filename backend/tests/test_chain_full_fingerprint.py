"""P0：chain_hashes 必须覆盖本轮实际发送链与 anthropic_thinking。"""

from __future__ import annotations

import queue
import time
from types import SimpleNamespace

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
)

from app.agent.nodes import finalize as finalize_module
from app.agent.nodes.agent import _agent_node
from app.agent.nodes.finalize import _finalize_node
from app.agent.state import EventBus
from app.agent.utils import _chain_fingerprints
from _node_rt import runtime_from_state


def test_fingerprints_are_sensitive_to_anthropic_thinking():
    calls = [{"id": "c1", "name": "search", "args": {"q": "x"}}]
    with_thinking = AIMessage(
        content="",
        tool_calls=calls,
        additional_kwargs={
            "reasoning_content": "",
            "anthropic_thinking": [
                {"type": "thinking", "thinking": "先查一下", "signature": "sig-1"}
            ],
        },
    )
    no_thinking = AIMessage(
        content="",
        tool_calls=calls,
        additional_kwargs={"reasoning_content": ""},
    )
    changed_sig = AIMessage(
        content="",
        tool_calls=calls,
        additional_kwargs={
            "reasoning_content": "",
            "anthropic_thinking": [
                {"type": "thinking", "thinking": "先查一下", "signature": "sig-2"}
            ],
        },
    )
    assert _chain_fingerprints([with_thinking]) != _chain_fingerprints([no_thinking])
    assert _chain_fingerprints([with_thinking]) != _chain_fingerprints([changed_sig])


class _FakeRag:
    def acquire_llm(self):
        pass

    def release_llm(self):
        pass


class _RecordingChat:
    def __init__(self, text="回答"):
        self.text = text
        self.sent: list = []

    def bind_tools(self, tools):
        return self

    def stream(self, messages, config=None):
        self.sent.append(list(messages))
        text = self.text

        def gen():
            yield AIMessageChunk(
                content=text,
                usage_metadata={
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                },
            )

        return gen()


def test_agent_records_fingerprints_of_actual_sent_chain():
    bus = EventBus(queue.Queue())
    chat = _RecordingChat("回答正文")
    settings = SimpleNamespace(
        agent_max_iterations=12,
        agent_llm_stall_timeout_s=5.0,
    )
    service = SimpleNamespace(
        chat=chat, chat_plain=chat, settings=settings, rag=_FakeRag()
    )
    state = {
        "service": service,
        "bus": bus,
        "runtime": {"started": time.perf_counter(), "final_text": ""},
        "messages": [
            SystemMessage(content="静态核心"),
            HumanMessage(content="测试问题"),
        ],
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
        "question": "测试问题",
    }
    _agent_node(state, runtime_from_state(state))

    assert len(chat.sent) == 1
    sent = chat.sent[0]
    rt = state["runtime"]
    assert rt["last_sent_chain_len"] == len(sent)
    assert rt["last_sent_chain_hashes"] == _chain_fingerprints(sent)


def test_finalize_persists_last_sent_chain_fingerprints(monkeypatch):
    class _Bus:
        def emit(self, *args, **kwargs):
            pass

    class _Repo:
        def __init__(self):
            self.runs: list[dict] = []

        def add_message(self, *args, **kwargs):
            pass

        def create_agent_run(self, *args, **kwargs):
            self.runs.append(kwargs)
            return SimpleNamespace(id=1)

    repo = _Repo()
    monkeypatch.setattr(finalize_module, "repo", repo)
    monkeypatch.setattr(finalize_module, "write_trace", lambda *a, **k: None)

    prepared_hashes = ["prep-1", "prep-2"]
    sent_hashes = ["prep-1", "prep-2", "tool-1", "tool-2", "final-1"]
    state = {
        "service": SimpleNamespace(
            settings=SimpleNamespace(
                trajectory_compress_enabled=False,
                checkpoint_keep_per_thread=20,
            ),
            checkpoint_saver=None,
        ),
        "bus": _Bus(),
        "db": SimpleNamespace(rollback=lambda: None),
        "runtime": {
            "started": time.perf_counter(),
            "final_text": "回答正文",
            "status": "ok",
            "conv_id": 1,
            "chain_len": 2,
            "chain_hashes": prepared_hashes,
            "last_sent_chain_len": len(sent_hashes),
            "last_sent_chain_hashes": sent_hashes,
        },
        "sources": [],
        "tool_trace": [],
        "question": "测试",
        "messages": [],
        "plan_steps": [],
        "todos": [],
        "plan_done_count": 0,
        "memory_hits": [],
        "subagent_round_count": 0,
        "persist_start": 0,
    }
    _finalize_node(state, runtime_from_state(state))

    assert repo.runs, "未写入运行记录"
    usage = repo.runs[-1]["token_usage"]
    assert usage["chain_hashes"] == sent_hashes
    assert usage["chain_len"] == len(sent_hashes)
    assert usage["prep_chain_len"] == 2

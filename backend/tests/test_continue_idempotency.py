"""P1-12：continue 崩溃续跑幂等——工具执行台账回放 + 统一清理入口。"""

from __future__ import annotations

import json
import queue
from types import SimpleNamespace

from app.agent.nodes.tools import _tools_node
from app.agent.state import EventBus


class _FakeInterrupt(Exception):
    pass


class _RecordingTool:
    def __init__(self, name):
        self.name = name
        self.calls: list[dict] = []

    def invoke(self, args):
        self.calls.append(dict(args))
        return {"summary": "已执行", "path": args.get("path", "")}


def _settings(tmp_path, **overrides):
    base = dict(
        reasoning_summary_enabled=False,
        verify_auto_detect=False,
        verify_command="",
        tool_permission_mode="allow",
        permission_timeout=0,
        command_allowlist="",
        agent_max_iterations=12,
        agent_max_failures=3,
        task_mode_detect=True,
        agent_task_max_failures=6,
        agent_task_max_iterations=50,
        tool_workspace=str(tmp_path / "ws"),
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        agent_tool_preflight=False,
        agent_tool_readback=False,
    )
    base.update(overrides)
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "meta").mkdir(exist_ok=True)
    return SimpleNamespace(**base)


def _env(tmp_path, store):
    tool = _RecordingTool("read_file")
    bus = EventBus(queue.Queue())
    state = {
        "runtime": {"conv_id": 5},
        "messages": [],
        "pending_tool_calls": [
            {"name": "read_file", "id": "call_abc", "args": {"path": "a.txt"}}
        ],
        "tool_trace": [],
        "sources": [],
        "tool_calls_used": 0,
        "forced_final": False,
        "last_call_warned": False,
        "todos": [],
        "plan_map": [],
        "plan_steps": [],
        "plan_done_count": 0,
        "plan_push_count": 0,
        "question": "读文件",
    }
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=_settings(tmp_path)),
        bus=bus,
        db=object(),
        stop_event=None,
        tools=[tool],
        title_holder=[],
        title_thread=None,
        tool_contracts={},
    )
    return state, SimpleNamespace(context=deps), tool, bus


def _patch_meta(monkeypatch, store):
    from app.db import repository as repo

    monkeypatch.setattr(repo, "get_meta", lambda db, key: store.get(key))
    monkeypatch.setattr(
        repo, "set_meta", lambda db, key, value: store.__setitem__(key, value)
    )
    monkeypatch.setattr(tools_mod_repo(), "delete_meta", lambda db, key: bool(store.pop(key, None)))


def tools_mod_repo():
    from app.db import repository as repo

    return repo


def test_tool_ledger_replays_without_reexecuting(tmp_path, monkeypatch):
    """同一 call_id 二次进入 tools 节点（continue 重跑）直接回放结果。"""
    from app.permission import trust

    monkeypatch.setattr(trust, "_cache", {})
    store: dict[str, str] = {}
    _patch_meta(monkeypatch, store)
    monkeypatch.setattr("app.hooks.load_hooks", lambda db: [])

    state1, rt1, tool, _bus1 = _env(tmp_path, store)
    _tools_node(state1, rt1)
    assert len(tool.calls) == 1
    assert any(k.startswith("tool_exec:5:call_abc") for k in store)

    # 崩溃后 continue 重跑：不重复执行工具，结果来自台账
    state2, rt2, tool2, _bus2 = _env(tmp_path, store)
    _tools_node(state2, rt2)
    assert tool2.calls == []
    msgs = [m for m in state2["messages"] if type(m).__name__ == "ToolMessage"]
    assert any("已执行" in str(m.content) for m in msgs)


def test_finalize_turn_markers_shared_shape():
    """工具台账键前缀约定（finalize 按此前缀清理）。"""
    from app.agent.nodes.tools import _TOOL_LEDGER_PREFIX, _ledger_meta_key

    assert _TOOL_LEDGER_PREFIX == "tool_exec:"
    assert _ledger_meta_key(7, "c1") == "tool_exec:7:c1"

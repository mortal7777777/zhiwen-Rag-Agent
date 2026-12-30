"""权限模型 v2 · Phase 0 §5.1–5.3：tools 节点层的工作区信任、硬边界与自动放行。"""

from __future__ import annotations

import queue
from types import SimpleNamespace

import pytest

from app.agent.nodes import tools as tools_mod
from app.agent.nodes.tools import _tools_node
from app.agent.state import EventBus
from app.config import PROJECT_ROOT
from langchain_core.messages import ToolMessage


class _FakeInterrupt(Exception):
    def __init__(self, payload):
        super().__init__("interrupted")
        self.payload = payload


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
        tool_permission_mode="acceptedits",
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
    )
    base.update(overrides)
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)
    return SimpleNamespace(**base)


def _make_env(calls, settings):
    by_name: dict[str, _RecordingTool] = {}
    tool_calls = []
    for name, call_id, args in calls:
        if name not in by_name:
            by_name[name] = _RecordingTool(name)
        tool_calls.append({"name": name, "id": call_id, "args": args})
    bus = EventBus(queue.Queue())
    state = {
        "runtime": {"conv_id": None},
        "messages": [],
        "pending_tool_calls": tool_calls,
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
    }
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=settings),
        bus=bus,
        db=None,
        stop_event=None,
        tools=list(by_name.values()),
        title_holder=[],
        title_thread=None,
    )
    return state, SimpleNamespace(context=deps), by_name, bus


def _interrupt_spy(monkeypatch, decisions=None):
    seen: list[dict] = []

    def fake(payload):
        seen.append(payload)
        if len(seen) == 1:
            raise _FakeInterrupt(payload)
        return {"stopped": False, "decisions": decisions or {}}

    monkeypatch.setattr(tools_mod, "interrupt", fake)
    return seen


@pytest.fixture(autouse=True)
def _trust_cache(monkeypatch):
    from app.permission import trust

    monkeypatch.setattr(trust, "_cache", {})
    return trust


def _trust(trust_mod, settings):
    trust_mod.trust_workspace(
        None, settings, str(settings.tool_workspace)
    )


def test_acceptedits_untrusted_workspace_write_asks(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="acceptedits")
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "notes.md", "content": "x"})], settings
    )
    seen = _interrupt_spy(monkeypatch, {"c1": {"approve": True}})

    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)

    assert tools["write_file"].calls == []
    assert seen[0]["ops"][0]["policy_source"] == "untrusted_workspace"
    assert seen[0]["ops"][0]["rememberable"] is False


def test_allow_untrusted_workspace_write_asks(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="allow")
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "notes.md", "content": "x"})], settings
    )
    seen = _interrupt_spy(monkeypatch, {"c1": {"approve": False}})
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    assert seen and seen[0]["ops"][0]["policy_source"] == "untrusted_workspace"


def test_trusted_workspace_acceptedits_write_auto(tmp_path, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="acceptedits")
    _trust(_trust_cache, settings)
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "notes.md", "content": "x"})], settings
    )
    out = _tools_node(state, runtime)
    assert len(tools["write_file"].calls) == 1
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert len(rows) == 1


def test_untrusted_workspace_command_asks_even_if_t0(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="acceptedits")
    state, runtime, tools, bus = _make_env(
        [("bash", "c1", {"command": "ls -la"})], settings
    )
    seen = _interrupt_spy(monkeypatch, {"c1": {"approve": False}})
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    assert seen[0]["ops"][0]["policy_source"] == "untrusted_workspace"
    assert seen[0]["ops"][0]["rememberable"] is False


def test_trusted_workspace_t0_command_auto_but_dollar_var_asks(
    tmp_path, monkeypatch, _trust_cache
):
    settings = _settings(tmp_path, tool_permission_mode="ask")
    _trust(_trust_cache, settings)
    state, runtime, tools, bus = _make_env(
        [("bash", "c1", {"command": "ls -la"})], settings
    )
    out = _tools_node(state, runtime)
    assert len(tools["bash"].calls) == 1

    state2, runtime2, tools2, bus2 = _make_env(
        [("bash", "c2", {"command": "echo $MYSQL_URL"})], settings
    )
    seen = _interrupt_spy(monkeypatch, {"c2": {"approve": False}})
    with pytest.raises(_FakeInterrupt):
        _tools_node(state2, runtime2)
    assert len(seen[0]["ops"]) == 1


def test_hard_denied_control_plane_write(tmp_path, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="allow")
    _trust(_trust_cache, settings)
    # 工作区放大到 tmp_path，data_dir 在其下：写 data/zhiwen.db 属于控制面硬拒绝
    settings.tool_workspace = str(tmp_path)
    _trust(_trust_cache, settings)
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "data/zhiwen.db", "content": "x"})], settings
    )
    out = _tools_node(state, runtime)
    assert tools["write_file"].calls == [], "控制面数据库不得写入（即使 allow）"
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert rows and "hard_denied" in str(rows[0].content)
    assert out["tool_trace"][-1].get("permission") == "hard_denied"


def test_hard_denied_secret_file(tmp_path, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="allow")
    _trust(_trust_cache, settings)
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": ".env", "content": "A=1"})], settings
    )
    out = _tools_node(state, runtime)
    assert tools["write_file"].calls == []
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert "hard_denied" in str(rows[0].content)


def test_harness_source_write_requires_confirmation(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="acceptedits")
    settings.tool_workspace = str(PROJECT_ROOT)
    _trust(_trust_cache, settings)
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "backend/app/api/settings.py", "content": "x"})],
        settings,
    )
    seen = _interrupt_spy(monkeypatch, {"c1": {"approve": False}})
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    op = seen[0]["ops"][0]
    assert op["risk"] == "high"
    assert "源码" in op["risk_reason"]
    assert tools["write_file"].calls == []


def test_tools_node_classifier_approval_resumes_auto(tmp_path, monkeypatch, _trust_cache):
    """用户批准分类器拦下的动作 → 工具节点清零阻断计数并恢复 auto。"""
    from app.permission import classifier as classifier_mod
    import app.permission.engine as engine_mod

    class _AskCls:
        enabled = True

        def classify(self, **kwargs):
            return classifier_mod.ClassifierVerdict("ask", "需要确认")

    classifier_mod.reset_classifier_blocks()
    monkeypatch.setattr(engine_mod, "get_classifier", lambda settings: _AskCls())
    settings = _settings(
        tmp_path,
        tool_permission_mode="auto",
        permission_strict_mode=False,
        permission_classifier_enabled=True,
    )
    # 预置一次阻断计数，验证批准后清零
    classifier_mod.record_classifier_result(555, "ask")
    state, runtime, tools, bus = _make_env(
        [("bash", "c1", {"command": "python -c 'print(1)'"})], settings
    )
    state["runtime"]["conv_id"] = 555
    seen = _interrupt_spy(monkeypatch, {"c1": {"approve": True}})

    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    assert seen[0]["ops"][0]["classifier_checked"] is True
    assert len(tools["bash"].calls) == 0

    out = _tools_node(state, runtime)
    assert len(tools["bash"].calls) == 1
    assert out["messages"]
    assert classifier_mod.is_auto_paused(555) is False
    assert classifier_mod.classifier_block_state(555).get("consecutive", 0) == 0
    classifier_mod.reset_classifier_blocks()

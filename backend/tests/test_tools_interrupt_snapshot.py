"""P0：interrupt 恢复段复用挂起前冻结的决策。

原生 interrupt 恢复时节点从头重跑：PreToolUse hook 与权限分类器不得重跑
（外部命令只执行一次、LLM 判定不漂移、会话阻断计数不双计）；进程重启后
从 app_meta 读回冻结快照仍生效。
"""

from __future__ import annotations

import pytest

from app.agent.nodes import tools as tools_mod
from app.agent.nodes.tools import _tools_node


class _FakeInterrupt(Exception):
    def __init__(self, payload):
        super().__init__("interrupted")
        self.payload = payload


def _settings_and_trust(tmp_path, monkeypatch, **overrides):
    from app.permission import trust
    from test_permission_tools_node import _settings, _trust

    monkeypatch.setattr(trust, "_cache", {})
    settings = _settings(tmp_path, **overrides)
    _trust(trust, settings)
    return settings


def test_resume_does_not_rerun_pre_tool_use_hook(tmp_path, monkeypatch):
    from test_permission_tools_node import _make_env

    settings = _settings_and_trust(tmp_path, monkeypatch, tool_permission_mode="ask")
    hook_calls: list[str] = []

    monkeypatch.setattr(
        "app.hooks.load_hooks",
        lambda db: [
            {"name": "h", "command": "x", "events": ["pre_tool_use"]}
        ],
    )

    def _fake_run(hooks, event, tool_name, payload):
        if event == "pre_tool_use":
            hook_calls.append(tool_name)
            return [
                {
                    "name": "h",
                    "decision": "ignore",
                    "reason": "",
                    "additional_context": "记住项目规范",
                }
            ]
        return []

    monkeypatch.setattr("app.hooks.run_hooks_from", _fake_run)

    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "a.md", "content": "x"})], settings
    )
    state["runtime"]["conv_id"] = 99001
    runtime.context.db = object()
    seen: list[dict] = []

    def fake_interrupt(payload):
        seen.append(payload)
        if len(seen) == 1:
            raise _FakeInterrupt(payload)
        return {"stopped": False, "decisions": {"c1": {"approve": True}}}

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)

    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    assert len(hook_calls) == 1
    assert tools["write_file"].calls == []

    out = _tools_node(state, runtime)
    assert len(hook_calls) == 1, "恢复段不得重跑 PreToolUse hook"
    assert len(tools["write_file"].calls) == 1
    assert [op["call_id"] for op in seen[0]["ops"]] == ["c1"]
    assert [op["call_id"] for op in seen[1]["ops"]] == ["c1"]
    assert any("记住项目规范" in str(e) for e in out["messages"])


def test_resume_does_not_double_count_classifier_blocks(tmp_path, monkeypatch):
    import app.permission.engine as engine_mod
    from app.permission import classifier as classifier_mod
    from test_permission_tools_node import _make_env

    calls: list[dict] = []

    class _AskCls:
        enabled = True

        def classify(self, **kwargs):
            calls.append(kwargs)
            return classifier_mod.ClassifierVerdict("ask", "需要确认")

    classifier_mod.reset_classifier_blocks()
    monkeypatch.setattr(engine_mod, "get_classifier", lambda settings: _AskCls())
    try:
        settings = _settings_and_trust(
            tmp_path,
            monkeypatch,
            tool_permission_mode="auto",
            permission_strict_mode=False,
            permission_classifier_enabled=True,
        )
        state, runtime, tools, bus = _make_env(
            [("bash", "c1", {"command": "python -c 'print(1)'"})], settings
        )
        state["runtime"]["conv_id"] = 99002
        seen: list[dict] = []

        def fake_interrupt(payload):
            seen.append(payload)
            if len(seen) == 1:
                raise _FakeInterrupt(payload)
            return {"stopped": False, "decisions": {"c1": {"approve": False}}}

        monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)

        with pytest.raises(_FakeInterrupt):
            _tools_node(state, runtime)
        assert len(calls) == 1
        assert seen[0]["ops"][0]["classifier_checked"] is True
        assert classifier_mod.classifier_block_state(99002)["consecutive"] == 1

        _tools_node(state, runtime)
        assert len(calls) == 1, "恢复段不得重跑权限分类器"
        assert (
            classifier_mod.classifier_block_state(99002)["consecutive"] == 1
        ), "分类器阻断计数不得双计"
        assert tools["bash"].calls == []
    finally:
        classifier_mod.reset_classifier_blocks()


def test_resume_snapshot_survives_process_restart(tmp_path, monkeypatch):
    """进程重启（内存快照丢失）后从 app_meta 读回冻结决策，hook 不重跑。"""
    import app.db.repository as repo_mod
    from test_permission_tools_node import _make_env

    store: dict[str, str] = {}
    monkeypatch.setattr(repo_mod, "get_meta", lambda db, key: store.get(key))
    monkeypatch.setattr(
        repo_mod,
        "set_meta",
        lambda db, key, value: store.__setitem__(key, value),
    )

    settings = _settings_and_trust(tmp_path, monkeypatch, tool_permission_mode="ask")
    hook_calls: list[str] = []
    monkeypatch.setattr(
        "app.hooks.load_hooks",
        lambda db: [{"name": "h", "command": "x", "events": ["pre_tool_use"]}],
    )

    def _fake_run(hooks, event, tool_name, payload):
        if event == "pre_tool_use":
            hook_calls.append(tool_name)
        return []

    monkeypatch.setattr("app.hooks.run_hooks_from", _fake_run)
    monkeypatch.setattr(tools_mod, "_INTERRUPT_SNAPSHOTS", {})

    calls = [("write_file", "c1", {"path": "a.md", "content": "x"})]
    state1, runtime1, tools1, bus1 = _make_env(calls, settings)
    state1["runtime"]["conv_id"] = 99003
    runtime1.context.db = object()
    seen: list[dict] = []

    def fake_interrupt(payload):
        seen.append(payload)
        if len(seen) == 1:
            raise _FakeInterrupt(payload)
        return {"stopped": False, "decisions": {"c1": {"approve": True}}}

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)

    with pytest.raises(_FakeInterrupt):
        _tools_node(state1, runtime1)
    assert len(hook_calls) == 1
    assert store.get("tool_interrupt_snapshot:99003")

    # 模拟进程重启：内存快照清空、新的 service/deps 实例
    tools_mod._INTERRUPT_SNAPSHOTS.clear()
    state2, runtime2, tools2, bus2 = _make_env(calls, settings)
    state2["runtime"]["conv_id"] = 99003
    runtime2.context.db = object()

    out = _tools_node(state2, runtime2)
    assert len(hook_calls) == 1, "重启恢复后不得重跑 PreToolUse hook"
    assert len(tools2["write_file"].calls) == 1
    assert [op["call_id"] for op in seen[1]["ops"]] == ["c1"]
    assert store.get("tool_interrupt_snapshot:99003") == ""
    assert not tools_mod._INTERRUPT_SNAPSHOTS

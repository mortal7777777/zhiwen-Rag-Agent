"""P2-13：会话附属状态统一清理入口（rewind/rollback/fork/delete）。"""

from __future__ import annotations

from app import conversation_reset as reset_mod
from app.conversation_reset import reset_conversation_context
from app.db import repository as repo


def _fake_repo(monkeypatch):
    store: dict[str, str] = {
        "todos_7": "[]",
        "trajectory_summary_7": "旧轨迹",
        "tool_interrupt_snapshot:7": "{}",
        "tool_surface:7": "{}",
        "unrelated_key": "keep",
    }
    calls = {"summary_reset": 0, "clear_summary": 0, "handoff": 0}

    monkeypatch.setattr(repo, "reset_summary_if_stale", lambda db, cid, bid: calls.__setitem__("summary_reset", calls["summary_reset"] + 1) or True)
    monkeypatch.setattr(repo, "clear_summary", lambda db, cid: calls.__setitem__("clear_summary", calls["clear_summary"] + 1))
    monkeypatch.setattr(repo, "clear_handoff_recap", lambda db, cid: calls.__setitem__("handoff", calls["handoff"] + 1) or True)

    def get_meta(db, key):
        return store.get(key)

    def set_meta(db, key, value):
        store[key] = value

    def delete_meta(db, key):
        return store.pop(key, None) is not None

    monkeypatch.setattr(repo, "get_meta", get_meta)
    monkeypatch.setattr(repo, "set_meta", set_meta)
    monkeypatch.setattr(repo, "delete_meta", delete_meta)
    monkeypatch.setattr(
        reset_mod,
        "_dismiss_pending_notices",
        lambda db, cid: 2,
    )
    return store, calls


def test_rewind_clears_all_derived_metadata(monkeypatch):
    store, calls = _fake_repo(monkeypatch)
    result = reset_conversation_context(object(), 7, mode="rewind", ref_id=12)
    assert result["summary_reset"] is True
    assert result["todos_cleared"] is True
    assert result["trajectory_cleared"] is True
    assert result["pending_notices_dismissed"] == 2
    assert result["handoff_recap_cleared"] is True
    assert "todos_7" not in store
    assert "trajectory_summary_7" not in store
    assert "tool_interrupt_snapshot:7" not in store
    assert "tool_surface:7" not in store
    assert store["unrelated_key"] == "keep"
    assert calls["summary_reset"] == 1 and calls["clear_summary"] == 0


def test_rollback_clears_summary_but_keeps_todos(monkeypatch):
    store, calls = _fake_repo(monkeypatch)
    reset_conversation_context(object(), 7, mode="rollback")
    assert calls["clear_summary"] == 1
    assert "todos_7" in store  # 回滚后 todos 由检查点重建，不在这里清
    assert "trajectory_summary_7" not in store
    assert "tool_interrupt_snapshot:7" not in store


def test_delete_cleans_meta_and_process_data(monkeypatch):
    store, calls = _fake_repo(monkeypatch)
    cleanup_calls: list[int] = []
    import app.session_processes as sp

    monkeypatch.setattr(
        sp,
        "cleanup_conversation_process_data",
        lambda db, settings, cid: cleanup_calls.append(cid),
    )
    result = reset_conversation_context(object(), 7, mode="delete", settings=object())
    assert cleanup_calls == [7]
    assert result["process_data_cleared"] is True
    assert "todos_7" not in store and "trajectory_summary_7" not in store


def test_none_inputs_are_noop():
    result = reset_conversation_context(None, None, mode="rewind")
    assert result["summary_reset"] is False

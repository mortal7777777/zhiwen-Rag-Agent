"""P0：异常兜底 finalize 必须使用检查点里的最新状态。

run.py 的局部 state 是入口初值（messages 为空、persist_start=0），resume.py 的
values 是 invoke 前读的挂起前快照。直接拿它们 finalize 会把异常前已经完成的
工具轮/消息从 MySQL 历史里抹掉。
"""

from __future__ import annotations

from types import SimpleNamespace

from app.agent.service import resume as resume_module
from app.agent.service import run as run_module
from app.config import Settings


class _ScriptedGraph:
    """首次 get_state 返回旧快照，异常后返回最新检查点状态。"""

    def __init__(self, old_values: dict, latest_values: dict, *, fail: Exception):
        self._old = old_values
        self._latest = latest_values
        self._fail = fail
        self._state_calls = 0
        self.invoked = False

    def get_state(self, config):
        self._state_calls += 1
        if self.invoked:
            return SimpleNamespace(values=dict(self._latest))
        return SimpleNamespace(values=dict(self._old))

    def invoke(self, *args, **kwargs):
        self.invoked = True
        raise self._fail


def _no_db(monkeypatch):
    import app.db.database as database

    monkeypatch.setattr(database, "db_ready", False)
    monkeypatch.setattr(database, "SessionLocal", None)


def test_run_exception_fallback_finalizes_latest_checkpoint_state(monkeypatch):
    _no_db(monkeypatch)
    latest_values = {
        "question": "Q",
        "messages": ["static", "dblock", "question", "tool"],
        "persist_start": 2,
        "tool_trace": [{"name": "knowledge_base_search"}],
        "sources": [{"index": 1}],
        "runtime": {
            "timings": {"agent": 5},
            "token_usage": {"total_tokens": 10},
        },
    }
    graph = _ScriptedGraph({}, latest_values, fail=RuntimeError("Recursion limit"))
    captured: dict = {}

    class _Svc(run_module.RunMixin):
        _resolve_tool_flags = staticmethod(
            lambda tool_mode, web, kb: (kb, web)
        )

        def __init__(self):
            self.settings = Settings()
            self.graph = graph

    monkeypatch.setattr(
        run_module, "_finalize_node", lambda st, rt: captured.setdefault("state", st)
    )
    events: list = []
    svc = _Svc()
    thread = svc._run_core(
        "Q",
        False,
        True,
        1,
        None,
        None,
        None,
        "auto",
        None,
        [],
        emit=events.append,
    )
    thread.join(timeout=5)

    assert captured, "异常兜底没有调用 finalize"
    st = captured["state"]
    assert st["messages"] == latest_values["messages"]
    assert st["persist_start"] == 2
    assert st["tool_trace"] == latest_values["tool_trace"]
    assert st["sources"] == latest_values["sources"]
    assert st["runtime"]["status"] == "error"
    assert "Recursion limit" in st["runtime"]["error"]
    assert st["runtime"]["final_text"]
    # 检查点里节点产生的用量/耗时不能丢
    assert st["runtime"]["token_usage"] == {"total_tokens": 10}
    assert st["runtime"]["timings"]["agent"] == 5


def test_resume_exception_fallback_finalizes_latest_checkpoint_state(monkeypatch):
    _no_db(monkeypatch)
    old_values = {
        "question": "Q",
        "messages": ["old"],
        "persist_start": 0,
        "runtime": {"timings": {"agent": 1}},
    }
    latest_values = {
        "question": "Q",
        "messages": ["old", "resumed-tool-1", "resumed-tool-2"],
        "persist_start": 1,
        "tool_trace": [{"name": "bash"}],
        "sources": [{"index": 2}],
        "runtime": {
            "timings": {"agent": 7},
            "token_usage": {"total_tokens": 33},
        },
    }
    graph = _ScriptedGraph(old_values, latest_values, fail=RuntimeError("reset"))
    captured: dict = {}

    class _Svc(resume_module.ResumeMixin):
        def __init__(self):
            self.settings = Settings()
            self.graph = graph
            self._suspended_usage = {}
            self._suspended_elapsed = {}
            self._pending_prefix = {}

        def build_tool_list(self, db, **kwargs):
            return []

    monkeypatch.setattr(
        resume_module,
        "_finalize_node",
        lambda st, rt: captured.setdefault("state", st),
    )
    events: list = []
    svc = _Svc()
    thread = svc._continue_core(
        7, {"resume": True}, None, None, emit=events.append
    )
    thread.join(timeout=5)

    assert captured, "续跑异常兜底没有调用 finalize"
    st = captured["state"]
    assert st["messages"] == latest_values["messages"]
    assert st["persist_start"] == 1
    assert st["tool_trace"] == latest_values["tool_trace"]
    assert st["sources"] == latest_values["sources"]
    assert st["runtime"]["status"] == "error"
    assert "reset" in st["runtime"]["error"]
    assert st["runtime"]["token_usage"] == {"total_tokens": 33}
    assert st["runtime"]["timings"]["agent"] == 7

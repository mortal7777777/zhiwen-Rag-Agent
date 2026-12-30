"""记忆后台后处理：整合检查不依赖本轮是否新增事实；force 仅用于显式指令。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agent.service import run as run_mod
from app.agent.service.run import RunMixin


class _SyncThread:
    """同步替身：start() 立即执行目标函数，便于断言后台行为。"""

    def __init__(self, target=None, daemon=None, name=None):
        self._target = target

    def start(self):
        self._target()


class _FakeDb:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeRag:
    def __init__(self):
        self.embeddings = object()
        self.llm = 0
        self.gpu = 0

    def acquire_llm(self):
        self.llm += 1

    def release_llm(self):
        self.llm -= 1

    def acquire_gpu(self):
        self.gpu += 1

    def release_gpu(self):
        self.gpu -= 1


class _FakeContext:
    def __init__(self, *, force=False, cue=False, facts=None, consolidate_result=None):
        self._force = force
        self._cue = cue
        self._facts = facts or []
        self._consolidate_result = consolidate_result
        self.calls = {"extract": [], "add": [], "consolidate": 0}

    def has_memory_intent(self, question):
        return self._force

    def has_memory_cue(self, question):
        return self._cue or self._force

    def extract_facts(self, question, final_text, force=False):
        self.calls["extract"].append({"question": question, "force": force})
        return list(self._facts)

    def add_facts(self, db, embeddings, facts, conv_id):
        self.calls["add"].append({"facts": list(facts), "conv_id": conv_id})
        return len(facts)

    def maybe_consolidate(self, db):
        self.calls["consolidate"] += 1
        return self._consolidate_result


@pytest.fixture()
def harness(monkeypatch):
    state = {"db": _FakeDb(), "sync_calls": [], "spawned": []}
    monkeypatch.setattr(run_mod.threading, "Thread", _SyncThread)
    monkeypatch.setattr("app.db.database.db_ready", True)
    monkeypatch.setattr("app.db.database.SessionLocal", lambda: state["db"])
    monkeypatch.setattr(
        "app.memory_export.sync_memory_files",
        lambda settings, db: state["sync_calls"].append(db),
    )
    state["settings"] = SimpleNamespace(
        memory_auto_extract_min_chars=400,
    )
    return state


def _service(context, rag, settings):
    service = object.__new__(RunMixin)
    service.context = context
    service.rag = rag
    service.settings = settings
    return service


def _spawn(service, final_text="短回答", question="问题"):
    service._spawn_memory_postprocess(
        {"conv_id": 7, "final_text": final_text, "status": "ok"}, question
    )


def test_consolidation_runs_even_without_new_facts(harness):
    context = _FakeContext(facts=[], consolidate_result={"merged": 1, "archived": 1, "summary": "新画像"})
    rag = _FakeRag()
    service = _service(context, rag, harness["settings"])

    _spawn(service, final_text="长" * 500)

    assert len(context.calls["extract"]) == 1
    assert context.calls["add"] == []  # 没有事实就不入库
    assert context.calls["consolidate"] == 1  # 但整合检查照样执行
    assert len(harness["sync_calls"]) == 1  # 整合有变化 → 同步文件投影
    assert rag.llm == 0 and rag.gpu == 0
    assert harness["db"].closed is True


def test_short_question_still_checks_consolidation(harness):
    context = _FakeContext()
    service = _service(context, _FakeRag(), harness["settings"])

    _spawn(service, final_text="好的", question="今天几号？")

    assert context.calls["extract"] == []  # 短回答且无个人信号，不调用提取
    assert context.calls["consolidate"] == 1
    assert harness["sync_calls"] == []


def test_force_flag_only_for_explicit_remember_intent(harness):
    context = _FakeContext(force=True, cue=True, facts=[{"content": "x", "category": "other"}])
    service = _service(context, _FakeRag(), harness["settings"])

    _spawn(service, final_text="好的", question="请记住我偏好 pnpm")

    assert context.calls["extract"][0]["force"] is True
    assert len(context.calls["add"]) == 1
    assert context.calls["consolidate"] == 1
    assert len(harness["sync_calls"]) == 1  # 新增记忆 → 同步


def test_weak_cue_skips_length_gate_but_not_force(harness):
    context = _FakeContext(cue=True, force=False, facts=[{"content": "y", "category": "preference"}])
    service = _service(context, _FakeRag(), harness["settings"])

    _spawn(service, final_text="好的", question="我以后都用 pnpm")

    assert len(context.calls["extract"]) == 1
    assert context.calls["extract"][0]["force"] is False

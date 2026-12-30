"""事实提取 / 自动整合触发 / 写入互斥的行为单测。

补齐 P2 缺口：此前 extract_facts、maybe_consolidate 触发条件、add_facts 并发去重
只有结构契约测试，没有行为测试。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import runtime_config
from app.agent import context as context_mod
from app.agent.context import ContextService, FactsList, FactItem, memory as memory_mod


class FakeSettings:
    memory_enabled = True
    memory_consolidate_interval_hours = 24
    memory_consolidate_threshold = 2


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    context_mod._memory_vec_cache.clear()
    yield
    context_mod._memory_vec_cache.clear()


def _service() -> ContextService:
    return ContextService(FakeSettings(), chat=None)


# ---------------- extract_facts ----------------


def test_extract_facts_prompt_forbids_transient_state_and_normalizes_category():
    service = _service()
    captured = {}

    def _structured(schema, prompt):
        captured["prompt"] = prompt
        return FactsList(
            facts=[
                FactItem(category="preference", content="用户偏好 pnpm"),
                FactItem(category="not-a-category", content="用户使用 Windows"),
                FactItem(category="other", content="   "),
            ]
        )

    service._structured = _structured
    facts = service.extract_facts("我以后都用 pnpm", "好的", force=False)

    assert facts == [
        {"category": "preference", "content": "用户偏好 pnpm"},
        {"category": "other", "content": "用户使用 Windows"},
    ]
    prompt = captured["prompt"]
    assert "不记临时状态" in prompt
    assert "临时工作目录" in prompt and "当次网络/检索故障" in prompt
    assert "稳定的外部约束" in prompt
    assert "【显式指令】" not in prompt


def test_extract_facts_force_adds_explicit_instruction_note():
    service = _service()
    captured = {}

    def _structured(schema, prompt):
        captured["prompt"] = prompt
        return FactsList(facts=[])

    service._structured = _structured
    assert service.extract_facts("请记住：我住在成都", "好的", force=True) == []
    assert "【显式指令】" in captured["prompt"]


def test_extract_facts_falls_back_to_json_parse_when_structured_fails():
    service = _service()

    def _structured(schema, prompt):
        raise RuntimeError("no structured output")

    service._structured = _structured
    service._invoke = lambda messages: SimpleNamespace(
        content='[{"category": "profile", "content": "用户是软件工程本科生"}]'
    )
    facts = service.extract_facts("我是软件工程本科生", "好的")
    assert facts == [{"category": "profile", "content": "用户是软件工程本科生"}]


def test_extract_facts_skips_when_memory_disabled():
    service = _service()
    service.settings = SimpleNamespace(memory_enabled=False)
    called = []
    service._structured = lambda *a, **kw: called.append(1)
    assert service.extract_facts("请记住 x", "好", force=True) == []
    assert called == []


# ---------------- maybe_consolidate ----------------


def test_maybe_consolidate_skips_within_interval(monkeypatch):
    service = _service()
    recent = (datetime.now() - timedelta(hours=1)).isoformat()
    monkeypatch.setattr(context_mod.repo, "get_meta", lambda db, key: recent)
    monkeypatch.setattr(
        context_mod.repo, "list_memories", lambda *a, **kw: pytest.fail("不应查库")
    )
    assert service.maybe_consolidate(object()) is None


def test_maybe_consolidate_triggers_when_old_and_above_threshold(monkeypatch):
    service = _service()
    old = (datetime.now() - timedelta(hours=48)).isoformat()
    monkeypatch.setattr(context_mod.repo, "get_meta", lambda db, key: old)
    monkeypatch.setattr(
        context_mod.repo,
        "list_memories",
        lambda db, limit=500, **kw: [{"id": i} for i in range(10)],
    )
    calls = []
    monkeypatch.setattr(
        service, "consolidate_memories", lambda db: calls.append(db) or {"merged": 1}
    )
    assert service.maybe_consolidate("DB") == {"merged": 1}
    assert calls == ["DB"]


def test_maybe_consolidate_below_threshold_is_noop(monkeypatch):
    service = _service()
    old = (datetime.now() - timedelta(hours=48)).isoformat()
    monkeypatch.setattr(context_mod.repo, "get_meta", lambda db, key: old)
    monkeypatch.setattr(
        context_mod.repo, "list_memories", lambda db, limit=500, **kw: [{"id": 1}]
    )
    monkeypatch.setattr(
        service, "consolidate_memories", lambda db: pytest.fail("不应触发整合")
    )
    assert service.maybe_consolidate(object()) is None


# ---------------- add_facts 并发互斥 ----------------


class _Embeddings:
    def embed_query(self, text):
        return [1.0, 0.0]

    def embed_documents(self, texts, batch_size=64):
        return [[1.0, 0.0] for _ in texts]


def test_add_facts_serializes_dedup_and_insert_across_threads(monkeypatch):
    """两个后台线程同时写入同一事实：必须只入库一条（去重检查+写入在锁内）。"""
    rows: list[dict] = []
    next_id = {"value": 1}

    def _list(db, limit=5000, **kw):
        time.sleep(0.02)
        return [dict(r) for r in rows]

    def _add(db, content, category="other", source_conversation_id=None, status="active"):
        time.sleep(0.02)
        mid = next_id["value"]
        next_id["value"] += 1
        row = {"id": mid, "content": content, "category": category, "updated_at": "t1"}
        rows.append(row)
        return SimpleNamespace(id=mid, updated_at="t1")

    monkeypatch.setattr(context_mod.repo, "list_memories", _list)
    monkeypatch.setattr(context_mod.repo, "add_memory", _add)

    service = _service()
    facts = [{"category": "preference", "content": "用户偏好 pnpm"}]
    barrier = threading.Barrier(2)
    results: list[int] = []
    errors: list[BaseException] = []

    def _worker():
        try:
            barrier.wait(timeout=2)
            results.append(service.add_facts(None, _Embeddings(), list(facts), 1))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert not errors
    assert len(rows) == 1
    assert sum(results) == 1


def test_consolidate_queries_active_directly_instead_of_list_all(monkeypatch):
    """整合不再通过 list_all_memories（含归档）截断，避免归档挤掉 active。"""
    service = _service()
    called = {"list_all": 0}

    monkeypatch.setattr(
        context_mod.repo,
        "list_all_memories",
        lambda *a, **kw: called.__setitem__("list_all", called["list_all"] + 1),
    )
    monkeypatch.setattr(
        context_mod.repo,
        "list_memories",
        lambda db, limit=500, **kw: [{"id": 1, "content": "x", "category": "other",
                                      "status": "active", "created_at": "2026-01-01",
                                      "updated_at": "2026-01-01", "hit_count": 0}],
    )
    service._consolidate_request = lambda prompt: None
    result = service.consolidate_memories(object())
    assert called["list_all"] == 0
    assert result == {"merged": 0, "archived": 0, "summary": None}


def test_memory_write_lock_is_shared():
    assert memory_mod._memory_write_lock is not None

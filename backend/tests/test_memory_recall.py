"""记忆召回与去重单测。

- 召回：只在"零命中"时用最近记忆兜底（不再补位凑满 top_k，避免每轮
  注入无关记忆 + D 块每轮变化）；
- 去重：对全库比较（旧行为只比最近 10 条，更早的近似重复会漏判）。
"""

from __future__ import annotations

import pytest

from app.agent import context as context_mod
from app.agent.context import ContextService
from app.agent.context import memory as memory_mod


@pytest.fixture(autouse=True)
def _clear_memory_vec_cache():
    """向量缓存是模块级的，用例之间必须隔离（否则上一条用例的向量被复用）。"""
    context_mod._memory_vec_cache.clear()
    yield
    context_mod._memory_vec_cache.clear()


class FakeSettings:
    memory_enabled = True
    memory_top_k = 3
    memory_min_score = 0.35
    memory_max_tokens = 600
    memory_candidate_limit = 100
    memory_recent_fallback = 50
    memory_empty_fallback = 2


class FakeEmbeddings:
    """按文本查表的假 embedding。

    查询默认 [0,1]、文档默认 [1,0]（互相正交 → 相似度 0）；
    登记过的文本按表取值（同一文本既作查询又作文档时取同向 → 相似度 1）。
    """

    def __init__(self, mapping: dict[str, list[float]] | None = None):
        self.mapping = mapping or {}

    def embed_query(self, text: str) -> list[float]:
        return self.mapping.get(text, [0.0, 1.0])

    def embed_documents(self, texts: list[str], batch_size: int = 64) -> list[list[float]]:
        return [self.mapping.get(t, [1.0, 0.0]) for t in texts]


class _CountingEmbeddings(FakeEmbeddings):
    """统计 embed_documents 调用批次，用于验证记忆向量缓存命中。"""

    def __init__(self, mapping: dict[str, list[float]] | None = None):
        super().__init__(mapping)
        self.doc_batches: list[list[str]] = []

    def embed_documents(self, texts: list[str], batch_size: int = 64) -> list[list[float]]:
        self.doc_batches.append(list(texts))
        return super().embed_documents(texts, batch_size)


def _memories(n: int = 5) -> list[dict]:
    return [
        {
            "id": i + 1,
            "content": f"记忆内容 {i + 1}",
            "category": "other",
            "updated_at": f"2026-09-21T10:00:0{i}",
        }
        for i in range(n)
    ]


def test_recall_zero_hit_uses_recent_fallback(monkeypatch):
    monkeypatch.setattr(
        context_mod.repo, "list_memories", lambda db, limit=500, **kw: _memories()
    )
    service = ContextService(FakeSettings(), chat=None)
    emb = FakeEmbeddings()  # 全部正交 → 零命中

    hits = service.retrieve_memories(None, emb, "完全不相关的问题")
    # 最近 2 条兜底；注入格式与主路径一致（带 [分类|录入日期] 锚点）
    assert hits == ["[other|2026-09-21] 记忆内容 1", "[other|2026-09-21] 记忆内容 2"]


def test_recall_with_hits_does_not_pad_to_top_k(monkeypatch):
    """有命中时不再用最近记忆补满 top_k（旧行为会补齐 3 条）。"""
    monkeypatch.setattr(
        context_mod.repo, "list_memories", lambda db, limit=500, **kw: _memories()
    )
    service = ContextService(FakeSettings(), chat=None)
    emb = FakeEmbeddings({"记忆内容 3": [0.0, 1.0]})  # 只有第 3 条与问题同向

    hits = service.retrieve_memories(None, emb, "记忆内容 3")
    # 1 条命中就是 1 条，不补位；注入时带 [分类|录入日期] 时效锚点
    assert hits == ["[other|2026-09-21] 记忆内容 3"]


def test_recall_respects_token_budget(monkeypatch):
    monkeypatch.setattr(
        context_mod.repo,
        "list_memories",
        lambda db, limit=500, **kw: [{"id": 1, "content": "很长" * 200}],
    )
    settings = FakeSettings()
    settings.memory_max_tokens = 50  # 预算很小 → 超预算的内容被裁掉
    service = ContextService(settings, chat=None)

    assert service.retrieve_memories(None, FakeEmbeddings(), "问题") == []


def test_recall_counts_hits_for_kept_memories(monkeypatch):
    """被注入的记忆要累加命中计数（仅供观测；零命中兜底不计）。"""
    monkeypatch.setattr(
        context_mod.repo, "list_memories", lambda db, limit=500, **kw: _memories()
    )
    calls: list[list[int]] = []
    monkeypatch.setattr(context_mod.repo, "bump_memory_hits", lambda db, ids: calls.append(list(ids)))
    service = ContextService(FakeSettings(), chat=None)
    emb = FakeEmbeddings({"记忆内容 3": [0.0, 1.0]})

    hits = service.retrieve_memories(object(), emb, "记忆内容 3")
    assert hits == ["[other|2026-09-21] 记忆内容 3"]
    assert calls == [[3]]  # 只记真正注入的那条

    # 零命中兜底不算命中（不是"相关"，只是背景）
    calls.clear()
    context_mod._memory_vec_cache.clear()  # 换一套互不相同的向量空间，避免缓存干扰
    service.retrieve_memories(object(), FakeEmbeddings(), "完全无关的问题")
    assert calls == []


def test_recall_reuses_cached_vectors(monkeypatch):
    """第二轮召回不应重新向量化整库（缓存按 id+updated_at 命中）。"""
    monkeypatch.setattr(
        context_mod.repo, "list_memories", lambda db, limit=500, **kw: _memories()
    )
    monkeypatch.setattr(context_mod.repo, "bump_memory_hits", lambda db, ids: None)
    service = ContextService(FakeSettings(), chat=None)

    class CountingEmbeddings(FakeEmbeddings):
        def __init__(self):
            super().__init__({"记忆内容 1": [0.0, 1.0]})
            self.doc_calls = 0

        def embed_documents(self, texts, batch_size=64):
            self.doc_calls += 1
            return super().embed_documents(texts, batch_size)

    emb = CountingEmbeddings()
    service.retrieve_memories(object(), emb, "记忆内容 1")
    assert emb.doc_calls == 1
    service.retrieve_memories(object(), emb, "记忆内容 1")
    assert emb.doc_calls == 1  # 第二次全部命中缓存


def test_recall_finds_semantic_match_without_keyword_overlap(monkeypatch):
    """换说法也能召回（旧 n-gram 粗筛的短板）：问题与记忆无共同字面词。"""
    memories = [
        {"id": 7, "content": "用户习惯用 PyCharm 写 Python", "category": "preference",
         "updated_at": "2026-09-21T10:00:00"},
        {"id": 8, "content": "用户住在成都", "category": "profile",
         "updated_at": "2026-09-21T10:00:01"},
    ]
    monkeypatch.setattr(context_mod.repo, "list_memories", lambda db, limit=500, **kw: memories)
    monkeypatch.setattr(context_mod.repo, "bump_memory_hits", lambda db, ids: None)
    # 假向量：把"IDE 用什么好"与 PyCharm 那条映射到同一方向
    emb = FakeEmbeddings({
        "IDE 用什么好": [0.0, 1.0],
        "用户习惯用 PyCharm 写 Python": [0.0, 1.0],
    })
    service = ContextService(FakeSettings(), chat=None)

    hits = service.retrieve_memories(object(), emb, "IDE 用什么好")
    assert hits == ["[preference|2026-09-21] 用户习惯用 PyCharm 写 Python"]


def test_recall_drops_near_duplicate_slices(monkeypatch):
    """同一主题的近似重复切片只注入最相关一条（否则 top_k 名额被一个话题吃光）。"""
    memories = [
        {"id": i + 1, "content": f"用户在做《与神对话》与《太傻天书》对比整理（版本 {i + 1}）",
         "category": "project", "created_at": f"2026-09-2{i}T10:00:00"}
        for i in range(4)
    ]
    memories.append(
        {"id": 99, "content": "用户住在成都", "category": "profile",
         "created_at": "2026-09-21T10:00:00"}
    )
    monkeypatch.setattr(context_mod.repo, "list_memories", lambda db, limit=500, **kw: memories)
    monkeypatch.setattr(context_mod.repo, "bump_memory_hits", lambda db, ids: None)
    question = "对比整理进度"
    # 4 条近似切片同向（互相余弦 1.0 → 去重只剩最相关一条）；
    # "成都"那条与问题余弦 0.8（过阈值、不同向 → 保留）
    emb = FakeEmbeddings(
        {"对比整理进度": [0.0, 1.0], "用户住在成都": [0.6, 0.8]}
        | {f"用户在做《与神对话》与《太傻天书》对比整理（版本 {i + 1}）": [0.0, 1.0] for i in range(4)}
    )
    service = ContextService(FakeSettings(), chat=None)

    hits = service.retrieve_memories(object(), emb, question)
    assert len(hits) == 2, hits  # 4 条同义切片合并成 1 条，不占满 3 个名额
    assert any("成都" in h for h in hits)


def test_recall_asks_for_creation_order(monkeypatch):
    """兜底取的是"最近录入的事实"，因此必须按 created 排序取列表。

    用 updated_at 会取到"最近被编辑过的"（且并列时顺序不确定），
    实测恢复后兜底给出的是两条随机旧记忆。
    """
    seen: dict = {}

    def _list(db, limit=500, **kw):
        seen.update(kw)
        return _memories()

    monkeypatch.setattr(context_mod.repo, "list_memories", _list)
    monkeypatch.setattr(context_mod.repo, "bump_memory_hits", lambda db, ids: None)
    service = ContextService(FakeSettings(), chat=None)

    service.retrieve_memories(None, FakeEmbeddings(), "完全不相关的问题")
    assert seen.get("order") == "created"


def test_add_facts_reuses_memory_vector_cache(monkeypatch):
    """回归：add_facts 不得每轮把全库既有记忆重新 embed 一遍。"""
    monkeypatch.setattr(
        context_mod.repo,
        "list_memories",
        lambda db, limit=1000, **kw: _memories(3),
    )
    service = ContextService(FakeSettings(), chat=None)
    emb = _CountingEmbeddings()

    service.add_facts(None, emb, [], 1)
    service.add_facts(None, emb, [], 1)

    assert len(emb.doc_batches) == 1
    assert len(emb.doc_batches[0]) == 3


def test_add_facts_caches_new_fact_vector(monkeypatch):
    monkeypatch.setattr(
        context_mod.repo,
        "list_memories",
        lambda db, limit=1000, **kw: _memories(3),
    )

    class _Memory:
        def __init__(self, mid: int):
            self.id = mid
            self.updated_at = "2026-11-02T10:00:00"

    def fake_add(db, content, **kw):
        return _Memory(100)

    monkeypatch.setattr(context_mod.repo, "add_memory", fake_add)
    service = ContextService(FakeSettings(), chat=None)
    emb = _CountingEmbeddings()

    added = service.add_facts(
        None, emb, [{"content": "新事实", "category": "other"}], 1
    )

    assert added == 1
    assert context_mod._memory_vec_cache[100][1] == [0.0, 1.0]
    emb.doc_batches.clear()
    service.add_facts(None, emb, [], 1)
    assert emb.doc_batches == []  # 既有 3 条全部命中缓存


def test_recall_warns_when_scan_limit_reached(monkeypatch, caplog):
    monkeypatch.setattr(
        context_mod.repo, "list_memories", lambda db, limit=500, **kw: _memories(2)
    )
    settings = FakeSettings()
    settings.memory_recall_scan_limit = 2
    service = ContextService(settings, chat=None)
    with caplog.at_level("WARNING"):
        service.retrieve_memories(None, FakeEmbeddings(), "问题")
    assert "达到扫描上限" in caplog.text


def test_recall_uses_cosine_for_unnormalized_vectors(monkeypatch):
    """API embedding 不保证单位向量：召回必须按余弦比较，不能直接点积。"""
    memories = [
        {"id": 1, "content": "用户偏好简洁回答", "category": "preference",
         "created_at": "2026-09-21T10:00:00", "updated_at": "2026-09-21T10:00:00"},
    ]
    monkeypatch.setattr(context_mod.repo, "list_memories", lambda db, limit=500, **kw: memories)
    monkeypatch.setattr(context_mod.repo, "bump_memory_hits", lambda db, ids: None)
    # 原始点积 10 * 0.01 = 0.1（< 0.35 会被漏召回）；余弦为 1.0
    emb = FakeEmbeddings({"问题": [0.01, 0.0], "用户偏好简洁回答": [10.0, 0.0]})
    service = ContextService(FakeSettings(), chat=None)

    hits = service.retrieve_memories(object(), emb, "问题")
    assert hits == ["[preference|2026-09-21] 用户偏好简洁回答"]


def test_memory_vector_cache_isolated_by_embedding_model():
    """切换嵌入模型后不得复用另一模型的缓存向量。"""
    from app.agent.context.memory import get_memory_vectors

    memories = _memories(2)

    class _ModelEmbeddings(_CountingEmbeddings):
        def __init__(self, model: str):
            super().__init__()
            self.model = model

    emb_a = _ModelEmbeddings("model-a")
    emb_b = _ModelEmbeddings("model-b")
    get_memory_vectors(emb_a, memories)
    assert len(emb_a.doc_batches) == 1
    get_memory_vectors(emb_b, memories)
    assert len(emb_b.doc_batches) == 1  # 模型不同 → 缓存不复用，必须重新嵌入
    get_memory_vectors(emb_b, memories)
    assert len(emb_b.doc_batches) == 1  # 同一模型 → 命中缓存


def test_is_duplicate_uses_cosine_for_unnormalized_vectors():
    emb = FakeEmbeddings({"新事实": [0.01, 0.0]})
    assert ContextService._is_duplicate("新事实", ["旧事实"], [[10.0, 0.0]], emb) is True


def test_memory_vector_cache_is_bounded():
    for i in range(memory_mod._MEMORY_VEC_CACHE_MAX + 5):
        memory_mod._cache_memory_vector(i, "t", [0.0])

    assert len(context_mod._memory_vec_cache) == memory_mod._MEMORY_VEC_CACHE_MAX
    assert 0 not in context_mod._memory_vec_cache


def test_is_duplicate_detects_match_beyond_recent_window():
    """全库比对：与第 1 条向量相同（位于"最近 10 条"之外）也能识别。"""
    texts = [f"记忆{i}" for i in range(15)]
    vecs = [[0.0, 1.0] for _ in texts]
    vecs[0] = [1.0, 0.0]
    emb = FakeEmbeddings({"新事实": [1.0, 0.0]})

    assert ContextService._is_duplicate("新事实", texts, vecs, emb) is True
    # 对照旧行为（只比最近 10 条）会漏判：
    assert ContextService._is_duplicate("新事实", texts, vecs[-10:], emb) is False


def test_is_duplicate_exact_text_and_empty():
    emb = FakeEmbeddings()
    assert ContextService._is_duplicate("一样的", ["一样的"], [], emb) is True
    assert ContextService._is_duplicate("新的", [], [], emb) is False

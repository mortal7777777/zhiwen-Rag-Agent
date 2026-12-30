"""多嵌入模型 / 多索引切换（2026-12）单元测试。

覆盖模型条目解析（legacy 合成 / 显式列表 / 激活回退）、slug 与别名、
保存清洗（去重、掩码密钥、dimension 夹紧）、serving 回退链、旧别名迁移、
以及 start_background_rebuild 的默认/指定模型两条路径。
不依赖真实 OpenSearch / GPU：网络探测与嵌入构建全部打桩。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import app.rag.service.base as service_base
import app.rag.service.ingest as service_ingest
import app.runtime_config as rc
from app.config import Settings
from app.rag.service import RAGService
from app.rag.store import IDX_SCHEMA_VERSION


@pytest.fixture()
def overrides(monkeypatch):
    """隔离 _overrides 全局态，并把 repo.set_meta 换成内存写入。"""
    monkeypatch.setattr(rc, "_overrides", {})
    saved: dict = {}
    monkeypatch.setattr(
        "app.db.repository.set_meta",
        lambda db, key, value: saved.__setitem__(key, value),
    )
    return saved


@pytest.fixture()
def settings(tmp_path):
    cfg = Settings(data_dir=tmp_path / "data", meta_dir=tmp_path / "meta")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def _save(updates: dict) -> dict:
    return rc.save_overrides(db=None, updates=updates, settings=None)


def _entry(mid: str, **kw) -> dict:
    data = {"id": mid, "name": mid.upper(), "provider": "local", "model_dir": f"D:/models/{mid}"}
    data.update(kw)
    return data


# ---------------- 条目解析 ----------------


def test_legacy_entry_synthesized_when_list_empty(overrides, settings):
    """未配置列表时按旧键合成隐式 legacy 条目，行为与改造前一致。"""
    entries = rc.embedding_model_entries(settings)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["id"] == "legacy"
    assert entry["_legacy"] is True
    assert rc.active_embedding_entry(settings)["id"] == "legacy"
    # slug 必须与旧命名规则一致：取 embedding_model_dir 的目录名
    slug = rc.embedding_entry_slug(entry)
    assert slug == rc._model_slug(Path(str(settings.embedding_model_dir)).name)
    assert rc.embedding_entry_alias(settings, entry) == (
        f"{settings.opensearch_index}__{slug}"
    )


def test_explicit_entries_and_active_selection(overrides):
    _save({"embedding_models": [_entry("m1"), _entry("m2")]})
    entries = rc.embedding_model_entries(None)
    assert [e["id"] for e in entries] == ["m1", "m2"]
    # 未指定激活项 -> 第一个
    assert rc.active_embedding_entry(None)["id"] == "m1"
    _save({"active_embedding_model": "m2"})
    assert rc.active_embedding_entry(None)["id"] == "m2"
    # 激活 id 失效（条目被删）-> 回退第一个
    _save({"embedding_models": [_entry("m1")]})
    assert rc.active_embedding_entry(None)["id"] == "m1"


def test_rebuild_index_via_active_reranker_entries(overrides):
    _save(
        {
            "reranker_models": [
                _entry("r1", provider="api", model="BAAI/bge-reranker-v2-m3"),
                _entry("r2"),
            ],
            "active_reranker_model": "r2",
        }
    )
    assert [e["id"] for e in rc.reranker_model_entries(None)] == ["r1", "r2"]
    assert rc.active_reranker_entry(None)["id"] == "r2"


def test_slug_rules_match_legacy_naming():
    assert rc.embedding_entry_slug({"provider": "local", "model_dir": "D:/m/bge-m3"}) == "bge_m3"
    assert (
        rc.embedding_entry_slug({"provider": "api", "model": "text-embedding-3-large"})
        == "text_embedding_3_large"
    )
    # 无目录/无模型名：退回名称，绝不产出空 slug
    assert rc.embedding_entry_slug({"provider": "local", "name": "My Model"}) == "my_model"
    assert rc.embedding_entry_slug({}) == "local_embed"


def test_embedding_model_identity_uses_active_entry(overrides, settings):
    _save(
        {
            "embedding_models": [
                _entry("m1", provider="api", model="bge-m3"),
                _entry("m2"),
            ],
            "active_embedding_model": "m1",
        }
    )
    assert rc.embedding_model_identity(settings) == "api:bge_m3"


def test_resolve_model_dir_relative_to_local_models_root(settings):
    rel = rc.resolve_embedding_model_dir(settings, {"model_dir": "bge-small-zh-v1.5"})
    assert rel == Path(settings.embedding_model_dir).parent / "bge-small-zh-v1.5"
    abs_dir = rc.resolve_embedding_model_dir(settings, {"model_dir": "D:/models/x"})
    assert abs_dir == Path("D:/models/x")


# ---------------- 保存清洗 ----------------


def test_validate_model_entries_dedup_and_clamp(overrides):
    merged = _save(
        {
            "embedding_models": [
                _entry("m1", dimension=999999),
                _entry("m1", name="duplicate"),
                "not-a-dict",
                _entry("m2", provider="weird", dimension="x"),
            ]
        }
    )
    entries = merged["embedding_models"]
    assert [e["id"] for e in entries] == ["m1", "m2"]
    assert entries[0]["dimension"] == 10000  # 夹到上限
    assert "dimension" not in entries[1]  # 非法值直接丢弃
    assert entries[1]["provider"] == "local"  # 未知 provider 归一到 local


def test_validate_model_entries_masked_key_keeps_previous(overrides):
    _save({"embedding_models": [_entry("m1", provider="api", api_key="sk-real")]})
    merged = _save(
        {"embedding_models": [_entry("m1", provider="api", api_key="****real")]}
    )
    assert merged["embedding_models"][0]["api_key"] == "sk-real"


def test_validate_model_entries_dedupes_same_index_slug(overrides):
    """两个条目映射同一索引别名会互相覆盖：按 slug 去重，只留第一个。"""
    merged = _save(
        {
            "embedding_models": [
                _entry("m1", provider="api", model="bge-m3"),
                _entry("m2", provider="api", model="BGE-M3"),  # 归一化后同 slug
                _entry("m3", provider="api", model="bge-large"),
            ]
        }
    )
    assert [e["id"] for e in merged["embedding_models"]] == ["m1", "m3"]


def test_build_embeddings_masked_key_never_sent(overrides, settings, monkeypatch):
    """隐式 legacy 条目回传的是脱敏 Key：构建时回退旧键，绝不把 **** 当明文。"""
    from app.rag import model_registry

    rc._overrides["embedding_api_key"] = "sk-legacy"
    captured: dict = {}

    class FakeAPI:
        dimension = 1024

        def __init__(self, base_url, api_key, model):
            captured["key"] = api_key

    monkeypatch.setattr(model_registry, "APIBGEEmbeddings", FakeAPI)
    base = {"provider": "api", "base_url": "https://x/v1", "model": "bge-m3"}
    model_registry.build_embeddings(
        {**base, "id": "legacy", "api_key": "****gacy"}, settings
    )
    assert captured["key"] == "sk-legacy"
    # 非 legacy 条目的脱敏串只会被当成"无 Key"，不会被发给供应商
    model_registry.build_embeddings(
        {**base, "id": "m9", "api_key": "****abcd"}, settings
    )
    assert captured["key"] == ""


def test_mask_model_entries_hides_keys():
    masked = rc.mask_model_entries(
        [{"id": "m1", "api_key": "sk-1234567890"}, {"id": "m2", "api_key": ""}]
    )
    assert masked[0]["api_key"] != "sk-1234567890"
    assert masked[0]["api_key"].endswith("7890")
    assert masked[1]["api_key"] is None  # 空密钥不展示


# ---------------- serving 回退 ----------------


def test_single_entry_short_circuits_without_probe(overrides, settings, monkeypatch):
    svc = RAGService(settings)

    def _boom(alias):
        raise AssertionError("单条目不应探测别名")

    monkeypatch.setattr(svc, "_alias_ready", _boom)
    assert svc.serving_embedding_entry()["id"] == "legacy"
    assert svc.serving_embedding_alias() == rc.embedding_entry_alias(
        settings, rc.embedding_model_entries(settings)[0]
    )


def test_serving_falls_back_to_ready_model(overrides, settings, monkeypatch):
    _save(
        {
            "embedding_models": [_entry("m1"), _entry("m2")],
            "active_embedding_model": "m2",
        }
    )
    svc = RAGService(settings)
    ready = {rc.embedding_entry_alias(settings, _entry("m1"))}
    monkeypatch.setattr(svc, "_alias_ready", lambda alias: alias in ready)

    # 目标 m2 未就绪 -> 回退到已有索引的 m1
    assert svc.serving_embedding_entry()["id"] == "m1"
    # 切换状态如实报告：目标未就绪 = needs_build，实际服务的是 m1
    status = svc.embedding_switch_status()
    assert status["status"] == "needs_build"
    assert status["model_id"] == "m2"
    assert status["serving_model_id"] == "m1"

    # serving 结果已缓存：之后的探测结果不再影响本次进程的服务模型
    monkeypatch.setattr(svc, "_alias_ready", lambda alias: True)
    assert svc.serving_embedding_entry()["id"] == "m1"


def test_serving_uses_active_when_ready(overrides, settings, monkeypatch):
    _save(
        {
            "embedding_models": [_entry("m1"), _entry("m2")],
            "active_embedding_model": "m2",
        }
    )
    svc = RAGService(settings)
    ready = {rc.embedding_entry_alias(settings, _entry("m2"))}
    monkeypatch.setattr(svc, "_alias_ready", lambda alias: alias in ready)
    assert svc.serving_embedding_entry()["id"] == "m2"
    assert svc.embedding_switch_status()["status"] == "switched"


def test_refresh_clears_serving_cache(overrides, settings, monkeypatch):
    svc = RAGService(settings)
    monkeypatch.setattr(svc, "_alias_ready", lambda alias: True)
    assert svc.serving_embedding_entry()["id"] == "legacy"
    svc.refresh()
    assert svc._serving_entry is None
    assert svc._store is None


# ---------------- 旧别名迁移 ----------------


def test_migrate_legacy_alias_moves_bare_alias(overrides, settings, monkeypatch):
    slug = rc.embedding_entry_slug(rc.embedding_model_entries(settings)[0])
    physical = f"{settings.opensearch_index}_{slug}_768_v3_20261201"
    calls: dict = {}

    class FakeStore:
        def __init__(self, url, index_name, dimension):
            calls["probe"] = index_name

        def alias_target(self, alias):
            return physical

        def add_alias(self, physical_name, alias):
            calls["add"] = (physical_name, alias)

        def remove_alias(self, alias, physical_name=None):
            calls["remove"] = (alias, physical_name)

    monkeypatch.setattr(service_base, "OpenSearchStore", FakeStore)
    svc = RAGService(settings)
    svc.migrate_legacy_alias()
    assert calls["add"] == (
        physical,
        f"{settings.opensearch_index}__{slug}",
    )
    assert calls["remove"][0] == settings.opensearch_index
    # 幂等：第二次不再探测
    calls.pop("probe", None)
    svc.migrate_legacy_alias()
    assert "probe" not in calls


def test_migrate_legacy_alias_ignores_unrelated_index(overrides, settings, monkeypatch):
    calls: dict = {}

    class FakeStore:
        def __init__(self, url, index_name, dimension):
            pass

        def alias_target(self, alias):
            return "some_other_index_123"

        def add_alias(self, physical_name, alias):  # pragma: no cover - 不应调用
            calls["add"] = alias

        def remove_alias(self, alias, physical_name=None):  # pragma: no cover
            calls["remove"] = alias

    monkeypatch.setattr(service_base, "OpenSearchStore", FakeStore)
    RAGService(settings).migrate_legacy_alias()
    assert calls == {}


# ---------------- 后台重建：默认 / 指定模型 ----------------


def test_background_rebuild_default_uses_ensure_index(overrides, settings, monkeypatch):
    svc = RAGService(settings)
    ran: dict = {}

    def _fake_ensure(force_rebuild: bool = False, allow_full_rebuild: bool = True):
        ran["force"] = force_rebuild

    monkeypatch.setattr(svc, "_run_ensure_index", _fake_ensure)
    monkeypatch.setattr(svc, "_store", SimpleNamespace(doc_count=lambda: 42))

    result = svc.start_background_rebuild(force=True)
    assert result["started"] is True
    svc._rebuild_thread.join(timeout=5)
    state = svc.rebuild_state()
    assert state["running"] is False
    assert state["error"] is None
    assert ran == {"force": True}
    assert state["model_id"] == "legacy"


def test_background_rebuild_explicit_model_builds_that_model(
    overrides, settings, monkeypatch
):
    _save({"embedding_models": [_entry("m1"), _entry("m2")]})
    svc = RAGService(settings)
    built: dict = {}
    ensured: dict = {}

    def _fake_build(entry, job_id=None):
        built["id"] = entry["id"]
        return 7

    def _fake_ensure(force_rebuild: bool = False, allow_full_rebuild: bool = True):
        ensured["called"] = True

    monkeypatch.setattr(svc, "_build_model_index", _fake_build)
    monkeypatch.setattr(svc, "_run_ensure_index", _fake_ensure)

    result = svc.start_background_rebuild(force=True, model_id="m2")
    assert result["started"] is True
    svc._rebuild_thread.join(timeout=5)
    state = svc.rebuild_state()
    assert state["running"] is False
    assert state["error"] is None
    assert state["model_id"] == "m2"
    assert built == {"id": "m2"}
    assert ensured == {}, "指定模型构建不得走当前服务模型的重建路径"


def test_build_model_index_targets_alias_and_meta_dir(overrides, settings, monkeypatch):
    _save(
        {
            "embedding_models": [
                _entry("m1", provider="api", model="bge-m3", base_url="https://x/v1"),
            ]
        }
    )
    svc = RAGService(settings)
    calls: dict = {}

    fake_emb = SimpleNamespace(dimension=1024)
    monkeypatch.setattr(
        "app.rag.model_registry.build_embeddings",
        lambda entry, cfg: fake_emb,
    )

    class FakeStore:
        def __init__(self, url, index_name, dimension):
            calls["index_name"] = index_name
            calls["dimension"] = dimension

        def ping(self):
            calls["pinged"] = True

        def doc_count(self, name=None):
            return 5

    monkeypatch.setattr(service_ingest, "OpenSearchStore", FakeStore)

    def _fake_full_rebuild(store, file_fps, use_alias=True, job_id=None, **kw):
        calls["full_rebuild"] = {"use_alias": use_alias, **kw}

    monkeypatch.setattr(svc, "_full_rebuild", _fake_full_rebuild)

    entry = rc.active_embedding_entry(settings)
    n = svc._build_model_index(entry)
    assert n == 5
    alias = f"{settings.opensearch_index}__bge_m3"
    assert calls["index_name"] == alias
    assert calls["dimension"] == 1024
    assert calls["full_rebuild"]["alias"] == alias
    assert calls["full_rebuild"]["embeddings"] is fake_emb
    assert Path(calls["full_rebuild"]["meta_dir"]) == settings.meta_dir / alias
    assert calls["full_rebuild"]["base"] == (
        f"{settings.opensearch_index}_bge_m3_1024_v{IDX_SCHEMA_VERSION}"
    )


# ---------------- 检索路径绝不触发全量重建 ----------------


def test_ensure_index_cached_never_allows_full_rebuild(overrides, settings, monkeypatch):
    svc = RAGService(settings)
    seen: dict = {}

    def _fake_ensure(force_rebuild: bool = False, allow_full_rebuild: bool = True):
        seen["allow_full_rebuild"] = allow_full_rebuild
        return "store"

    monkeypatch.setattr(svc, "ensure_index", _fake_ensure)
    svc._last_ensured_at = 0.0
    assert svc.ensure_index_cached() == "store"
    assert seen["allow_full_rebuild"] is False


def test_index_maintenance_skips_full_rebuild_when_disallowed(
    overrides, settings, monkeypatch
):
    """索引需要重建但调用方禁止（检索路径）：只告警返回，不做同步全量重建。"""
    svc = RAGService(settings)
    svc._serving_entry = rc.embedding_model_entries(settings)[0]
    svc._embeddings = SimpleNamespace(dimension=768)
    rebuilds = {"n": 0}

    class FakeStore:
        index_name = "idx"

        def ping(self):
            pass

        def resolve(self):
            return (None, False)  # 无别名/无物理索引 -> need_rebuild

        def doc_count(self):
            return 0

    fake_store = FakeStore()
    svc._store = fake_store
    monkeypatch.setattr(
        svc, "_full_rebuild", lambda *a, **kw: rebuilds.__setitem__("n", rebuilds["n"] + 1)
    )
    out = svc._run_ensure_index_locked(force_rebuild=False, allow_full_rebuild=False)
    assert out is fake_store
    assert rebuilds["n"] == 0

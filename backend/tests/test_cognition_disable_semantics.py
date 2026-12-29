"""C 停用技能语义测试矩阵：

- `cognition.filters.enabled_skill_keys()` 三态（未知 None / 默认集 / 自定义集）；
- `search_nodes` / `semantic_fallback` / `memory_read` / `learning.worker._candidate_lines`
  对停用技能 digest 的过滤（含分页/total/scope=all/冷缓存不误用默认集/失败开放）；
- 显式 `id` / `path` 读取停用 digest 的标注（INDEX.md 不标注）；
- 原则注入规则收紧（external 未验证需已启用且 active；已验证 verified_in 仍注入；
  self / mixed 显式分支；停用来源尾注标注）；
- `prepare` 偏好读取失败时的定稿语义（不注入技能行 + 记录 prefs_status=unknown）。
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.cognition import filters as cog_filters
from app.cognition.render import principle_injectable, render_methods_text
from app.cognition.schema import norm_name
from app.cognition.search import search_nodes, semantic_fallback
from app.cognition.store import CognitionStore
from app.db import database as dbm
from app.db import models  # noqa: F401 - 注册全部表
from app.db import repository as repo
from app.db.database import Base
from app.skills import prefs as skills_prefs


def _digest(
    nid: str,
    skill: str,
    *,
    title: str | None = None,
    content: str = "咖啡偏好做法示例",
    status: str = "active",
    provenance: str = "external",
    origin: str = "codex",
    slug: str | None = None,
) -> dict:
    return {
        "id": nid,
        "type": "skill_digest",
        "title": title or f"{skill} 技能摘要",
        "content": content,
        "scope": "global",
        "status": status,
        "provenance": provenance,
        "origin": origin,
        "confidence": 0.8,
        "context": "技能摘要",
        "skill_name": skill,
        "skill_source": origin if origin != "manual" else "codex",
        "skill_slug": slug or norm_name(skill),
    }


def _method(
    mid: str,
    *,
    provenance: str = "external",
    sources: list[str] | None = None,
    verified_in: list[dict] | None = None,
    status: str = "active",
) -> dict:
    return {
        "id": mid,
        "type": "method",
        "title": f"原则 {mid}",
        "content": "原则正文内容。",
        "scope": "global",
        "status": status,
        "provenance": provenance,
        "origin": "codex" if provenance in ("external", "mixed") else "manual",
        "confidence": 0.8,
        "context": "测试原则",
        "links": {"sources": list(sources or [])},
        "verified_in": list(verified_in or []),
    }


def _fact(fid: str = "fact-self0001") -> dict:
    return {
        "id": fid,
        "type": "fact",
        "title": "自身事实",
        "content": "用户住北京。",
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.9,
        "context": "个人背景",
    }


def _snapshot(nodes: list[dict]):
    return SimpleNamespace(nodes={n["id"]: n for n in nodes})


@pytest.fixture()
def dbmeta(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(dbm, "db_ready", True)
    monkeypatch.setattr(dbm, "SessionLocal", Session)
    session = Session()

    def _set(raw):
        value = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        repo.set_meta(session, "skill_prefs", value)

    return SimpleNamespace(session=session, Session=Session, set=_set)


class _FakeEmb:
    def embed_query(self, text):
        return [1.0, 0.0]


class _FakeRag:
    def __init__(self):
        self.embeddings = _FakeEmb()
        self.gpu_acquired = 0
        self.gpu_released = 0

    def acquire_gpu(self):
        self.gpu_acquired += 1

    def release_gpu(self):
        self.gpu_released += 1


# ---------------- 偏好 helper ----------------


def test_enabled_skill_keys_unknown_default_and_custom(dbmeta, monkeypatch, caplog):
    # DB 未就绪 → None（不过滤）
    monkeypatch.setattr(dbm, "db_ready", False)
    monkeypatch.setattr(dbm, "SessionLocal", None)
    with caplog.at_level(logging.WARNING, logger=cog_filters.__name__):
        assert cog_filters.enabled_skill_keys() is None
    assert "技能偏好未知" in caplog.text
    monkeypatch.setattr(dbm, "db_ready", True)
    monkeypatch.setattr(dbm, "SessionLocal", dbmeta.Session)

    # 无记录 / custom=false → DEFAULT_ENABLED ∪ ALWAYS_ENABLED（归一化）
    default_keys = cog_filters.enabled_skill_keys()
    assert default_keys is not None
    assert norm_name("humanizer") in default_keys
    assert norm_name("pdf") in default_keys
    assert norm_name("some-custom-skill") not in default_keys
    dbmeta.set({"enabled": ["some-custom-skill"], "hidden": [], "custom": False})
    assert cog_filters.enabled_skill_keys() == default_keys

    # custom=true → 自定义集（+ ALWAYS_ENABLED 扣除 hidden）
    dbmeta.set(
        {
            "enabled": ["alpha-skill", "beta-skill"],
            "hidden": ["brief/code-review"],
            "custom": True,
        }
    )
    custom = cog_filters.enabled_skill_keys()
    assert norm_name("alpha-skill") in custom and norm_name("beta-skill") in custom
    assert norm_name("humanizer") not in custom
    assert norm_name("brief/multi-book-research") in custom
    assert norm_name("brief/code-review") not in custom

    # 空自定义 → 只剩 ALWAYS_ENABLED（内置 brief 模板始终启用），无非 brief 技能
    dbmeta.set({"enabled": [], "hidden": [], "custom": True})
    empty = cog_filters.enabled_skill_keys()
    assert empty == {norm_name(x) for x in cog_filters.ALWAYS_ENABLED}
    assert norm_name("alpha-skill") not in empty and norm_name("humanizer") not in empty

    # JSON 损坏 / 结构非法 → None
    for bad in ("{bad json", "[]", json.dumps({"custom": True, "enabled": "x"})):
        dbmeta.set(bad)
        assert cog_filters.enabled_skill_keys() is None

    # 读取异常 → None（不过滤）
    def _raise_meta(db, key):
        raise RuntimeError("db down")

    monkeypatch.setattr(repo, "get_meta", _raise_meta)
    assert cog_filters.enabled_skill_keys(db=object()) is None


# ---------------- search / semantic_fallback ----------------


def _search_snapshot():
    return _snapshot(
        [
            _digest("digest-a0000001", "Skill A", title="A 摘要"),
            _digest("digest-b0000002", "Skill B", title="B 摘要"),
            {
                "id": "method-m0000003",
                "type": "method",
                "title": "方法原则",
                "content": "咖啡偏好做法示例",
                "scope": "global",
                "status": "active",
                "provenance": "self",
            },
        ]
    )


def test_search_nodes_filters_disabled_digest_and_paginates_after_filter():
    snap = _search_snapshot()
    q = "咖啡偏好做法"
    unfiltered = search_nodes(snap, q, min_score=0)
    assert {m["id"] for m in unfiltered["matches"]} == {
        "digest-a0000001",
        "digest-b0000002",
        "method-m0000003",
    }
    assert unfiltered["total"] == 3

    # 仅启用 skill A：B 的 digest 被过滤，method 不受影响；原始名称也可匹配
    filtered = search_nodes(snap, q, min_score=0, enabled_skill_keys={"Skill A"})
    ids = {m["id"] for m in filtered["matches"]}
    assert "digest-a0000001" in ids and "method-m0000003" in ids
    assert "digest-b0000002" not in ids
    assert filtered["total"] == 2

    # 空集合 = 没有任何启用技能：digest 全过滤，method 保留
    empty = search_nodes(snap, q, min_score=0, enabled_skill_keys=set())
    assert [m["id"] for m in empty["matches"]] == ["method-m0000003"]
    assert empty["total"] == 1

    # scope=all 同样过滤停用 digest
    all_scope = search_nodes(
        snap, q, scopes={"all"}, min_score=0, enabled_skill_keys={norm_name("skill a")}
    )
    all_ids = {m["id"] for m in all_scope["matches"]}
    assert "digest-b0000002" not in all_ids and "digest-a0000001" in all_ids

    # 分页/total/truncated 在过滤后计算
    page1 = search_nodes(
        snap, q, min_score=0, limit=1, offset=0, enabled_skill_keys={"Skill A"}
    )
    assert page1["total"] == 2 and len(page1["matches"]) == 1 and page1["truncated"] is True
    page2 = search_nodes(
        snap, q, min_score=0, limit=1, offset=1, enabled_skill_keys={"Skill A"}
    )
    assert page2["total"] == 2 and page2["truncated"] is False
    assert "digest-b0000002" not in {m["id"] for m in page1["matches"] + page2["matches"]}


def test_semantic_fallback_filters_disabled_digest():
    snap = _search_snapshot()
    rag = _FakeRag()
    unfiltered = semantic_fallback(snap, "完全无关查询", rag, top_k=10, min_score=0.1)
    assert "digest-b0000002" in {m["id"] for m in unfiltered}
    filtered = semantic_fallback(
        snap,
        "完全无关查询",
        rag,
        top_k=10,
        min_score=0.1,
        enabled_skill_keys={"Skill A"},
    )
    ids = {m["id"] for m in filtered}
    assert "digest-a0000001" in ids and "method-m0000003" in ids
    assert "digest-b0000002" not in ids
    assert rag.gpu_acquired == rag.gpu_released


# ---------------- memory_read ----------------


def _seed_store(tmp_path, monkeypatch):
    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    store.add_node(_digest("digest-alpha001", "alpha-skill", title="Alpha 技能摘要", slug="alpha-skill"))
    store.add_node(_digest("digest-beta0001", "beta-skill", title="Beta 技能摘要", slug="beta-skill"))
    store.add_node(
        _digest("digest-gamma001", "humanizer", title="Humanizer 摘要", slug="humanizer")
    )
    store.add_node(
        {
            "id": "method-note0001",
            "type": "method",
            "title": "咖啡方法",
            "content": "咖啡偏好做法示例",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "测试",
        }
    )
    return store


def _memory_tool(store, monkeypatch, *, semantic=False):
    from app.agent.tools import memory as memory_tool

    monkeypatch.setattr(memory_tool, "get_store", lambda settings: store)
    settings = SimpleNamespace(cognition_enabled=True, cognition_semantic_fallback=semantic)
    return memory_tool.make_memory_read_tool(settings, rag=None)


def test_memory_read_query_filters_disabled_and_cold_cache(tmp_path, monkeypatch, dbmeta):
    store = _seed_store(tmp_path, monkeypatch)
    tool = _memory_tool(store, monkeypatch)
    # 冷缓存：从未调用 load_prefs（其默认集会含 humanizer，不能误用）
    monkeypatch.setattr(skills_prefs, "_prefs", None)
    dbmeta.set({"enabled": ["alpha-skill"], "hidden": [], "custom": True})

    res = tool.invoke({"query": "咖啡偏好做法"})
    assert "digest-alpha001" in res["ids"] and "method-note0001" in res["ids"]
    assert "digest-beta0001" not in res["ids"]
    assert "digest-gamma001" not in res["ids"], "冷缓存不得回退 DEFAULT_ENABLED（humanizer）"
    assert res["total"] == 2

    # 分页：total 按过滤后计算
    page1 = tool.invoke({"query": "咖啡偏好做法", "limit": 1, "offset": 0})
    assert len(page1["ids"]) == 1 and page1["total"] == 2 and page1["truncated"] is True
    page2 = tool.invoke({"query": "咖啡偏好做法", "limit": 1, "offset": 1})
    assert len(page2["ids"]) == 1 and page2["truncated"] is False
    assert "digest-beta0001" not in page1["ids"] + page2["ids"]

    # 重新启用 beta → 立即恢复（helper 不缓存）
    dbmeta.set({"enabled": ["alpha-skill", "beta-skill"], "hidden": [], "custom": True})
    restored = tool.invoke({"query": "咖啡偏好做法"})
    assert "digest-beta0001" in restored["ids"] and "digest-alpha001" in restored["ids"]
    assert restored["total"] == 3
    assert "digest-gamma001" not in restored["ids"]

    # DB 未就绪 → 偏好未知 → 不过滤（失败开放）
    monkeypatch.setattr(dbm, "db_ready", False)
    monkeypatch.setattr(dbm, "SessionLocal", None)
    loose = tool.invoke({"query": "咖啡偏好做法"})
    assert {"digest-alpha001", "digest-beta0001", "digest-gamma001"} <= set(loose["ids"])


def test_memory_read_explicit_id_path_annotates_disabled(tmp_path, monkeypatch, dbmeta):
    store = _seed_store(tmp_path, monkeypatch)
    tool = _memory_tool(store, monkeypatch)
    dbmeta.set({"enabled": ["alpha-skill"], "hidden": [], "custom": True})

    by_id_disabled = tool.invoke({"id": "digest-beta0001"})
    assert "对应技能已停用，此摘要仅供参考" in by_id_disabled["content"]
    assert by_id_disabled["ids"] == ["digest-beta0001"]
    by_id_enabled = tool.invoke({"id": "digest-alpha001"})
    assert "对应技能已停用" not in by_id_enabled["content"]

    beta_path = store.file_for_node(_digest("digest-beta0001", "beta-skill", slug="beta-skill"))
    alpha_path = store.file_for_node(_digest("digest-alpha001", "alpha-skill", slug="alpha-skill"))
    by_path_disabled = tool.invoke({"path": beta_path})
    assert "对应技能已停用，此摘要仅供参考" in by_path_disabled["content"]
    by_path_enabled = tool.invoke({"path": alpha_path})
    assert "对应技能已停用" not in by_path_enabled["content"]

    index_page = tool.invoke({"path": "INDEX.md"})
    assert "对应技能已停用" not in index_page["content"]

    # 偏好未知 → 不判定停用、不加标注
    monkeypatch.setattr(dbm, "db_ready", False)
    monkeypatch.setattr(dbm, "SessionLocal", None)
    unknown = tool.invoke({"id": "digest-beta0001"})
    assert "对应技能已停用" not in unknown["content"]


def test_worker_candidate_lines_filters_disabled_digest(tmp_path, monkeypatch, dbmeta):
    from app.learning.worker import _candidate_lines

    store = _seed_store(tmp_path, monkeypatch)
    dbmeta.set({"enabled": ["alpha-skill"], "hidden": [], "custom": True})
    text = _candidate_lines(store, "咖啡偏好做法", None)
    assert "digest-alpha001" in text
    assert "digest-beta0001" not in text
    assert "digest-gamma001" not in text


# ---------------- principle rules ----------------


def _principle_store(tmp_path, monkeypatch):
    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    store.add_node(_digest("digest-alpha001", "alpha-skill", slug="alpha-skill"))
    store.add_node(_digest("digest-beta0001", "beta-skill", slug="beta-skill"))
    store.add_node(
        _digest("digest-arch0001", "alpha-skill", status="archived", slug="alpha-arch")
    )
    store.add_node(
        _digest("digest-stale001", "alpha-skill", status="stale", slug="alpha-stale")
    )
    store.add_node(
        _digest(
            "digest-self0001",
            "self-skill",
            status="active",
            provenance="self",
            origin="manual",
            slug="self-skill",
        )
    )
    store.add_node(_fact("fact-self0001"))
    return store


def test_external_principle_requires_enabled_active_digest_or_verified(tmp_path, monkeypatch):
    store = _principle_store(tmp_path, monkeypatch)
    store.add_node(_method("method-exta0001", sources=["digest-alpha001"]))
    store.add_node(_method("method-extb0001", sources=["digest-beta0001"]))
    store.add_node(_method("method-extarch1", sources=["digest-arch0001"]))
    store.add_node(_method("method-extstale", sources=["digest-stale001"]))
    store.add_node(
        _method(
            "method-extver1",
            sources=["digest-beta0001"],
            verified_in=[{"scope": "global", "run_id": None, "date": "2026-12-29", "record_id": None}],
        )
    )
    snap = store.scan(force=True)
    assert "digest-arch0001" in snap.nodes
    enabled = {"alpha-skill"}
    inject = lambda mid: principle_injectable(  # noqa: E731
        snap.nodes[mid], snap, enabled_skill_keys=enabled, project_scope=None
    )
    assert inject("method-exta0001") is True
    assert inject("method-extb0001") is False
    assert inject("method-extarch1") is False, "archived digest 不作未验证 external 支撑"
    assert inject("method-extstale") is False, "stale digest 不作唯一支撑"
    assert inject("method-extver1") is True, "verified_in 匹配 scope 仍注入（独立于技能开关）"
    # 空启用集：未验证外部原则不注入，已验证仍注入
    assert (
        principle_injectable(
            snap.nodes["method-exta0001"], snap, enabled_skill_keys=set(), project_scope=None
        )
        is False
    )
    assert (
        principle_injectable(
            snap.nodes["method-extver1"], snap, enabled_skill_keys=set(), project_scope=None
        )
        is True
    )


def test_mixed_principle_rules(tmp_path, monkeypatch):
    store = _principle_store(tmp_path, monkeypatch)
    store.add_node(_method("method-mixa0001", provenance="mixed", sources=["digest-beta0001"]))
    store.add_node(_method("method-mixb0001", provenance="mixed", sources=["digest-alpha001"]))
    store.add_node(
        _method("method-mixc0001", provenance="mixed", sources=["fact-self0001", "digest-beta0001"])
    )
    store.add_node(
        _method("method-mixd0001", provenance="mixed", sources=["skill:agent/demo", "digest-beta0001"])
    )
    store.add_node(
        _method("method-mixe0001", provenance="mixed", sources=["digest-self0001"])
    )
    store.add_node(
        _method(
            "method-mixf0001",
            provenance="mixed",
            sources=["digest-beta0001"],
            verified_in=[{"scope": "global", "run_id": None, "date": "2026-12-29", "record_id": None}],
        )
    )
    store.add_node(_method("method-mixg0001", provenance="mixed", sources=[]))
    snap = store.scan(force=True)

    def _inj(mid: str, enabled: set[str]) -> bool:
        return principle_injectable(
            snap.nodes[mid], snap, enabled_skill_keys=enabled, project_scope=None
        )

    enabled = {"alpha-skill"}
    assert _inj("method-mixa0001", enabled) is False, "仅停用外部 digest 来源不注入"
    assert _inj("method-mixb0001", enabled) is True, "已启用且 active 的外部 digest 来源注入"
    assert _inj("method-mixc0001", enabled) is True, "非 digest self 证据（fact）注入"
    assert _inj("method-mixd0001", enabled) is False, "自创技能来源未启用不注入"
    assert _inj("method-mixd0001", enabled | {"demo"}) is True, "启用的自创技能来源注入"
    assert _inj("method-mixe0001", enabled) is False, "停用自创技能 digest 不注入"
    assert _inj("method-mixe0001", enabled | {"self-skill"}) is True
    assert _inj("method-mixf0001", set()) is True, "匹配 scope 的 verified_in 可注入"
    assert _inj("method-mixg0001", enabled) is False, "无来源 mixed 不再兜底放行"


def test_principle_tail_annotates_disabled_source(tmp_path, monkeypatch):
    store = _principle_store(tmp_path, monkeypatch)
    store.add_node(
        _method(
            "method-extver1",
            sources=["digest-beta0001"],
            verified_in=[{"scope": "global", "run_id": None, "date": "2026-12-29", "record_id": None}],
        )
    )
    snap = store.scan(force=True)
    text = render_methods_text(
        snap,
        project_scope=None,
        enabled_skills=[{"name": "alpha-skill", "source": "codex", "primary_source": "codex"}],
    )
    line = next((ln for ln in text.splitlines() if "method-extver1" in ln), "")
    assert line, "verified_in 原则应仍注入"
    assert "digest-beta0001（已停用）" in line


# ---------------- prepare preferences failure semantics ----------------


def test_prepare_prefs_failure_skips_skill_rows_and_records_unknown(
    tmp_path, monkeypatch, caplog
):
    import test_dblock_versions as tdv
    import app.skills as skills_pkg
    from app.cognition.store import CognitionStore

    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    store.add_node(
        {
            "id": "fact-prep0001",
            "type": "fact",
            "title": "准备阶段事实",
            "content": "用户住北京。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "个人背景",
        }
    )
    monkeypatch.setattr(tdv._FakeSettings, "skills_enabled", True)

    def _boom(db):
        raise RuntimeError("prefs db down")

    monkeypatch.setattr(skills_pkg, "load_prefs", _boom)
    with caplog.at_level(logging.WARNING, logger="app.agent.nodes.prepare"):
        state, result = tdv._run_prepare(
            monkeypatch, tmp_path, window_rows=[], memory_summary=None, ledger={}
        )
    runtime = state["runtime"]
    assert runtime["skills_index"]["prefs_status"] == "unknown"
    assert runtime["skills_index"]["visible"] == 0
    contents = "\n".join(str(m.content) for m in tdv._model_messages(state, result))
    assert "认知索引（历史信息" in contents
    assert "准备阶段事实" in contents
    assert "## 启用技能" not in contents
    assert "技能偏好加载失败" in caplog.text


# ---------------- digest 生命周期：停用期间不自动消化 / 不归档 ----------------


def test_disabled_skill_digest_lifecycle_hash_and_archive(tmp_path, monkeypatch):
    from app import runtime_config
    from app.cognition import digest as digest_mod
    from app.cognition.digest import SkillDigestService, _skill_content_hash

    monkeypatch.setattr(runtime_config, "_overrides", {})
    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    skill_file = tmp_path / "skills" / "codex" / "alpha" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("# alpha\n\n旧技能内容，足够长用于测试。", encoding="utf-8")

    def _skill():
        return {
            "name": "alpha",
            "path": str(skill_file),
            "description": "alpha 技能",
            "primary_source": "codex",
            "source": "codex",
            "sources": ["codex"],
            "when_to_use": "需要时",
            "excerpt": skill_file.read_text(encoding="utf-8"),
        }

    old_hash = _skill_content_hash(_skill())
    node = _digest("digest-alpha001", "alpha", slug="alpha")
    node["skill_content_hash"] = old_hash
    store.add_node(node)
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [_skill()])
    settings = SimpleNamespace(data_dir=str(tmp_path / "data"), meta_dir=str(tmp_path / "meta"))
    svc = SkillDigestService(settings, store=store, model=object())
    svc._enabled_names = lambda db=None: set()  # 停用状态

    item = next(i for i in svc.list_digests()["items"] if i["id"] == "digest-alpha001")
    assert item["hash_matches"] is True and item["skill_enabled"] is False

    # 停用期间改了技能文件：hash 不匹配，但 changed 消化候选不含停用技能（不自动触发）
    skill_file.write_text("# alpha\n\n新的技能内容，已经发生变化。", encoding="utf-8")
    item2 = next(i for i in svc.list_digests()["items"] if i["id"] == "digest-alpha001")
    assert item2["hash_matches"] is False and item2["skill_enabled"] is False
    cand_disabled, _ = svc._candidates("changed", None, db=None)
    assert cand_disabled == []

    # 重新启用：changed 候选包含该技能，且 hash 不一致 → up_to_date=False（触发重建）
    svc._enabled_names = lambda db=None: {"alpha"}
    cand_enabled, _ = svc._candidates("changed", None, db=None)
    assert [s["name"] for s in cand_enabled] == ["alpha"]
    snap = store.scan(force=True)
    assert svc._digest_up_to_date(cand_enabled[0], {"digest-alpha001": snap.nodes["digest-alpha001"]}) is False

    # 停用不归档（技能仍在可见列表）；技能真正从扫描结果消失才归档
    assert svc.archive_missing_digests(db=None) == []
    assert store.scan(force=True).nodes["digest-alpha001"]["status"] == "active"
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [])
    archived = svc.archive_missing_digests(db=None)
    assert archived == ["digest-alpha001"]
    assert store.scan(force=True).nodes["digest-alpha001"]["status"] == "archived"

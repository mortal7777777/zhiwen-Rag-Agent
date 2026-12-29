"""认知库文件存储 / 渲染 / 检索 / 读取工具 / 迁移 核心契约测试（V2）。"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.cognition import schema
from app.cognition.render import (
    ROOT_HEADER,
    METHODS_PREFIX,
    principle_injectable,
    render_cognition_blocks,
    render_methods_text,
    render_root_text,
)
from app.cognition.search import default_scopes, search_nodes, semantic_fallback
from app.cognition.store import (
    CognitionConflict,
    CognitionError,
    CognitionStore,
    _is_single_node_file,
)


def _fact(**over):
    data = {
        "type": "fact",
        "title": "用户偏好 PyCharm",
        "content": "用户主要使用 PyCharm 开发。",
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.9,
        "context": "个人开发环境",
    }
    data.update(over)
    return data


def _settings(tmp_path):
    return SimpleNamespace(
        data_dir=str(tmp_path / "data"),
        meta_dir=str(tmp_path / "meta"),
    )


# ---------------- schema / store ----------------


def test_schema_roundtrip_escapes_markdown_heading(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    node = schema.normalize_node(_fact(content="第一行\n## 不是标题\n正文"))
    node["id"] = "fact-aaaa1111"
    written, _snap = store.add_node(node)
    assert written["content"] == "第一行\n## 不是标题\n正文"
    loaded = store.node_by_id("fact-aaaa1111")
    assert loaded is not None
    assert loaded["content"] == "第一行\n## 不是标题\n正文"
    raw = store.read_file("user/facts.md")
    assert "\\## 不是标题" in raw


def test_store_blocks_and_single_node_roundtrip(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    n1, _ = store.add_node(_fact(id="fact-11111111", title="事实一"))
    method_fields = {
        "id": "method-22222222",
        "type": "method",
        "title": "小步验证",
        "content": "改完先跑最小测试。",
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.9,
        "context": "编码任务",
        "verified": "2026-12-25",
    }
    m1, snap = store.add_node(method_fields)
    assert _is_single_node_file("methods/principles/method-22222222.md")
    assert "files" in snap and snap["files"]
    loaded = store.node_by_id("method-22222222")
    assert loaded["title"] == "小步验证"
    assert loaded["content"] == "改完先跑最小测试。"
    snap2 = store.scan(force=True)
    assert set(snap2.nodes) == {"fact-11111111", "method-22222222"}
    # INDEX.md 自动生成且不收录 proposed（文件状态不含 proposed）
    index_text = store.read_file("INDEX.md") or ""
    assert "INDEX.md" in index_text or index_text


def test_validation_rejects_proposed_and_missing_context(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    with pytest.raises(CognitionError):
        store.add_node(_fact(type="preference", context="", status="active"))
    with pytest.raises(CognitionError):
        store.add_node(_fact(status="proposed"))
    with pytest.raises(CognitionError):
        store.add_node(_fact(content="x", status="active", provenance="bogus"))
    with pytest.raises(CognitionError):
        store.add_node(_fact(content="x", scope="project:unspecified", scope_note=""))


def test_scope_migration_moves_block_between_files(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    store.add_node(_fact(id="fact-33333333", title="项目事实", scope="global"))
    assert store.read_file("user/facts.md")
    written, snap, old = store.replace_node(
        "fact-33333333", {"scope": "project:demo-abc123", "scope_note": "demo 项目"}
    )
    assert old["scope"] == "global"
    assert written["scope"] == "project:demo-abc123"
    assert "projects/demo-abc123/facts.md" in snap["files"][-1]["path"]
    assert store.node_by_id("fact-33333333")["scope"] == "project:demo-abc123"
    assert "项目事实" not in (store.read_file("user/facts.md") or "")


def test_principle_sources_bidirectional_and_mixed(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    store.add_node(_fact(id="fact-44444444", title="自身事实"))
    principle, snap = store.add_principle(
        {
            "id": "method-55555555",
            "title": "原则",
            "content": "先测量再修改。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "性能优化",
        },
        ["fact-44444444"],
    )
    assert store.node_by_id("fact-44444444")["links"]["principle_id"] == "method-55555555"
    # 外部 digest 挂入：provenance 从 self → mixed
    store.add_node(
        {
            "id": "digest-66666666",
            "type": "skill_digest",
            "title": "外部技能摘要",
            "content": "核心原则：先测量。",
            "scope": "global",
            "status": "active",
            "provenance": "external",
            "origin": "codex",
            "confidence": 0.8,
            "context": "性能",
            "skill_name": "perf",
            "skill_source": "codex",
        }
    )
    updated, snap2 = store.link_principle_sources("method-55555555", "digest-66666666")
    assert updated["provenance"] == "mixed"
    assert store.node_by_id("digest-66666666")["principle_id"] == "method-55555555"


def test_revert_snapshot_conflict_and_idempotent(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    _, snap1 = store.add_node(_fact(id="fact-77777777", title="待撤销"))
    assert store.check_snapshot_revertible(snap1) == []
    store.revert_snapshot(snap1)
    assert store.node_by_id("fact-77777777") is None
    # 已恢复幂等：再撤销不报冲突
    store.revert_snapshot(snap1)
    # 手改后撤销冲突
    store.add_node(_fact(id="fact-88888888", title="会被改"))
    _, snap2 = store.add_node(_fact(id="fact-99999999", title="另一个"))
    raw_path = store.root / "user" / "facts.md"
    raw_path.write_text(raw_path.read_text(encoding="utf-8") + "\n人工改动\n", encoding="utf-8")
    conflicts = store.check_snapshot_revertible(snap2)
    assert conflicts
    with pytest.raises(CognitionConflict):
        store.revert_snapshot(snap2)


def test_scan_reports_broken_file_without_crash(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    store.add_node(_fact(id="fact-12121212", title="正常"))
    broken = store.root / "user" / "broken.md"
    broken.write_text("## fact-00000000 · 缺正文", encoding="utf-8")
    snap = store.scan(force=True)
    assert "fact-12121212" in snap.nodes
    assert snap.errors


def test_path_traversal_and_meta_rejected(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    for bad in ("../secret.md", "_meta/x.md", "/etc/passwd", ".hidden.md"):
        with pytest.raises(CognitionError):
            store.read_file(bad)


# ---------------- render / budget ----------------


def test_render_index_byte_stable_and_scoped(tmp_path):
    settings = _settings(tmp_path)
    store = CognitionStore(tmp_path / "cognition")
    store.add_node(_fact(id="fact-aaaa0001", title="全局事实"))
    store.add_node(_fact(id="fact-bbbb0002", title="项目事实", scope="project:demo-123456"))
    store.add_node(_fact(id="fact-cccc0003", title="别的项目事实", scope="project:other-999999"))
    r1 = render_cognition_blocks(
        settings,
        store,
        project_dir=None,
        fragments={},
        enabled_skill_names=set(),
        enabled_skills=[],
        has_agents_md=False,
    )
    # 用 store.scope_for_project 对应 project slug 需要先登记项目映射
    project = tmp_path / "demo"
    project.mkdir()
    slug = store.register_project(project)
    store.replace_node("fact-bbbb0002", {"scope": f"project:{slug}", "scope_note": "demo"})
    r2 = render_cognition_blocks(
        settings,
        store,
        project_dir=str(project),
        fragments={},
        enabled_skill_names=set(),
        enabled_skills=[],
        has_agents_md=False,
    )
    r3 = render_cognition_blocks(
        settings,
        store,
        project_dir=str(project),
        fragments={},
        enabled_skill_names=set(),
        enabled_skills=[],
        has_agents_md=False,
    )
    assert r2["root_text"] == r3["root_text"]
    assert r2["methods_text"] == r3["methods_text"]
    assert ROOT_HEADER in r2["root_text"]
    assert "全局事实" in r2["root_text"]
    assert "项目事实" in r2["root_text"]
    assert "别的项目事实" not in r2["root_text"]
    assert "fact-aaaa0001" in r2["injected_ids"]
    # 另一项目隔离：切换项目不注入 demo 项目事实
    other = tmp_path / "other"
    other.mkdir()
    store.register_project(other)
    r_other = render_cognition_blocks(
        settings,
        store,
        project_dir=str(other),
        fragments={},
        enabled_skill_names=set(),
        enabled_skills=[],
        has_agents_md=False,
    )
    assert "项目事实" not in r_other["root_text"]
    assert r1["budget"] >= 2000


def test_methods_index_external_principle_requires_mixed_or_confirm(tmp_path):
    settings = _settings(tmp_path)
    store = CognitionStore(tmp_path / "cognition")
    ext, _ = store.add_node(
        {
            "id": "method-ext00001",
            "type": "method",
            "title": "外部原则",
            "content": "外部原则正文",
            "scope": "global",
            "status": "active",
            "provenance": "external",
            "origin": "codex",
            "confidence": 0.9,
            "context": "外部分析",
        }
    )
    snap = store.scan(force=True)
    assert principle_injectable(ext, snap, enabled_skill_keys=set(), enabled_skills=[]) is False
    self_node, _ = store.add_node(
        {
            "id": "method-self0001",
            "type": "method",
            "title": "自身原则",
            "content": "自身原则正文",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "自身实践",
        }
    )
    text = render_methods_text(store.scan(force=True), enabled_skills=[])
    assert "自身原则" in text
    assert "外部原则" not in text
    # 外部来源挂到自身来源（mixed）：C 停用语义收紧后，mixed 不再无条件兜底放行
    # （有意语义变更）：无来源/无 self 证据/无匹配 verified_in → 不可注入
    store.link_principle_sources("method-self0001", "method-ext00001", add=True)
    # method link 是自身 → 外部：外部 digest（skill_digest）才触发 mixed；node 来源挂入需要直接改 provenance
    store.replace_node("method-ext00001", {"provenance": "mixed"})
    snap2 = store.scan(force=True)
    assert principle_injectable(snap2.nodes["method-ext00001"], snap2, enabled_skill_keys=set(), enabled_skills=[]) is False
    # 挂入非 digest 的 self 来源（method-self0001 provenance=self）后 mixed 可注入
    store.link_principle_sources("method-ext00001", "method-self0001", add=True)
    snap3 = store.scan(force=True)
    assert principle_injectable(snap3.nodes["method-ext00001"], snap3, enabled_skill_keys=set(), enabled_skills=[]) is True


def test_render_budget_degradation_reports_truncated(tmp_path):
    settings = _settings(tmp_path)
    store = CognitionStore(tmp_path / "cognition")
    for i in range(60):
        store.add_node(
            _fact(
                id=f"fact-budget{i:04d}",
                title=f"事实{i}" + "长" * 60,
                content="内容" * 80,
            )
        )
    rendered = render_cognition_blocks(
        settings,
        store,
        fragments={},
        enabled_skill_names=set(),
        enabled_skills=[],
        has_agents_md=False,
        max_chars=2000,
    )
    total = len(rendered["root_text"]) + len(rendered["methods_text"])
    assert rendered["budget"] == 2000
    assert total <= 2600
    assert rendered["truncated"] is True


# ---------------- search / scope ----------------


def _seed_search(store):
    store.add_node(_fact(id="fact-pref0001", title="咖啡偏好", content="用户早上喜欢喝美式咖啡", scope="global"))
    store.add_node(
        _fact(
            id="fact-demo0002",
            title="演示项目端口",
            content="demo 项目前端跑在 5173 端口",
            scope="project:demo-abc123",
            scope_note="demo",
        )
    )
    store.add_node(
        _fact(
            id="fact-other003",
            title="其他项目密钥位置",
            content="other 项目的配置在 /opt/other",
            scope="project:other-fff999",
            scope_note="other",
        )
    )
    store.add_node(_fact(id="fact-stale004", title="过期咖啡做法", content="咖啡过期做法", scope="global", status="stale", review_after="2026-01-01"))


def test_keyword_search_default_scope_isolation_and_pagination(tmp_path):
    store = CognitionStore(tmp_path / "cognition")
    _seed_search(store)
    snap = store.scan(force=True)
    # 默认 scope：global + project:demo + task
    res = search_nodes(snap, "咖啡", scopes=default_scopes("project:demo-abc123"), limit=20, offset=0)
    ids = [m["id"] for m in res["matches"]]
    assert "fact-pref0001" in ids
    # 其他项目默认不可见
    assert "fact-other003" not in [m["id"] for m in search_nodes(snap, "密钥位置", scopes=default_scopes("project:demo-abc123"))["matches"]]
    # 显式 scope 可见（A1 BM25 后单泛词正文命中分低于默认门槛，改用标题词验证 scope 过滤）
    other = search_nodes(snap, "密钥位置", scopes={"project:other-fff999"})
    assert [m["id"] for m in other["matches"]] == ["fact-other003"]
    # 全库
    all_res = search_nodes(snap, "项目", scopes=None)
    assert len(all_res["matches"]) >= 2
    # 分页
    page1 = search_nodes(snap, "咖啡", scopes=None, limit=1, offset=0)
    page2 = search_nodes(snap, "咖啡", scopes=None, limit=1, offset=1)
    assert page1["total"] >= 2
    assert len(page1["matches"]) == 1
    assert page1["matches"][0]["id"] != page2["matches"][0]["id"]
    assert page1["truncated"] is True
    # type 过滤
    only_pref = search_nodes(snap, "咖啡", scopes=None, types=["preference"])
    assert only_pref["matches"] == []
    # stale 结果带状态
    stale = search_nodes(snap, "咖啡", scopes=None)
    assert any(m["status"] == "stale" for m in stale["matches"])


class _FakeEmb:
    def __init__(self):
        self.calls = 0

    def embed_query(self, text):
        self.calls += 1
        return [1.0, 0.0]

    def embed_documents(self, texts):
        self.calls += 1
        return [[1.0, 0.0] for _ in texts]


class _FakeRag:
    def __init__(self):
        self.embeddings = _FakeEmb()
        self.gpu_acquired = 0
        self.gpu_released = 0

    def acquire_gpu(self):
        self.gpu_acquired += 1

    def release_gpu(self):
        self.gpu_released += 1


def test_semantic_fallback_only_when_called_and_guards_gpu(tmp_path, monkeypatch):
    store = CognitionStore(tmp_path / "cognition")
    _seed_search(store)
    snap = store.scan(force=True)
    rag = _FakeRag()

    class _Vec:
        def __init__(self, vec):
            self.vec = vec

    # rag.embeddings.embed_query 返回 list；semantic_fallback 内部可能用 numpy/余弦
    res = semantic_fallback(snap, "咖啡", rag, scopes=default_scopes(None), top_k=5, min_score=0.35)
    assert rag.gpu_acquired >= 1 and rag.gpu_released == rag.gpu_acquired
    assert isinstance(res, list)
    assert res and res[0]["id"] == "fact-pref0001"
    assert res[0]["score"] >= 0.35
    # 无 rag → 空，不报错
    assert semantic_fallback(snap, "咖啡", None) == []


# ---------------- read tool ----------------


def test_memory_read_tool_id_path_query_and_caps(tmp_path, monkeypatch):
    from app.agent.tools import memory as memory_tool

    store = CognitionStore(tmp_path / "cognition")
    _seed_search(store)
    long_page = store.root / "user" / "long_page.md"
    long_page.parent.mkdir(parents=True, exist_ok=True)
    long_page.write_text("# 长页面\n\n" + "长" * 12000, encoding="utf-8")
    project = tmp_path / "demo"
    project.mkdir()
    slug = store.register_project(project)
    monkeypatch.setattr(memory_tool, "get_store", lambda settings: store)
    settings = SimpleNamespace(cognition_enabled=True, cognition_semantic_fallback=False)
    tool = memory_tool.make_memory_read_tool(settings, rag=None, project_dir=str(project), conv_id=1)

    # id 读取 + # 归一化
    out = tool.invoke({"id": "#fact-pref0001"})
    assert "用户早上喜欢喝美式咖啡" in out["content"]
    assert out["ids"] == ["fact-pref0001"]
    # path 读取 + 越界/未知
    page = tool.invoke({"path": "user/facts.md"})
    assert page["ids"]
    rejected = tool.invoke({"path": "../secret.md"})
    assert "不可访问" in rejected["content"] or "仅支持" in rejected["content"] or rejected["ids"] == []
    # query 默认 scope 不含其他项目；显式 scope 可见（标题词查询，见上条 A1 说明）
    q = tool.invoke({"query": "密钥位置"})
    assert q["ids"] == []
    q2 = tool.invoke({"query": "密钥位置", "scope": "project:other-fff999"})
    assert q2["ids"] == ["fact-other003"]
    q_all = tool.invoke({"query": "演示项目端口", "scope": "all"})
    assert "fact-demo0002" in q_all["ids"]
    # limit/offset 分页
    q3 = tool.invoke({"query": "咖啡", "limit": 1, "offset": 0})
    assert len(q3["ids"]) == 1
    q4 = tool.invoke({"query": "咖啡", "limit": 1, "offset": 1})
    assert q4["ids"] and q4["ids"] != q3["ids"]
    # type 过滤
    q5 = tool.invoke({"query": "咖啡", "type": "preference"})
    assert q5["ids"] == []
    # 8000 字符上限 + offset 续读
    long_out = tool.invoke({"path": "user/long_page.md"})
    assert len(long_out["content"]) <= memory_tool.MAX_CHARS
    assert long_out["truncated"] is True
    long_next = tool.invoke({"path": "user/long_page.md", "offset": 6000})
    assert long_next["content"] and long_next["content"] != long_out["content"]
    # section
    sec = tool.invoke({"path": "user/facts.md", "section": "fact-pref0001"})
    assert "咖啡偏好" in sec["content"]
    # 关闭认知库：返回说明不报错
    off = memory_tool.make_memory_read_tool(
        SimpleNamespace(cognition_enabled=False, cognition_semantic_fallback=False)
    ).invoke({"query": "咖啡"})
    assert "关闭" in off["content"]
    assert off["ids"] == []
    # 缺参数
    assert "请提供" in tool.invoke({})["content"]


def test_memory_read_semantic_only_when_0_hits_and_flag_on(tmp_path, monkeypatch):
    from app.agent.tools import memory as memory_tool

    store = CognitionStore(tmp_path / "cognition")
    _seed_search(store)
    monkeypatch.setattr(memory_tool, "get_store", lambda settings: store)
    rag = _FakeRag()
    calls = {"embed": 0}
    orig = rag.embeddings.embed_query

    def _embed(text):
        calls["embed"] += 1
        return orig(text)

    rag.embeddings.embed_query = _embed
    # 默认 false：0 命中不触发 embedding
    off_tool = memory_tool.make_memory_read_tool(
        SimpleNamespace(cognition_enabled=True, cognition_semantic_fallback=False), rag=rag
    )
    res = off_tool.invoke({"query": "完全不相关的火星词"})
    assert res["ids"] == []
    assert calls["embed"] == 0
    # 开：0 命中触发语义兜底（mock 向量与所有节点相似 → 命中）
    on_tool = memory_tool.make_memory_read_tool(
        SimpleNamespace(cognition_enabled=True, cognition_semantic_fallback=True), rag=rag
    )
    res2 = on_tool.invoke({"query": "完全不相关的火星词"})
    assert calls["embed"] >= 1
    assert "语义兜底" in res2["content"]
    assert rag.gpu_acquired >= 1 and rag.gpu_released == rag.gpu_acquired


def test_memory_read_limit_and_content_limit_wiring():
    from app.agent.utils import _TOOL_CONTENT_LIMITS

    assert _TOOL_CONTENT_LIMITS["memory_read"] == 8000


# ---------------- migration ----------------


def _mem_db():
    from app.db import models  # noqa: F401
    from app.db.database import Base

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_migration_plan_and_apply_idempotent(tmp_path):
    from app.cognition.migration import apply_migration, plan_node
    from app.db.models import LearningAction, Memory

    db = _mem_db()
    db.add_all(
        [
            Memory(content="用户喜欢喝美式咖啡", category="preference", status="active", created_at=None),
            Memory(content="用户是软件工程专业学生", category="profile", status="active"),
            Memory(content="demo 项目用 FastAPI 开发", category="project", status="active"),
            Memory(content="某次踩坑教训：先写测试", category="lesson", status="active"),
            Memory(content="未匹配项目的决策：用 SQLite", category="decision", status="active"),
            Memory(content="旧的其他信息", category="other", status="archived"),
        ]
    )
    db.commit()
    rows = [
        {
            "id": m.id,
            "content": m.content,
            "category": m.category,
            "status": m.status,
            "created_at": (m.created_at or "2026-12-01T10:00:00").isoformat()
            if hasattr(m.created_at, "isoformat")
            else "2026-12-01T10:00:00",
            "source_conversation_id": None,
        }
        for m in db.query(Memory).order_by(Memory.id).all()
    ]
    store = CognitionStore(tmp_path / "cognition")
    settings = _settings(tmp_path)
    project = tmp_path / "demo"
    project.mkdir()
    store.register_project(project)
    # 项目命中需要内容含项目名（slug 或 name）——预登记 slug 为 demo-hash；match_project 按名称/slug/dir 名
    projects = [
        (norm, slug, __import__("pathlib").Path(norm).name)
        for norm, slug in store.load_projects().items()
    ]
    plan = plan_node(rows[0], projects, settings)
    assert plan["node"]["type"] == "preference"
    assert plan["node"]["scope"] == "global"
    plan_project = plan_node(rows[2], projects, settings)
    assert plan_project["node"]["scope"].startswith("project:demo")
    plan_archived = plan_node(rows[5], projects, settings)
    assert plan_archived["node"]["status"] == "archived"
    plan_lesson = plan_node(rows[3], projects, settings)
    assert plan_lesson["node"]["type"] == "experience"
    assert plan_lesson["review"] is True
    plan_decision = plan_node(rows[4], projects, settings)
    assert plan_decision["proposed"] is True

    # dry-run 不写认知文件
    rep_dry = apply_migration(store, db, settings, rows=rows, dry_run=True)
    assert rep_dry["dry_run"] is True
    assert store.scan(force=True).nodes == {}
    # apply
    rep = apply_migration(store, db, settings, rows=rows, dry_run=False)
    snap = store.scan(force=True)
    assert len(snap.nodes) >= 4
    # 旧表未改
    assert db.query(Memory).count() == 6
    # 幂等重跑跳过
    rep2 = apply_migration(store, db, settings, rows=rows, dry_run=False)
    assert rep2.get("skipped", 0) >= 1 or len(store.scan(force=True).nodes) == len(snap.nodes)
    # 未匹配项目决策只记 proposed learning_actions
    proposed = db.query(LearningAction).filter(LearningAction.trigger == "migration").all()
    assert proposed and all(a.status == "proposed" for a in proposed)
    # 导出/映射元数据
    assert (store.meta_dir / "legacy_memories.json").is_file()
    assert (store.meta_dir / "legacy_memories_export.json").is_file()


# ---------------- B1 canonical 唯一键 / 重复键迁移幂等 ----------------

_DIGEST_EXTENDED = {
    "skill_name": "demo-skill",
    "skill_source": "codex",
    "skill_sources": ["codex", "hermes"],
    "skill_slug": "demo-skill",
    "skill_path": "codex/demo-skill/SKILL.md",
    "skill_content_hash": "a" * 64,
    "summary": "演示技能摘要",
    "applicable_when": "需要演示时",
    "not_applicable_when": "不适用时",
    "preconditions": ["前置一"],
    "steps_digest": ["步骤一", "步骤二"],
    "cautions": ["注意一"],
    "conflicts": ["冲突一"],
    "digest_version": 2,
    "generated_at": "2026-12-29",
    "generated_by": "digest",
}


def _frontmatter_keys(text: str) -> list[str]:
    lines = text.splitlines()
    assert lines[0] == "---"
    keys: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.strip():
            keys.append(line.split(":", 1)[0])
    return keys


def _block_meta_keys(block: str) -> list[str]:
    keys: list[str] = []
    for line in block.splitlines()[1:]:
        if not line.strip():
            break
        match = re.match(r"^- ([a-z][a-z0-9_]*): ", line)
        if match:
            keys.append(match.group(1))
    assert keys, "块应至少包含一条元数据"
    return keys


def _sample_nodes() -> dict[str, dict]:
    digest = {
        "id": "digest-aaaa1111",
        "type": "skill_digest",
        "title": "演示技能",
        "content": "摘要正文",
        "scope": "global",
        "status": "active",
        "provenance": "external",
        "origin": "codex",
        "confidence": 0.8,
        "context": "技能摘要",
        **_DIGEST_EXTENDED,
    }
    method = {
        "id": "method-bbbb2222",
        "type": "method",
        "title": "小步验证",
        "content": "改完先跑最小测试。",
        "scope": "global",
        "status": "active",
        "provenance": "external",
        "origin": "codex",
        "confidence": 0.9,
        "context": "编码任务",
        "verified_in": [{"scope": "global", "run_id": 1, "date": "2026-12-29", "record_id": None}],
        "source_refs": ["digest-aaaa1111"],
        "applicable_when": "改代码后",
        "steps_digest": ["跑最小测试"],
        "generated_at": "2026-12-29",
    }
    note = {
        "id": "note-cccc3333",
        "type": "note",
        "title": "笔记一条",
        "content": "记下要点。",
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.7,
        "context": "学习记录",
        "summary": "要点",
    }
    fact = {
        "id": "fact-dddd4444",
        "type": "fact",
        "title": "用户偏好 PyCharm",
        "content": "用户主要使用 PyCharm 开发。",
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.9,
        "context": "个人开发环境",
    }
    return {"digest": digest, "method": method, "note": note, "fact": fact}


def test_canonical_output_keys_unique_for_four_node_kinds():
    nodes = _sample_nodes()
    # 单节点文件：skill_digest / method / note
    for kind in ("digest", "method", "note"):
        text = schema.canonical_node_file(nodes[kind])
        keys = _frontmatter_keys(text)
        assert len(keys) == len(set(keys)), f"{kind} 有重复键：{keys}"
        assert keys.count("id") == 1 and keys.count("type") == 1 and keys.count("title") == 1
    digest_keys = _frontmatter_keys(schema.canonical_node_file(nodes["digest"]))
    for key in _DIGEST_EXTENDED:
        assert digest_keys.count(key) == 1, f"digest 扩展键 {key} 应恰好出现一次"
    # 条目块：fact
    block = schema.canonical_block(nodes["fact"])
    block_keys = _block_meta_keys(block)
    assert len(block_keys) == len(set(block_keys)), f"block 有重复键：{block_keys}"
    # normalize_node 输出已完整覆盖核心字段，_extra_fields 不再吐键
    for kind, raw in nodes.items():
        assert schema._extra_fields(schema.normalize_node(raw)) == {}, kind


def _duplicate_frontmatter_keys(text: str, keys: set[str]) -> str:
    lines = text.splitlines()
    end = lines.index("---", 1)
    dup = [line for line in lines[1:end] if line.split(":", 1)[0] in keys]
    return "\n".join(lines[:end] + dup + lines[end:]) + "\n"


def test_duplicated_key_legacy_file_parse_then_canonical_is_idempotent_and_equivalent():
    nodes = _sample_nodes()
    original = schema.normalize_node(nodes["digest"])
    canonical = schema.canonical_node_file(original)
    # 模拟旧写入器产物：同一批扩展键在 frontmatter 末尾重复一遍
    legacy_text = _duplicate_frontmatter_keys(canonical, set(_DIGEST_EXTENDED))
    assert len(_frontmatter_keys(legacy_text)) > len(_frontmatter_keys(canonical))
    parsed, err = schema.parse_node_file(legacy_text)
    assert err is None and parsed is not None
    assert parsed == original
    rewritten = schema.canonical_node_file(parsed)
    keys = _frontmatter_keys(rewritten)
    assert len(keys) == len(set(keys))
    # 重新解析 + 再次 canonical 字节幂等，语义字段逐个相等
    reparsed, err2 = schema.parse_node_file(rewritten)
    assert err2 is None and reparsed is not None
    assert reparsed == parsed == original
    assert schema.canonical_node_file(reparsed) == rewritten
    # 冻结字节：与修复后的 canonical 完全一致
    assert rewritten == canonical


def test_duplicated_key_legacy_block_parse_canonical_idempotent():
    original = schema.normalize_node(_sample_nodes()["fact"])
    block = schema.canonical_block(original)
    # 旧块同样可能带重复元数据行：把每条元数据行重复一遍
    lines = block.splitlines()
    head, meta_end = lines[0], next(
        (i for i in range(1, len(lines)) if not lines[i].strip()), len(lines)
    )
    legacy_block = "\n".join(
        [head] + lines[1:meta_end] + lines[1:meta_end] + lines[meta_end:]
    )
    parsed_nodes, errors = schema.parse_blocks(legacy_block)
    assert errors == []
    assert len(parsed_nodes) == 1
    assert schema.normalize_node(parsed_nodes[0]) == original
    rewritten = schema.canonical_block(parsed_nodes[0])
    keys = _block_meta_keys(rewritten)
    assert len(keys) == len(set(keys))
    reparsed, errors2 = schema.parse_blocks(rewritten)
    assert errors2 == [] and schema.normalize_node(reparsed[0]) == original
    assert schema.canonical_block(reparsed[0]) == rewritten

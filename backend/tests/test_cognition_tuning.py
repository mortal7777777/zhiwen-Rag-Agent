"""认知库调优回归：检索最低分门槛、默认索引预算与默认存储路径。"""

from __future__ import annotations

from types import SimpleNamespace

from app import runtime_config
from app.cognition import search as cognition_search
from app.cognition import store as cognition_store
from app.cognition.render import render_cognition_blocks
from app.cognition.store import CognitionStore
from app.config import PROJECT_ROOT


def _node(nid: str, *, title: str, content: str = "", when_to_use: str = "") -> dict:
    return {
        "id": nid,
        "type": "method",
        "title": title,
        "content": content,
        "when_to_use": when_to_use,
        "scope": "global",
        "status": "active",
        "provenance": "self",
    }


def test_search_min_score_filters_low_signal_false_hits():
    snapshot = SimpleNamespace(
        nodes={
            "method-info000001": _node(
                "method-info000001",
                title="信息图模板",
                content="支持推荐分享，每个方案附带示例图。",
            ),
            "method-coffee0001": _node(
                "method-coffee0001",
                title="咖啡偏好",
                content="用户早上喜欢喝美式咖啡。",
            ),
        }
    )
    # 只在正文共享“推荐”一个泛词：默认门槛挡住
    false_query = "推荐一家附近好吃的火锅店"
    hit = cognition_search.search_nodes(snapshot, false_query)
    assert hit["matches"] == [] and hit["total"] == 0
    # 关闭门槛可复现弱命中（调试/评测）
    loose = cognition_search.search_nodes(snapshot, false_query, min_score=0)
    assert [m["id"] for m in loose["matches"]] == ["method-info000001"]
    # A1 起改为 BM25：单个泛词仅命中正文（无标题/IDF 信号弱）在默认门槛下被过滤，
    # 传 min_score=0 仍能取到原始低分命中（旧公式 1 × 1.5 恰好等于门槛 1.5）
    single = cognition_search.search_nodes(snapshot, "推荐")
    assert single["matches"] == []
    single_loose = cognition_search.search_nodes(snapshot, "推荐", min_score=0)
    assert [m["id"] for m in single_loose["matches"]] == ["method-info000001"]
    # 标题命中正常通过（IDF 取小语料平滑下限，标题权重 3 + 标题包含加成）
    coffee = cognition_search.search_nodes(snapshot, "咖啡")
    assert [m["id"] for m in coffee["matches"]] == ["method-coffee0001"]


def test_memory_read_applies_min_score_then_semantic_fallback_can_trigger(tmp_path, monkeypatch):
    from app.agent.tools import memory as memory_tool

    store = CognitionStore(tmp_path / "cognition")
    store.add_node(
        {
            "id": "method-info000001",
            "type": "method",
            "title": "信息图模板",
            "content": "支持推荐分享，每个方案附带示例图。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "信息图",
        }
    )
    monkeypatch.setattr(memory_tool, "get_store", lambda settings: store)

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

    rag = _FakeRag()
    tool = memory_tool.make_memory_read_tool(
        SimpleNamespace(cognition_enabled=True, cognition_semantic_fallback=True),
        rag=rag,
    )
    out = tool.invoke({"query": "推荐一家附近好吃的火锅店"})
    assert "语义兜底" in out["content"]
    assert rag.gpu_acquired >= 1 and rag.gpu_released == rag.gpu_acquired


def test_default_cognition_root_matches_project_data_and_env_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("COGNITION_DIR", raising=False)
    monkeypatch.delenv("DATA_DIR", raising=False)
    assert cognition_store.default_cognition_root() == PROJECT_ROOT / "data" / "cognition"

    data_dir = tmp_path / "custom-data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    assert cognition_store.default_cognition_root() == data_dir / "cognition"

    explicit = tmp_path / "explicit-cognition"
    monkeypatch.setenv("COGNITION_DIR", str(explicit))
    assert cognition_store.default_cognition_root() == explicit


def test_default_cognition_index_budget_is_18000(tmp_path, monkeypatch):
    assert runtime_config._SPECS["cognition_index_max_chars"].default == 18000
    monkeypatch.setattr(runtime_config, "_overrides", {})
    store = CognitionStore(tmp_path / "cognition")
    rendered = render_cognition_blocks(
        SimpleNamespace(),
        store,
        fragments={},
        enabled_skill_names=set(),
        enabled_skills=[],
        has_agents_md=False,
    )
    assert rendered["budget"] == 18000

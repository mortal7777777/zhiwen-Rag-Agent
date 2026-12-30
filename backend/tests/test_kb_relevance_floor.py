"""Agent 知识库相关度下限（2026-12-04）：按**原始 rerank_score** 逐条过滤。

背景：近 200 次运行里 18.8% 的知识库来源精排分 <0.05、24.6% <0.2，
低分片段仍在喂给模型。下限加在工具出口（不改检索管道），默认 0.15，0=关闭。
判定必须用原始 rerank_score——检索层排序用的 _adjusted 分数带书名加分，
会把无关块抬过线。
"""

from __future__ import annotations

from types import SimpleNamespace

from langchain_core.documents import Document

import app.agent.tools.kb as kb_module
from app import runtime_config
from app.agent.tools.kb import execute_knowledge_search, make_knowledge_base_tool


def _doc(score, content: str = "内容", path: str = "book.pdf", page: int = 1) -> Document:
    metadata = {
        "source": path,
        "relative_path": path,
        "page": page,
        "pages": [page],
    }
    if score is not None:
        metadata["rerank_score"] = score
    return Document(page_content=content, metadata=metadata)


class _FakeRetriever:
    def __init__(self, docs: list[Document]) -> None:
        self.docs = docs

    def invoke(self, _query: str) -> list[Document]:
        return list(self.docs)


class _FakeRag:
    """knowledge_base_search 工具所需的最小 RAGService 替身。"""

    def __init__(self, docs: list[Document], settings=None) -> None:
        self.docs = docs
        self.settings = settings or SimpleNamespace()

    def retrieve(self, query: str, scope_paths=None) -> list[Document]:
        return list(self.docs)

    def acquire_gpu(self) -> None:
        return None

    def release_gpu(self) -> None:
        return None

    def enrich_result_with_vision(self, result: dict, query: str) -> None:
        return None


def _tool(rag: _FakeRag, *, crag: bool = False):
    return make_knowledge_base_tool(
        rag,
        [0],
        crag,
        0.45,
        # CRAG 兜底要求联网开启（provider != off）；不启用的用例不会被触发
        "duckduckgo",
        "",
        5,
        allow_web_fallback=crag,
    )


# ---------------- execute_knowledge_search（纯函数） ----------------


def test_filters_below_raw_rerank_score_inclusive_boundary():
    docs = [
        _doc(0.05, "低分"),
        _doc(0.1499, "接近"),
        _doc(0.15, "边界"),
        _doc(0.5, "高分"),
    ]
    result = execute_knowledge_search(
        "q", _FakeRetriever(docs), [0], min_score=0.15
    )
    assert [r["content"] for r in result["results"]] == ["边界", "高分"]
    assert [r["score"] for r in result["results"]] == [0.15, 0.5]
    assert "2 条低于相关度下限 0.15" in result["summary"]


def test_min_score_zero_disables_filter():
    docs = [_doc(0.01), _doc(0.5)]
    result = execute_knowledge_search("q", _FakeRetriever(docs), [0], min_score=0.0)
    assert len(result["results"]) == 2
    assert "已过滤" not in result["summary"]


def test_docs_without_score_are_kept():
    """缺分数元数据的块视为未知而不是低分（防御降级路径误清空结果）。"""
    docs = [_doc(None, "无分数"), _doc(0.01, "低分")]
    result = execute_knowledge_search("q", _FakeRetriever(docs), [0], min_score=0.2)
    assert [r["content"] for r in result["results"]] == ["无分数"]
    assert result["results"][0]["score"] == 0.0


def test_parent_score_fallback_used_when_rerank_missing():
    doc = Document(
        page_content="旧索引",
        metadata={"source": "a.pdf", "relative_path": "a.pdf", "parent_score": 0.4},
    )
    result = execute_knowledge_search(
        "q", _FakeRetriever([doc]), [0], min_score=0.15
    )
    assert len(result["results"]) == 1
    assert result["results"][0]["score"] == 0.4


def test_all_below_floor_returns_empty_results():
    docs = [_doc(0.01, "a"), _doc(0.05, "b")]
    result = execute_knowledge_search(
        "q", _FakeRetriever(docs), [0], min_score=0.15
    )
    assert result["results"] == []
    assert result["summary"].startswith("知识库检索到 0 条相关内容")


def test_filtered_docs_do_not_consume_source_indices():
    """被过滤的片段不分配引用编号（编号只给真正进上下文的来源）。"""
    counter = [0]
    docs = [_doc(0.01, "低分"), _doc(0.5, "高分", page=2)]
    result = execute_knowledge_search(
        "q", _FakeRetriever(docs), counter, min_score=0.15
    )
    assert [r["index"] for r in result["results"]] == [1]
    assert counter[0] == 1


# ---------------- 工具出口：effective_or 读取与 CRAG 兜底 ----------------


def test_tool_reads_effective_floor_default_and_override(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    rag = _FakeRag([_doc(0.05, "低分"), _doc(0.5, "高分")])
    tool = _tool(rag)

    out = tool.invoke({"query": "q"})
    assert [r["content"] for r in out["results"]] == ["高分"]

    # 设置页保存 0 = 关闭过滤；读点在调用时取，不需要重建工具
    monkeypatch.setattr(runtime_config, "_overrides", {"agent_kb_min_score": 0})
    out = tool.invoke({"query": "q"})
    assert [r["content"] for r in out["results"]] == ["低分", "高分"]


def test_tool_reads_settings_attr_channel(monkeypatch):
    """settings 属性（env/config）通道也要生效，不只是 DB 覆盖。"""
    monkeypatch.setattr(runtime_config, "_overrides", {})
    rag = _FakeRag(
        [_doc(0.05, "低分"), _doc(0.5, "高分")],
        settings=SimpleNamespace(agent_kb_min_score=0.3),
    )
    out = _tool(rag).invoke({"query": "q"})
    assert [r["content"] for r in out["results"]] == ["高分"]


def test_all_filtered_triggers_crag_web_fallback(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    calls: list[str] = []

    def fake_web(query, provider, api_key, max_results, *args, **kwargs):
        calls.append(query)
        return {
            "query": query,
            "results": [
                {"title": "网页", "url": "https://example.test/x", "snippet": "摘要"}
            ],
            "summary": "联网搜索到 1 条结果",
        }

    monkeypatch.setattr(kb_module, "execute_web_search", fake_web)
    rag = _FakeRag([_doc(0.01, "噪声")])
    out = _tool(rag, crag=True).invoke({"query": "问题"})

    assert out["results"] == []
    assert calls == ["问题"]
    assert out["fallback_web"][0]["type"] == "web"
    assert "补充联网" in out["summary"]


def test_no_fallback_when_web_disabled(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    calls: list[str] = []

    def fake_web(query, *args, **kwargs):  # pragma: no cover - 不应被调用
        calls.append(query)
        return {"results": [], "summary": ""}

    monkeypatch.setattr(kb_module, "execute_web_search", fake_web)
    rag = _FakeRag([_doc(0.01, "噪声")])
    out = _tool(rag, crag=False).invoke({"query": "问题"})

    assert out["results"] == []
    assert calls == []
    assert "fallback_web" not in out

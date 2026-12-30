"""来源跨调用去重：同源内容沿用引用编号，不再重复进上下文/来源卡片。"""

from __future__ import annotations

import app.agent.tools.web_search as web_module
from app.agent.tools import extract_sources
from app.agent.tools.common import assign_source_index, source_dedupe_key
from app.agent.tools.kb import execute_knowledge_search
from app.agent.tools.web_search import make_web_search_tool
from langchain_core.documents import Document


def _doc(content: str, path: str = "book.pdf", page: int = 1) -> Document:
    return Document(
        page_content=content,
        metadata={
            "rerank_score": 0.8,
            "source": path,
            "relative_path": path,
            "page": page,
            "pages": [page],
        },
    )


class _FakeRetriever:
    def __init__(self, batches: list[list[Document]]) -> None:
        self._batches = list(batches)
        self._calls = 0

    def invoke(self, _query: str) -> list[Document]:
        batch = self._batches[min(self._calls, len(self._batches) - 1)]
        self._calls += 1
        return batch


def test_source_dedupe_key_web_and_kb():
    web = {"type": "web", "url": "https://example.com/a#frag"}
    assert source_dedupe_key(web) == "web:https://example.com/a"
    assert source_dedupe_key({"type": "web", "url": ""}) == ""

    kb = {"type": "kb", "relative_path": "a.pdf", "page": 1, "content": "正文"}
    same = {"type": "kb", "relative_path": "a.pdf", "page": 1, "content": "正文"}
    other = {"type": "kb", "relative_path": "a.pdf", "page": 2, "content": "正文"}
    assert source_dedupe_key(kb) == source_dedupe_key(same)
    assert source_dedupe_key(kb) != source_dedupe_key(other)


def test_assign_source_index_reuses_index_on_duplicate():
    counter = [0]
    seen: dict[str, int] = {}
    first = {"type": "web", "url": "https://a.test/x"}
    assert assign_source_index(first, counter, seen) is False
    assert first["index"] == 1

    dup = {"type": "web", "url": "https://a.test/x"}
    assert assign_source_index(dup, counter, seen) is True
    assert dup["index"] == 1
    assert dup.get("duplicate") is True
    assert counter[0] == 1

    other = {"type": "web", "url": "https://b.test/y"}
    assert assign_source_index(other, counter, seen) is False
    assert other["index"] == 2


def test_knowledge_search_dedupes_across_calls():
    doc_a = _doc("同一段内容")
    doc_b = _doc("另一段内容", page=2)
    retriever = _FakeRetriever([[doc_a], [doc_a, doc_b]])
    counter = [0]
    seen: dict[str, int] = {}

    first = execute_knowledge_search("q1", retriever, counter, seen)
    second = execute_knowledge_search("q2", retriever, counter, seen)

    assert [r["index"] for r in first["results"]] == [1]
    assert [r["index"] for r in second["results"]] == [1, 2]
    assert second["results"][0]["duplicate"] is True
    assert second["results"][0]["content"] == "（与 [1] 同源，内容见该条）"
    assert second["results"][1].get("duplicate") is not True
    assert counter[0] == 2
    assert "重复" in second["summary"]


def test_web_tool_dedupes_same_url(monkeypatch):
    calls = {"n": 0}

    def fake_execute(*_args, **_kwargs):
        calls["n"] += 1
        return {
            "query": "q",
            "results": [
                {
                    "title": "标题",
                    "url": "https://example.com/page",
                    "snippet": f"摘要 {calls['n']}",
                }
            ],
            "summary": "联网搜索到 1 条结果",
        }

    monkeypatch.setattr(web_module, "execute_web_search", fake_execute)
    counter = [0]
    seen: dict[str, int] = {}
    tool = make_web_search_tool("duckduckgo", "", 5, counter, seen=seen)

    first = tool.invoke({"query": "q1"})
    second = tool.invoke({"query": "q2"})

    assert first["results"][0]["index"] == 1
    assert second["results"][0]["index"] == 1
    assert second["results"][0]["duplicate"] is True
    assert second["results"][0]["snippet"] == "（与 [1] 同源，链接见该条）"
    assert "重复" in second["summary"]
    assert counter[0] == 1


def test_extract_sources_skips_duplicates():
    result = {
        "results": [
            {"index": 1, "type": "web", "url": "https://a", "title": "A"},
            {
                "index": 1,
                "type": "web",
                "url": "https://a",
                "title": "A",
                "duplicate": True,
            },
            {"index": 2, "type": "web", "url": "https://b", "title": "B"},
        ]
    }
    sources = extract_sources(result)
    assert [s["index"] for s in sources] == [1, 2]


def test_renumber_subagent_sources_dedupes_across_branches():
    from app.agent.nodes.subagent import _renumber_subagent_sources

    def branch(title: str) -> dict:
        return {
            "sources": [
                {
                    "index": 1,
                    "type": "web",
                    "url": "https://same.test/x",
                    "title": title,
                }
            ]
        }

    counter = [10]
    seen: dict[str, int] = {}
    merged = _renumber_subagent_sources([branch("A"), branch("B")], counter, seen)
    assert [item["index"] for item in merged] == [11, 11]
    assert merged[1]["duplicate"] is True
    assert counter[0] == 11

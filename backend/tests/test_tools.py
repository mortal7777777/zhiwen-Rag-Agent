"""Agent 工具纯函数单测：联网结果可信度标注。"""

from __future__ import annotations

from langchain_core.documents import Document

from app.agent.tools import _credibility_for, execute_knowledge_search
from app.permissions import describe_tool_call, is_sensitive_tool


def test_credibility_high():
    assert _credibility_for("https://www.reuters.com/world/")[0] == "high"
    assert _credibility_for("https://www.gov.cn/zhengce/")[0] == "high"
    assert _credibility_for("https://news.bbc.com/")[0] == "high"


def test_credibility_medium():
    assert _credibility_for("https://www.zhihu.com/question/1")[0] == "medium"


def test_credibility_unknown_domain_not_default_medium():
    """未知域名不再默认 medium：降到 unknown（按中低可信处理，需交叉核验）。"""
    cred, reason = _credibility_for("https://example.com/unknown")
    assert cred == "unknown"
    assert "未知" in reason


def test_credibility_high_official_docs_and_media():
    assert _credibility_for("https://docs.python.org/3/")[0] == "high"
    assert _credibility_for("https://api-docs.deepseek.com/")[0] == "high"
    assert _credibility_for("https://www.yicai.com/news/")[0] == "high"
    assert _credibility_for("https://www.ithome.com/0/")[0] == "high"


def test_credibility_low():
    assert _credibility_for("https://www.reddit.com/r/tech/")[0] == "low"
    assert _credibility_for("https://t.co/abc")[0] == "low"
    assert _credibility_for("")[0] == "low"


def test_add_document_is_sensitive():
    assert is_sensitive_tool("add_document", {})
    desc = describe_tool_call("add_document", {"filename": "notes.md"})
    assert "notes.md" in desc and "知识库" in desc


class _FakeRetriever:
    def __init__(self, docs: list[Document]):
        self.docs = docs

    def invoke(self, _query: str) -> list[Document]:
        return self.docs


def test_knowledge_search_keeps_all_results_and_full_parent_text():
    """回归：工具层不得再把检索层给的多书/宽泛题结果腰斩到 3 条或 550 字。"""
    content = "甲" * 900  # parent_max_chunk_size 上限内的完整段落
    docs = [
        Document(page_content=content, metadata={"source": f"book-{i}"})
        for i in range(8)
    ]
    counter = [0]

    result = execute_knowledge_search("对比这几本书", _FakeRetriever(docs), counter)

    assert len(result["results"]) == 8
    assert counter[0] == 8
    assert all(item["content"].endswith(content) for item in result["results"])
    assert all("…" not in item["content"] for item in result["results"])


def test_compact_kb_model_result_strips_redundant_fields_only():
    """模型视角瘦身只去冗余键：正文/来源/图片语义不变，原始 result 不被修改。"""
    import copy

    from app.agent.tools import extract_sources
    from app.agent.tools.kb import compact_kb_model_result

    result = {
        "query": "q",
        "summary": "知识库检索到 2 条相关内容",
        "results": [
            {
                "type": "kb",
                "content": "正文一",
                "score": 0.9,
                "source": "a.pdf",
                "page": 3,
                "pages": [3],
                "relative_path": "a.pdf",
                "images": [],
                "index": 1,
            },
            {
                "type": "kb",
                "content": "（与 [1] 同源，内容见该条）",
                "score": 0.5,
                "source": "b.pdf",
                "page": 4,
                "pages": [4, 5],
                "relative_path": "dir/b.pdf",
                "images": [{"path": "x.png"}],
                "index": 2,
                "duplicate": True,
            },
        ],
    }
    raw = copy.deepcopy(result)
    out = compact_kb_model_result(result)
    assert result == raw
    a, b = out["results"]
    assert a["content"] == "正文一" and a["score"] == 0.9 and a["source"] == "a.pdf"
    assert a["page"] == 3 and a["index"] == 1
    for key in ("type", "relative_path", "pages", "images"):
        assert key not in a
    assert b["pages"] == [4, 5] and b["relative_path"] == "dir/b.pdf"
    assert b["images"] == [{"path": "x.png"}]
    assert "duplicate" not in b and "type" not in b
    # 来源卡片从原始 result 抽取（重复项按 duplicate 过滤；relative_path 仍在原始结果里）
    srcs = extract_sources(result)
    assert [s["relative_path"] for s in srcs] == ["a.pdf"]
    assert result["results"][1]["relative_path"] == "dir/b.pdf"

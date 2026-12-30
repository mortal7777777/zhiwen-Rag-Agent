"""索引运维单测：文档内寻址 ID、per-doc 删除请求、别名切换、增量应用流程。

不依赖 GPU / OpenSearch / 网络：store 用桩 HTTP 客户端，service 用桩 store。
"""

from __future__ import annotations

import json

import pytest

from langchain_core.documents import Document

from app.config import Settings
from app.rag.service import RAGService
from app.rag.store import OpenSearchStore, chunk_doc_id


# ---------------- chunk_doc_id（文档内内容寻址） ----------------


def test_chunk_doc_id_scoped_by_document():
    content = "同一段内容"
    assert chunk_doc_id("a.pdf", content) == chunk_doc_id("a.pdf", content)  # 稳定
    assert chunk_doc_id("a.pdf", content) != chunk_doc_id("b.pdf", content)  # 跨文件独立
    assert chunk_doc_id("", content) != chunk_doc_id("a.pdf", content)  # 无路径退化


# ---------------- store：桩 HTTP 客户端 ----------------


class _Resp:
    def __init__(self, status: int = 200, payload: dict | None = None):
        self.status_code = status
        self._payload = payload if payload is not None else {}

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _RecorderClient:
    """记录请求的桩客户端；alias_map 模拟 GET /_alias/{name} 的响应。"""

    def __init__(self, alias_map: dict | None = None):
        self.calls: list[tuple] = []
        self.alias_map = alias_map or {}

    def request(self, method: str, path: str, **kw):
        self.calls.append((method, path, kw))
        return _Resp()

    def get(self, path: str):
        self.calls.append(("GET", path, {}))
        data = self.alias_map.get(path)
        if data is None:
            return _Resp(status=404)
        return _Resp(payload=data)

    def head(self, path: str):
        self.calls.append(("HEAD", path, {}))
        return _Resp(status=404)

    def post(self, path: str, **kw):
        self.calls.append(("POST", path, kw))
        return _Resp()


def _store_with(client: _RecorderClient) -> OpenSearchStore:
    store = OpenSearchStore(url="http://stub:9200", index_name="kb_alias", dimension=8)
    store.client = client
    return store


def test_delete_by_document_targets_relative_path_field():
    client = _RecorderClient()
    store = _store_with(client)
    store.delete_by_document("子目录/书.pdf")
    method, path, kw = client.calls[-1]
    assert method == "POST"
    assert "/_delete_by_query" in path and "refresh=true" in path
    assert kw["json"] == {"query": {"term": {"metadata_relative_path": "子目录/书.pdf"}}}


def test_swap_alias_removes_old_and_adds_new():
    client = _RecorderClient(alias_map={"/_alias/kb_alias": {"kb_alias_old": {}}})
    store = _store_with(client)
    store.swap_alias("kb_alias_new")
    method, path, kw = client.calls[-1]
    assert (method, path) == ("POST", "/_aliases")
    actions = kw["json"]["actions"]
    assert {"remove": {"index": "kb_alias_old", "alias": "kb_alias"}} in actions
    assert {"add": {"index": "kb_alias_new", "alias": "kb_alias"}} in actions


def test_swap_alias_first_time_only_adds():
    client = _RecorderClient()  # 别名不存在
    store = _store_with(client)
    store.swap_alias("kb_alias_new")
    actions = client.calls[-1][2]["json"]["actions"]
    assert actions == [{"add": {"index": "kb_alias_new", "alias": "kb_alias"}}]


# ---------------- service：增量应用流程（删/改/增 + 账本同步） ----------------


class _StubStore:
    """只记录调用的桩 store（不触 OpenSearch）。"""

    def __init__(self):
        self.deleted: list[str] = []
        self.bulk_sizes: list[int] = []
        self.refreshes = 0
        self.count = 0

    def delete_by_document(self, relative_path: str, **kw) -> int:
        self.deleted.append(relative_path)
        return 2

    def bulk_index(
        self,
        chunks,
        embeddings,
        batch_size=64,
        target=None,
        batch_guard=None,
        refresh=True,
    ) -> int:
        self.bulk_sizes.append(len(chunks))
        self.count += len(chunks)
        return len(chunks)

    def refresh_index(self, target=None) -> None:
        self.refreshes += 1

    def doc_count(self, index=None) -> int:
        return self.count


class _FakeEmbeddings:
    dimension = 8

    def embed_documents(self, texts, batch_size=64):
        return [[0.0] * self.dimension for _ in texts]


def _service(tmp_path) -> RAGService:
    settings = Settings(data_dir=tmp_path / "data", meta_dir=tmp_path / "meta")
    settings.ensure_dirs()
    service = RAGService(settings)
    service._embeddings = _FakeEmbeddings()
    service._loader_kwargs = lambda report=None: {
        "layout_pdf": False,
        "pdf_workers": 1,
        **({"report": report} if report is not None else {}),
    }
    return service


def test_apply_incremental_delete_modify_add(tmp_path):
    service = _service(tmp_path)
    data_dir = service.settings.data_dir
    (data_dir / "keep.md").write_text("保留的内容。" * 30, encoding="utf-8")
    (data_dir / "mod.md").write_text("修改后的内容。" * 30, encoding="utf-8")
    (data_dir / "new.md").write_text("新增的内容。" * 30, encoding="utf-8")

    file_fps = service._compute_file_fingerprints()
    old_fps = {
        "keep.md": file_fps["keep.md"],
        "mod.md": "old-fingerprint",
        "gone.md": "gone-fingerprint",
    }
    service._save_meta(
        old_fps,
        [
            Document(page_content="gone parent", metadata={"relative_path": "gone.md"}),
            Document(page_content="mod parent", metadata={"relative_path": "mod.md"}),
        ],
        child_count=2,
    )

    store = _StubStore()
    service._apply_incremental(
        store,
        file_fps,
        old_fps,
        added=["new.md"],
        changed=["mod.md"],
        removed=["gone.md"],
    )

    # 删除与修改都先删旧块；只有新增/修改才重嵌（逐文件写入以便失败隔离）
    assert set(store.deleted) == {"mod.md", "gone.md"}
    assert len(store.bulk_sizes) == 2 and all(n > 0 for n in store.bulk_sizes)
    assert store.refreshes == 1, "整批只 refresh 一次"

    # 账本文件集 = 当前 data/ 内容；已删文件的 parent 副本被移除
    manifest = json.loads(service._manifest_file().read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {"keep.md", "mod.md", "new.md"}
    chunks = json.loads(service._chunks_file().read_text(encoding="utf-8"))
    rels = [c["metadata"].get("relative_path") for c in chunks["chunks"]]
    assert "gone.md" not in rels
    assert "new.md" in rels and "mod.md" in rels


def test_apply_incremental_removal_only_never_embeds(tmp_path):
    """纯删除：零嵌入，只删块 + 同步账本。"""
    service = _service(tmp_path)
    data_dir = service.settings.data_dir
    (data_dir / "keep.md").write_text("保留的内容。" * 30, encoding="utf-8")

    file_fps = service._compute_file_fingerprints()
    old_fps = {**file_fps, "gone.md": "gone-fingerprint"}
    service._save_meta(
        old_fps,
        [Document(page_content="gone parent", metadata={"relative_path": "gone.md"})],
        child_count=1,
    )

    store = _StubStore()
    service._apply_incremental(
        store, file_fps, old_fps, added=[], changed=[], removed=["gone.md"]
    )

    assert store.deleted == ["gone.md"]
    assert store.bulk_sizes == []  # 零嵌入
    assert store.refreshes == 0, "没有写入就不 refresh"
    manifest = json.loads(service._manifest_file().read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {"keep.md"}


def test_apply_incremental_isolates_bad_file(tmp_path, monkeypatch):
    """单个坏文件不能拖垮整库：其余文件照常索引，坏文件保留旧指纹待重试。"""
    import app.rag.service.ingest as ingest_mod

    service = _service(tmp_path)
    data_dir = service.settings.data_dir
    (data_dir / "good.md").write_text("正常内容。" * 30, encoding="utf-8")
    (data_dir / "bad.md").write_text("损坏内容。" * 30, encoding="utf-8")

    file_fps = service._compute_file_fingerprints()
    old_fps = {"good.md": "old-good", "bad.md": "old-bad"}
    service._save_meta(old_fps, [], child_count=0)

    def fake_load(root, rels=None, **kw):
        rel = next(iter(rels or []))
        if rel == "bad.md":
            raise ValueError("corrupt file")
        return [
            Document(
                page_content="正常内容。" * 30,
                metadata={"relative_path": "good.md", "source": "good.md"},
            )
        ]

    monkeypatch.setattr(ingest_mod, "load_documents", fake_load)
    store = _StubStore()
    service._apply_incremental(
        store,
        file_fps,
        old_fps,
        added=["good.md", "bad.md"],
        changed=[],
        removed=[],
    )

    assert len(store.bulk_sizes) == 1 and store.bulk_sizes[0] > 0
    manifest = json.loads(service._manifest_file().read_text(encoding="utf-8"))
    assert manifest["files"]["good.md"] == file_fps["good.md"]
    assert manifest["files"]["bad.md"] == "old-bad", "失败文件保留旧指纹以便重试"


# ---------------- store：原生检索/聚合能力 ----------------


class _PayloadClient(_RecorderClient):
    """按调用顺序返回预设 JSON 的桩客户端（用于解析类方法单测）。"""

    def __init__(self, payloads: list[dict] | None = None):
        super().__init__()
        self.payloads = list(payloads or [])

    def _next(self) -> dict:
        return self.payloads.pop(0) if self.payloads else {}

    def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        return _Resp(payload=self._next())

    def post(self, path, **kw):
        self.calls.append(("POST", path, kw))
        return _Resp(payload=self._next())


class _TwoDimEmbeddings:
    dimension = 2

    def embed_documents(self, texts, batch_size=64):
        return [[0.1, 0.2] for _ in texts]


def test_search_bodies_exclude_source_and_add_highlight():
    client = _PayloadClient([{"hits": {"hits": []}}, {"hits": {"hits": []}}])
    store = _store_with(client)

    store.search_vector([0.1, 0.2], 5)
    vector_body = client.calls[-1][2]["json"]
    assert vector_body["_source"] == {"excludes": ["vector", "content_seg"]}
    assert vector_body["track_total_hits"] is False

    store.search_bm25("检索", 5)
    bm25_body = client.calls[-1][2]["json"]
    assert bm25_body["_source"] == {"excludes": ["vector", "content_seg"]}
    highlight = bm25_body["highlight"]
    assert highlight["fields"]["content_seg"]["number_of_fragments"] == 2
    assert highlight["pre_tags"] == ["[[hl]]"]
    assert highlight["post_tags"] == ["[[/hl]]"]


def test_msearch_builds_ndjson_and_parses_responses():
    client = _PayloadClient(
        [
            {
                "responses": [
                    {"hits": {"hits": [{"_id": "c1", "_source": {"content": "x", "metadata": {}}}]}},
                    {"hits": {"hits": []}},
                ]
            }
        ]
    )
    store = _store_with(client)

    dense, sparse = store.search_hybrid([0.1, 0.2], "RAG", 3)

    method, path, kw = client.calls[-1]
    assert (method, path) == ("POST", "/_msearch")
    lines = kw["content"].decode("utf-8").strip().split("\n")
    assert len(lines) == 4
    assert lines[0] == '{"index": "kb_alias"}'
    assert dense[0].metadata["_id"] == "c1"
    assert sparse == []


def test_msearch_error_raises():
    client = _PayloadClient(
        [{"responses": [{"error": {"type": "x"}}, {"hits": {"hits": []}}]}]
    )
    store = _store_with(client)
    with pytest.raises(RuntimeError):
        store.msearch([{"body": {"query": {}}}, {"body": {"query": {}}}])


def test_bulk_index_refresh_flag():
    client = _RecorderClient()
    store = _store_with(client)
    chunk = Document(page_content="内容", metadata={"relative_path": "a.md"})

    store.bulk_index([chunk], _TwoDimEmbeddings(), batch_size=4, refresh=False)
    assert not any("_refresh" in path for _m, path, _k in client.calls)

    store.bulk_index([chunk], _TwoDimEmbeddings(), batch_size=4, refresh=True)
    refresh_calls = [c for c in client.calls if "_refresh" in c[1]]
    assert len(refresh_calls) == 1


def test_related_documents_uses_mlt_and_collapse():
    seed = {"hits": {"hits": [{"_id": "c1"}, {"_id": "c2"}]}}
    related = {
        "hits": {
            "hits": [
                {
                    "_score": 1.2,
                    "_source": {"content": "外层", "metadata": {"relative_path": "b.md"}},
                    "inner_hits": {
                        "best": {
                            "hits": {
                                "hits": [
                                    {
                                        "_source": {
                                            "content": "命中片段",
                                            "metadata": {
                                                "relative_path": "b.md",
                                                "source": "b.md",
                                                "page": 3,
                                            },
                                        }
                                    }
                                ]
                            }
                        }
                    },
                }
            ]
        }
    }
    client = _PayloadClient([seed, related])
    store = _store_with(client)

    result = store.related_documents("a.md", limit=5)

    seed_body = client.calls[0][2]["json"]
    assert seed_body["query"] == {"term": {"metadata_relative_path": "a.md"}}
    mlt_body = client.calls[1][2]["json"]
    mlt = mlt_body["query"]["bool"]["must"][0]["more_like_this"]
    assert mlt["fields"] == ["content_seg"]
    assert mlt["like"][0]["_id"] == "c1"
    assert mlt_body["collapse"]["field"] == "metadata_relative_path"
    assert result["items"][0]["page"] == 3
    assert result["items"][0]["snippet"] == "命中片段"


def test_tag_suggestions_filters_numeric_and_stats_aggregation():
    tag_payload = {
        "hits": {"total": {"value": 2}},
        "aggregations": {
            "sig": {
                "buckets": [
                    {"key": "检索增强", "score": 0.5, "doc_count": 3, "bg_count": 5},
                    {"key": "12", "score": 0.1, "doc_count": 1, "bg_count": 2},
                ]
            }
        },
    }
    stats_payload = {
        "hits": {"total": {"value": 7}},
        "aggregations": {
            "by_path": {
                "buckets": [
                    {"key": "a.md", "doc_count": 5, "max_page": {"value": 9}}
                ]
            },
            "by_parse_backend": {"buckets": [{"key": "paddle", "doc_count": 4}]},
        },
    }
    client = _PayloadClient([tag_payload, stats_payload])
    store = _store_with(client)

    tags = store.tag_suggestions("a.md", size=5)
    assert [t["tag"] for t in tags["tags"]] == ["检索增强"]
    assert tags["indexed"] is True
    tag_body = client.calls[0][2]["json"]["aggs"]["sig"]["significant_text"]
    assert tag_body["field"] == "content_seg"

    stats = store.stats(top_docs=10)
    assert stats["doc_count"] == 7
    assert stats["by_path"][0]["max_page"] == 9
    assert stats["by_parse_backend"][0]["backend"] == "paddle"

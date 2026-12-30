"""OpenSearch 存储层：索引管理、批量写入、kNN / BM25 检索。

直接使用 REST API（httpx），不依赖 opensearch-py。

命名约定（v3，见 docs/INDEX_REDESIGN_PLAN.md）：
- 逻辑索引名（index_name）= 别名，读写检索都经由它；
- 物理索引 = {逻辑名}_{模型标签}_{维度}_v{schema版本}_{时间戳}；
- 全量重建写新物理索引后原子切换别名（蓝绿，可回滚），再清理旧物理索引；
- 兼容：解析不到别名但存在同名物理索引（旧脚本显式指定索引名）时按裸索引使用。

索引结构：
  - content                  原始文本
  - content_seg              jieba 分词后的文本（whitespace 分词器，供 BM25 词级匹配）
  - metadata                 元数据（只存不建索引）
  - metadata_source          文件名（keyword，展示/兼容）
  - metadata_relative_path   文档相对路径（keyword，per-doc 删除/过滤的精确键）
  - metadata_page            页码（integer）
  - vector                   knn_vector（HNSW + 余弦相似度）

块 _id 为文档内内容寻址：md5(relative_path + "\\x00" + content)。
同文件同内容重写 = 覆盖（幂等）；跨文件同内容 = 两块并存、各删各的。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time

import httpx
from langchain_core.documents import Document

from .utils import jieba_tokenize

logger = logging.getLogger(__name__)

# 索引 schema 版本：改块 ID 方案 / 元数据字段 / 命名语义时 +1（自动触发全量重建）
# 1 = 单块；2 = parent-child + metadata_source；3 = 文档内寻址 + relative_path + 别名制
IDX_SCHEMA_VERSION = 4

# 检索响应瘦身：vector（768 维浮点）与 content_seg（分词副本）对调用方无用，
# 每次 k=60 的两路检索不回传可省数百 KB；高亮走索引，不依赖 _source。
SEARCH_SOURCE_EXCLUDES = ("vector", "content_seg")

# 高亮标记：不用 <em>，前端按标记切段渲染 <mark>，避免 v-html 与转义问题。
HIGHLIGHT_PRE = "[[hl]]"
HIGHLIGHT_POST = "[[/hl]]"


def slugify(text: str) -> str:
    """把模型名转成索引名安全标签（bge-base-zh-v1.5 → bge_base_zh_v1_5）。"""
    return re.sub(r"[^0-9a-zA-Z]+", "_", text).strip("_").lower() or "idx"


def chunk_doc_id(relative_path: str, content: str) -> str:
    """块 _id：文档内内容寻址（同文件同内容稳定，跨文件互不干扰）。"""
    key = f"{relative_path}\x00{content}" if relative_path else content
    return hashlib.md5(key.encode("utf-8")).hexdigest()


class OpenSearchStore:
    """OpenSearch 客户端封装（index_name 为逻辑名/别名）。"""

    def __init__(
        self,
        url: str = "http://localhost:9200",
        index_name: str = "rag_knowledge_base",
        dimension: int = 768,
        timeout: float = 180,
    ):
        self.url = url.rstrip("/")
        self.index_name = index_name
        self.dimension = dimension
        # 本机 OpenSearch 必须绕过系统代理：FlClash 等代理接管后，
        # 本地 9200 的 bulk 请求会经代理层超时（WinError 10060）。
        # 经 make_local_client 同时规避 localhost 的 ::1 2s 拒绝延迟。
        # Accept-Encoding 不含 zstd：httpx 0.28 装了 zstandard 时会声明 zstd，
        # 但没有 zstd 解码器，OpenSearch 回 zstd 响应时读 body 挂到超时。
        from ..network import make_local_client

        self.client = make_local_client(base_url=self.url, timeout=timeout)

    # ---------- 基础操作 ----------

    def ping(self) -> dict:
        """连接检查，返回 OpenSearch 版本信息。"""
        return self._request("GET", "/")

    # 瞬时故障重试路径：查询类操作为幂等读，节点压力窗口的
    # 502/503/连接错误短退避重试即可消化（2026-09-18：本机出现过
    # 数秒级的 "all shards failed" 窗口，用户检索被打断）。
    _RETRYABLE_PATHS = ("_search", "_msearch", "_count", "_delete_by_query")

    def _request(self, method: str, path: str, **kwargs) -> dict:
        attempts = 3 if any(p in path for p in self._RETRYABLE_PATHS) else 1
        for attempt in range(attempts):
            try:
                response = self.client.request(method, path, **kwargs)
                if response.status_code in (502, 503) and attempt < attempts - 1:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                response.raise_for_status()
                return response.json()
            except (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout):
                if attempt < attempts - 1:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise

    # ---------- 索引解析（别名 → 物理索引） ----------

    def _alias_target(self, alias: str | None = None) -> str | None:
        """别名指向的物理索引名；不存在（或不是别名）时返回 None。"""
        name = alias or self.index_name
        response = self.client.get(f"/_alias/{name}")
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except Exception:
            return None
        names = sorted(data.keys())
        return names[0] if names else None

    def resolve(self) -> tuple[str | None, bool]:
        """解析当前可写索引：返回 (物理索引名, 是否经别名解析)。

        别名解析优先；退化兼容同名物理索引（旧脚本显式指定索引名的场景）。
        """
        target = self._alias_target()
        if target:
            return target, True
        if self.client.head(f"/{self.index_name}").status_code == 200:
            return self.index_name, False
        return None, False

    def resolve_write_index(self) -> str | None:
        return self.resolve()[0]

    def index_exists(self) -> bool:
        return self.resolve()[0] is not None

    def create_index(self, name: str, dimension: int | None = None) -> None:
        """按固定名创建 k-NN 索引（裸索引场景；别名场景用 create_physical_index）。"""
        self._request("PUT", f"/{name}", json=self._index_body(dimension))
        logger.info("索引 %s 创建完成（维度 %d）", name, dimension or self.dimension)

    def create_physical_index(self, base: str, dimension: int | None = None) -> str:
        """创建带时间戳的物理索引，返回其名字（不挂别名，写完由 swap_alias 切换）。"""
        physical = f"{base}_{time.strftime('%Y%m%d_%H%M%S')}"
        self._request("PUT", f"/{physical}", json=self._index_body(dimension))
        logger.info("物理索引 %s 创建完成（维度 %d）", physical, dimension or self.dimension)
        return physical

    def swap_alias(self, physical: str, alias: str | None = None) -> None:
        """把别名原子指向新物理索引（先摘旧挂载，再挂新的）。"""
        name = alias or self.index_name
        actions = []
        current = self._alias_target(name)
        if current and current != physical:
            actions.append({"remove": {"index": current, "alias": name}})
        actions.append({"add": {"index": physical, "alias": name}})
        self._request("POST", "/_aliases", json={"actions": actions})
        logger.info("别名 %s → %s", name, physical)

    # ---------- 多模型索引别名（每个 embedding 模型一个） ----------

    def alias_target(self, alias: str | None = None) -> str | None:
        """别名指向的物理索引名（公开版，供迁移/健康检查使用）。"""
        return self._alias_target(alias)

    def add_alias(self, physical: str, alias: str) -> None:
        """给已存在的物理索引挂一个别名（幂等：别名已存在则跳过）。"""
        if not alias or self._alias_target(alias):
            return
        self._request(
            "POST",
            "/_aliases",
            json={"actions": [{"add": {"index": physical, "alias": alias}}]},
        )
        logger.info("别名 %s → %s（新增）", alias, physical)

    def remove_alias(self, alias: str, physical: str | None = None) -> None:
        """摘除别名挂载（不动物理索引）。"""
        target = physical or self._alias_target(alias)
        if not alias or not target:
            return
        self._request(
            "POST",
            "/_aliases",
            json={"actions": [{"remove": {"index": target, "alias": alias}}]},
        )
        logger.info("别名 %s 已从 %s 摘除", alias, target)

    def list_aliases(self, prefix: str) -> list[str]:
        """列出以 prefix 开头的别名（多模型健康检查/迁移用）。"""
        if not prefix:
            return []
        response = self.client.get(f"/_cat/aliases/{prefix}*?format=json&h=alias")
        if response.status_code != 200:
            return []
        try:
            rows = response.json()
        except Exception:
            return []
        return sorted(
            {
                str(row.get("alias", ""))
                for row in rows
                if str(row.get("alias", "")).startswith(prefix)
            }
        )

    def list_physical_indices(self, prefix: str) -> list[str]:
        """列出以 prefix 开头的物理索引（用于重建后清理旧索引）。"""
        if not prefix:
            return []
        response = self.client.get(f"/_cat/indices/{prefix}*?format=json&h=index")
        if response.status_code != 200:
            return []
        try:
            rows = response.json()
        except Exception:
            return []
        return sorted(
            {
                str(row.get("index", ""))
                for row in rows
                if str(row.get("index", "")).startswith(prefix)
            }
        )

    def delete_index(self, name: str | None = None) -> None:
        target = name or self.index_name
        self._request("DELETE", f"/{target}")
        logger.info("索引 %s 已删除", target)

    def doc_count(self, index: str | None = None) -> int:
        data = self._request("GET", f"/{index or self.index_name}/_count")
        return int(data.get("count", 0))

    def _index_body(self, dimension: int | None = None) -> dict:
        return {
            "settings": {
                "index": {
                    "knn": True,
                    "number_of_shards": 1,
                    "number_of_replicas": 0,
                },
                "analysis": {
                    "analyzer": {
                        "cn_word": {
                            "type": "custom",
                            "tokenizer": "whitespace",
                            "filter": ["lowercase"],
                        }
                    }
                },
            },
            "mappings": {
                "properties": {
                    "content": {"type": "text"},
                    "content_seg": {"type": "text", "analyzer": "cn_word"},
                    "metadata": {"type": "object", "enabled": False},
                    "metadata_source": {"type": "keyword"},
                    "metadata_relative_path": {"type": "keyword"},
                    "metadata_page": {"type": "integer"},
                    "metadata_parse_backend": {"type": "keyword"},
                    "metadata_ocr_conf": {"type": "float"},
                    "metadata_image_count": {"type": "integer"},
                    "vector": {
                        "type": "knn_vector",
                        "dimension": dimension or self.dimension,
                        "method": {
                            "name": "hnsw",
                            "space_type": "cosinesimil",
                            "engine": "lucene",
                        },
                    },
                }
            },
        }

    # ---------- 写入 ----------

    def bulk_index(
        self,
        chunks: list[Document],
        embeddings,
        batch_size: int = 64,
        target: str | None = None,
        batch_guard=None,
        refresh: bool = True,
    ) -> int:
        """本地嵌入后，把原文、分词文本、元数据、向量批量写入 OpenSearch。

        batch_guard：可选的上下文管理器，仅包住每批 embedding 调用
        （索引与检索共用 GPU 许可，不能整段重建持锁数分钟）。

        refresh=False：整批写完先不 refresh，由调用方在结束时统一
        `refresh_index()`；增量入库按文件调用，逐文件 refresh 会成为大头。
        """
        if not chunks:
            return 0
        index = target or self.index_name
        total = 0
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            texts = [doc.page_content for doc in batch]
            if batch_guard is not None:
                with batch_guard():
                    vectors = embeddings.embed_documents(texts, batch_size=batch_size)
            else:
                vectors = embeddings.embed_documents(texts, batch_size=batch_size)
            if len(vectors) != len(batch):
                # zip 会静默截断/错位：宁可显式失败，也不写入错配的向量
                raise RuntimeError(
                    f"嵌入数量与文档数量不一致：{len(vectors)} != {len(batch)}"
                )
            lines: list[str] = []
            for doc, vector in zip(batch, vectors):
                rel_path = str(doc.metadata.get("relative_path") or "")
                lines.append(
                    json.dumps(
                        {
                            "index": {
                                "_index": index,
                                "_id": chunk_doc_id(rel_path, doc.page_content),
                            }
                        }
                    )
                )
                lines.append(
                    json.dumps(
                        {
                            "content": doc.page_content,
                            "content_seg": " ".join(jieba_tokenize(doc.page_content)),
                            "metadata": doc.metadata,
                            "metadata_source": doc.metadata.get("source") or "",
                            "metadata_relative_path": rel_path,
                            "metadata_page": doc.metadata.get("page"),
                            "metadata_parse_backend": doc.metadata.get("parse_backend") or "",
                            "metadata_ocr_conf": doc.metadata.get("ocr_conf"),
                            "metadata_image_count": len(
                                doc.metadata.get("image_refs") or []
                            ),
                            "vector": vector,
                        },
                        ensure_ascii=False,
                    )
                )
            response = self.client.post(
                "/_bulk",
                content=("\n".join(lines) + "\n").encode("utf-8"),
                headers={"Content-Type": "application/x-ndjson"},
            )
            response.raise_for_status()
            result = response.json()
            if result.get("errors"):
                raise RuntimeError(
                    f"批量写入 OpenSearch 失败："
                    f"{json.dumps(result.get('items', [])[:3], ensure_ascii=False)}"
                )
            total += len(batch)
        if refresh:
            self.refresh_index(index)
        logger.info("已向 OpenSearch 写入 %d 个文本块", total)
        return total

    def refresh_index(self, target: str | None = None) -> None:
        """手动 refresh（bulk_index(refresh=False) 的收尾动作）。"""
        self._request("POST", f"/{target or self.index_name}/_refresh")

    # ---------- 删除 ----------

    def delete_by_query(
        self,
        query: dict,
        target: str | None = None,
        refresh: bool = True,
    ) -> int:
        """按查询删除（per-doc 删块用），返回删除条数。"""
        index = target or self.index_name
        path = f"/{index}/_delete_by_query"
        if refresh:
            path += "?refresh=true"
        data = self._request("POST", path, json={"query": query})
        return int(data.get("deleted", 0))

    def delete_by_document(self, relative_path: str, target: str | None = None) -> int:
        """删除某个文档（relative_path）的全部向量块。"""
        deleted = self.delete_by_query(
            {"term": {"metadata_relative_path": relative_path}},
            target=target,
        )
        logger.info("已删除文档 %s 的 %d 个块", relative_path, deleted)
        return deleted

    # ---------- 检索 body 统一构造 ----------

    @staticmethod
    def _search_body(query: dict, size: int, *, highlight: dict | None = None) -> dict:
        """检索 body 公共壳：_source 瘦身、不需要 total、可选高亮。"""
        body = {
            "_source": {"excludes": list(SEARCH_SOURCE_EXCLUDES)},
            "query": query,
            "size": size,
            "track_total_hits": False,
        }
        if highlight is not None:
            body["highlight"] = highlight
        return body

    @staticmethod
    def _bm25_highlight() -> dict:
        return {
            "fields": {
                "content_seg": {
                    "fragment_size": 120,
                    "number_of_fragments": 2,
                }
            },
            "pre_tags": [HIGHLIGHT_PRE],
            "post_tags": [HIGHLIGHT_POST],
        }

    @staticmethod
    def _vector_query(
        query_vector: list[float],
        k: int,
        filter_rel_path: str | None = None,
        filter_rel_paths: list[str] | None = None,
    ) -> dict:
        knn = {"vector": query_vector, "k": k}
        if filter_rel_paths:
            knn["filter"] = {
                "terms": {"metadata_relative_path": list(filter_rel_paths)}
            }
        elif filter_rel_path:
            knn["filter"] = {"term": {"metadata_relative_path": filter_rel_path}}
        return {"knn": {"vector": knn}}

    @staticmethod
    def _bm25_query(
        query: str,
        filter_rel_path: str | None = None,
        filter_rel_paths: list[str] | None = None,
    ) -> dict:
        seg_query = " ".join(jieba_tokenize(query))
        match = {"match": {"content_seg": seg_query}}
        if filter_rel_paths:
            return {
                "bool": {
                    "must": [match],
                    "filter": [
                        {"terms": {"metadata_relative_path": list(filter_rel_paths)}}
                    ],
                }
            }
        if filter_rel_path:
            return {
                "bool": {
                    "must": [match],
                    "filter": [
                        {"term": {"metadata_relative_path": filter_rel_path}}
                    ],
                }
            }
        return match

    # ---------- 检索 ----------

    def search_vector(
        self,
        query_vector: list[float],
        k: int = 40,
        filter_rel_path: str | None = None,
        filter_rel_paths: list[str] | None = None,
    ) -> list[Document]:
        """稠密检索：kNN 向量相似度（OpenSearch 3.x 新版 knn 查询语法）。

        filter_rel_path：按单文档过滤（S3′ 书内检索用，过滤在 kNN 图搜索内
        生效）；filter_rel_paths：按多文档过滤（用户选择的"限定范围"，
        如整本书的多个文件）。
        """
        body = self._search_body(
            self._vector_query(query_vector, k, filter_rel_path, filter_rel_paths),
            k,
        )
        data = self._request("POST", f"/{self.index_name}/_search", json=body)
        return [self._hit_to_doc(hit) for hit in data["hits"]["hits"]]

    def search_bm25(
        self,
        query: str,
        k: int = 40,
        filter_rel_path: str | None = None,
        filter_rel_paths: list[str] | None = None,
    ) -> list[Document]:
        """稀疏检索：BM25 关键词匹配（jieba 分词后查 content_seg）。

        highlight 返回命中片段（[[hl]]…[[/hl]] 标记），存入 metadata["highlight"]，
        供来源卡片展示；标记不是 HTML，前端按段渲染 <mark>。
        """
        body = self._search_body(
            self._bm25_query(query, filter_rel_path, filter_rel_paths),
            k,
            highlight=self._bm25_highlight(),
        )
        data = self._request("POST", f"/{self.index_name}/_search", json=body)
        return [self._hit_to_doc(hit) for hit in data["hits"]["hits"]]

    def msearch(self, searches: list[dict]) -> list[dict]:
        """一次 `_msearch` 批量查询：searches=[{index, body}, ...]。

        返回与请求顺序一致的 responses；任何一条带 error 都抛 RuntimeError，
        由调用方决定回退（检索路径回退为两次单查）。
        """
        if not searches:
            return []
        lines: list[str] = []
        for item in searches:
            lines.append(json.dumps({"index": item.get("index") or self.index_name}))
            lines.append(json.dumps(item["body"], ensure_ascii=False))
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        data = self._request(
            "POST",
            "/_msearch",
            content=payload,
            headers={"Content-Type": "application/x-ndjson"},
        )
        responses = data.get("responses") or []
        if len(responses) != len(searches):
            raise RuntimeError(
                f"_msearch 响应数量不符：{len(responses)} != {len(searches)}"
            )
        for idx, response in enumerate(responses):
            if response.get("error"):
                raise RuntimeError(
                    "_msearch 第 %d 条失败：%s"
                    % (
                        idx,
                        json.dumps(response["error"], ensure_ascii=False)[:300],
                    )
                )
        return responses

    def search_hybrid(
        self,
        query_vector: list[float],
        query: str,
        k: int = 40,
        filter_rel_path: str | None = None,
        filter_rel_paths: list[str] | None = None,
    ) -> tuple[list[Document], list[Document]]:
        """一次 _msearch 返回 (稠密结果, 稀疏结果)。失败回退两次单查。

        只是把两腿串行的两次 HTTP 合成一次往返；排序/过滤语义与单查完全一致。
        """
        vector_body = self._search_body(
            self._vector_query(query_vector, k, filter_rel_path, filter_rel_paths),
            k,
        )
        bm25_body = self._search_body(
            self._bm25_query(query, filter_rel_path, filter_rel_paths),
            k,
            highlight=self._bm25_highlight(),
        )
        try:
            responses = self.msearch(
                [
                    {"index": self.index_name, "body": vector_body},
                    {"index": self.index_name, "body": bm25_body},
                ]
            )
            return (
                [self._hit_to_doc(hit) for hit in responses[0]["hits"]["hits"]],
                [self._hit_to_doc(hit) for hit in responses[1]["hits"]["hits"]],
            )
        except Exception as exc:  # noqa: BLE001 - 回退路径必须兜住
            logger.warning("_msearch 混合检索失败，回退两次单查：%s", exc)
            return (
                self.search_vector(
                    query_vector,
                    k,
                    filter_rel_path=filter_rel_path,
                    filter_rel_paths=filter_rel_paths,
                ),
                self.search_bm25(
                    query,
                    k,
                    filter_rel_path=filter_rel_path,
                    filter_rel_paths=filter_rel_paths,
                ),
            )

    # ---------- 原生聚合 / 相关推荐 ----------

    def related_documents(
        self,
        relative_path: str,
        limit: int = 5,
        seed_chunks: int = 3,
    ) -> dict:
        """more_like_this 相关文档：同类块 → 按文档 collapse 取最佳块。"""
        seed_body = {
            "_source": False,
            "query": {"term": {"metadata_relative_path": relative_path}},
            "size": max(1, min(int(seed_chunks), 10)),
            "track_total_hits": False,
        }
        seed_data = self._request(
            "POST", f"/{self.index_name}/_search", json=seed_body
        )
        seed_ids = [
            hit.get("_id")
            for hit in (seed_data.get("hits") or {}).get("hits", [])
            if hit.get("_id")
        ]
        if not seed_ids:
            return {"items": [], "indexed": False}

        mlt = {
            "more_like_this": {
                "fields": ["content_seg"],
                "like": [
                    {"_index": self.index_name, "_id": chunk_id}
                    for chunk_id in seed_ids
                ],
                "min_term_freq": 1,
                "max_query_terms": 25,
                "min_doc_freq": 1,
            }
        }
        query = {
            "bool": {
                "must": [mlt],
                "must_not": [
                    {"term": {"metadata_relative_path": relative_path}}
                ],
            }
        }
        body = self._search_body(query, max(1, min(int(limit), 20)))
        body["collapse"] = {
            "field": "metadata_relative_path",
            "inner_hits": {"name": "best", "size": 1},
        }
        data = self._request("POST", f"/{self.index_name}/_search", json=body)
        items: list[dict] = []
        for hit in (data.get("hits") or {}).get("hits", []):
            source = hit.get("_source") or {}
            metadata = source.get("metadata") or {}
            inner = (
                (((hit.get("inner_hits") or {}).get("best") or {}).get("hits") or {})
                .get("hits")
                or []
            )
            best_source = (inner[0].get("_source") if inner else source) or {}
            best_metadata = best_source.get("metadata") or metadata
            items.append(
                {
                    "relative_path": best_metadata.get("relative_path")
                    or metadata.get("relative_path"),
                    "name": best_metadata.get("source")
                    or metadata.get("source")
                    or "",
                    "page": best_metadata.get("page"),
                    "score": round(float(hit.get("_score") or 0.0), 4),
                    "snippet": (
                        best_source.get("content")
                        or source.get("content")
                        or ""
                    )[:300],
                }
            )
        return {"items": items, "indexed": True}

    def tag_suggestions(self, relative_path: str, size: int = 10) -> dict:
        """significant_text 提取该文档相对全库的显著词，作为标签候选。"""
        limit = max(1, min(int(size), 30))
        body = {
            "size": 0,
            "track_total_hits": True,
            "query": {"term": {"metadata_relative_path": relative_path}},
            "aggs": {
                "sig": {
                    "significant_text": {
                        "field": "content_seg",
                        "size": limit,
                        "min_doc_count": 1,
                        "shard_min_doc_count": 1,
                    }
                }
            },
        }
        data = self._request("POST", f"/{self.index_name}/_search", json=body)
        total = ((data.get("hits") or {}).get("total") or {}).get("value", 0)
        buckets = (
            ((data.get("aggregations") or {}).get("sig") or {}).get("buckets")
            or []
        )
        tags: list[dict] = []
        for bucket in buckets:
            tag = str(bucket.get("key") or "").strip()
            if len(tag) < 2 or tag.isdigit():
                continue
            if not re.search(r"[一-鿿A-Za-z]", tag):
                continue
            tags.append(
                {
                    "tag": tag,
                    "score": round(float(bucket.get("score") or 0.0), 4),
                    "doc_count": bucket.get("doc_count"),
                    "bg_count": bucket.get("bg_count"),
                }
            )
        return {"tags": tags[:limit], "indexed": bool(total)}

    def stats(self, top_docs: int = 20) -> dict:
        """原生聚合：按文档块数分布 + 解析后端分布。"""
        limit = max(1, min(int(top_docs), 100))
        body = {
            "size": 0,
            "track_total_hits": True,
            "aggs": {
                "by_path": {
                    "terms": {
                        "field": "metadata_relative_path",
                        "size": limit,
                    },
                    "aggs": {
                        "max_page": {"max": {"field": "metadata_page"}}
                    },
                },
                "by_parse_backend": {
                    "terms": {
                        "field": "metadata_parse_backend",
                        "size": 10,
                    }
                },
            },
        }
        data = self._request("POST", f"/{self.index_name}/_search", json=body)
        aggs = data.get("aggregations") or {}
        by_path = [
            {
                "relative_path": bucket.get("key"),
                "chunks": bucket.get("doc_count"),
                "max_page": (bucket.get("max_page") or {}).get("value"),
            }
            for bucket in (aggs.get("by_path") or {}).get("buckets", [])
        ]
        by_backend = [
            {"backend": bucket.get("key") or "", "chunks": bucket.get("doc_count")}
            for bucket in (aggs.get("by_parse_backend") or {}).get("buckets", [])
        ]
        return {
            "doc_count": ((data.get("hits") or {}).get("total") or {}).get(
                "value", 0
            ),
            "by_path": by_path,
            "by_parse_backend": by_backend,
        }

    @staticmethod
    def _hit_to_doc(hit: dict) -> Document:
        source = hit.get("_source", {})
        doc = Document(
            page_content=source.get("content", ""),
            metadata=dict(source.get("metadata") or {}),
        )
        doc.metadata["_id"] = hit.get("_id")
        doc.metadata["score"] = round(hit.get("_score") or 0.0, 4)
        fragments = (hit.get("highlight") or {}).get("content_seg") or []
        if fragments:
            # [[hl]]…[[/hl]] 标记不是 HTML：前端切段渲染，避免 v-html 注入面。
            doc.metadata["highlight"] = [str(f) for f in fragments[:3]]
        return doc

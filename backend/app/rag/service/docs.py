"""RAG 服务 · 文档与生成（从 rag/service.py 拆出，2026-10-10）。

ask（检索+生成）、文档增删列表、重建索引与状态。"""


from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from fastapi import UploadFile
from langchain_core.documents import Document

from ...config import Settings
from ...monitoring import metrics
from ..embeddings import LocalBGEEmbeddings
from ..index_compat import evaluate_index_compat
from ..loader import SUPPORTED_SUFFIXES, list_data_files, load_documents
from ..llm import DeepSeekChat
from ..query_expander import QueryExpander
from ..reranker import LocalReranker
from ..retriever import (
    TITLE_RERANK_BONUS,
    TOC_RERANK_PENALTY,
    book_scoped_children,
    ensure_parents,
    extract_titles,
    hybrid_search,
    is_enumeration_question,
    is_toc_like,
    match_book_paths,
    merge_query_results,
    small_to_big,
    title_matches_source,
)
from ..splitter import build_parent_child_splitters
from ..store import IDX_SCHEMA_VERSION, OpenSearchStore, slugify
from ..dedup import DedupChecker
from ..versioning import archive_file, validate_version_no
from ...runtime_config import (
    active_embedding_entry,
    chat_provider_config,
    effective,
    embedding_entry_alias,
    embedding_model_entries,
)
from contextlib import contextmanager
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

from .base import IndexRebuildInProgress, UploadOutcome

class DocsMixin:
    def ask(self, question: str, history: list[dict] | None = None) -> dict:
        """完整 RAG 流程：检索 -> 精排 -> 生成，返回回答与引用来源。"""
        metrics.inc("chat_requests")
        try:
            docs = self.retrieve_locked(question, history=history)
            # S5 相关度门槛：库内没有相关内容（top1 低于阈值）时不喂生成模型，
            # 避免随机块被当依据；0=关闭。校准：库外题 top1≤0.01，库内题≥0.54。
            min_score = float(effective(self.settings, "kb_chat_min_score") or 0)
            best = max(
                (
                    float(
                        d.metadata.get("rerank_score")
                        or d.metadata.get("parent_score")
                        or 0
                    )
                    for d in docs
                ),
                default=0.0,
            )
            if docs and min_score > 0 and best < min_score:
                metrics.inc("chat_no_context")
                return {
                    "answer": "知识库中没有找到与这个问题相关的内容。",
                    "sources": [],
                }
            context = "\n\n".join(doc.page_content for doc in docs)
            start = time.perf_counter()
            # 生成段不占 GPU 锁，但受 LLM 并发上限约束（与 Agent 路径一致）
            self.acquire_llm()
            try:
                answer = self.chat.generate(question, context, history)
            finally:
                self.release_llm()
            metrics.record("generation", time.perf_counter() - start)
            sources = [
                {
                    "content": doc.page_content,
                    "score": doc.metadata.get("rerank_score")
                    or doc.metadata.get("parent_score"),
                    "source": doc.metadata.get("source"),
                    "page": doc.metadata.get("page"),
                }
                for doc in docs
            ]
            return {"answer": answer, "sources": sources}
        except Exception:
            metrics.inc("chat_errors")
            raise


    def list_documents(self) -> list[dict]:
        """列出 data/ 下的知识库文件。"""
        result = []
        for path in list_data_files(self.settings.data_dir):
            stat = path.stat()
            result.append(
                {
                    "name": path.name,
                    "relative_path": path.relative_to(self.settings.data_dir).as_posix(),
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(
                        timespec="seconds"
                    ),
                }
            )
        return result


    def add_documents(
        self,
        files: list[UploadFile],
        *,
        dry_run: bool = False,
        conflict_policy: str = "ask",
        archive_version_no: str | None = None,
        archive_note: str = "",
        defer_index: bool = False,
    ) -> UploadOutcome:
        """保存上传文件到 data/ 并增量更新索引（带查重与同名归档）。

        - dry_run：只做查重、不落盘；
        - conflict_policy="ask" 且检出冲突：返回 conflict（API 层转 409）；
        - conflict_policy="proceed"：仅警告档直接放行；同名档要求 archive_version_no，
          旧文件移到 data_versions/ 归档（archived 元数据交 API 层落库）；
        - defer_index=True：只落盘不做增量索引（大 PDF 解析+嵌入可达分钟级，
          HTTP 请求不该挂住；调用方随后调 start_background_ingest 后台执行）。
          该路径不参与 index_lock 串行（只抢上传短锁），后台入库进行中也能继续上传。
        """
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        # 先读字节 + 校验（路径穿越/格式）
        items: list[tuple[str, bytes]] = []
        for file in files:
            filename = Path(file.filename or "未命名").name
            suffix = Path(filename).suffix.lower()
            if suffix not in SUPPORTED_SUFFIXES:
                supported = " / ".join(sorted(SUPPORTED_SUFFIXES))
                raise ValueError(
                    f"不支持的文件格式：{filename}（当前支持：{supported}）"
                )
            items.append((filename, file.file.read()))
        if not items:
            raise ValueError("没有可上传的文件")
        names = [name.lower() for name, _ in items]
        if len(set(names)) != len(names):
            raise ValueError("批量上传中包含同名文件，请逐个上传")

        # 延迟入库（async_ingest）与 dry_run 只写文件、不碰索引：用上传短锁。
        # 后台入库线程会把 index_lock 持满整本书的解析+嵌入（可达数十分钟），
        # 上传若排队等锁只有「5 秒超时 → 409 索引维护繁忙」，批量上传会全军覆没。
        # 全量重建期间仍快速失败：重建的目录扫描看不到中途落盘的文件。
        if defer_index or dry_run:
            if self._rebuild_state.get("running"):
                raise IndexRebuildInProgress("索引正在后台重建，请等待完成后再操作")
            with self._upload_lock:
                return self._commit_uploads(
                    items,
                    dry_run=dry_run,
                    conflict_policy=conflict_policy,
                    archive_version_no=archive_version_no,
                    archive_note=archive_note,
                    defer_index=defer_index,
                )
        with self.index_lock():
            return self._commit_uploads(
                items,
                dry_run=dry_run,
                conflict_policy=conflict_policy,
                archive_version_no=archive_version_no,
                archive_note=archive_note,
                defer_index=defer_index,
            )


    def _commit_uploads(
        self,
        items: list[tuple[str, bytes]],
        *,
        dry_run: bool,
        conflict_policy: str,
        archive_version_no: str | None,
        archive_note: str,
        defer_index: bool,
    ) -> UploadOutcome:
        """落盘主体；调用方按是否碰索引选择 index_lock / _upload_lock。"""
        # 冲突检测（锁内执行，消 TOCTOU）
        checks: list[dict] = []
        for filename, raw in items:
            conflicts = self.dedup.check(filename, raw)
            checks.append({"file_name": filename, "conflicts": conflicts})

        if dry_run:
            return UploadOutcome(mode="dry_run", conflicts=checks)

        same_name_checks = [
            c
            for c in checks
            if any(x["kind"] == "same_name" for x in c["conflicts"])
        ]
        has_any = any(c["conflicts"] for c in checks)
        if has_any and conflict_policy != "proceed":
            return UploadOutcome(mode="conflict", conflicts=checks)
        if len(same_name_checks) >= 2:
            raise ValueError("批量上传包含多个同名文件，请逐个上传")
        if same_name_checks and not (archive_version_no or "").strip():
            raise ValueError("同名文件重传需要指定归档版本号")

        archived: list[dict] = []
        for filename, raw in items:
            target = self.settings.data_dir / filename
            same_name = any(
                x["kind"] == "same_name"
                for c in checks
                if c["file_name"] == filename
                for x in c["conflicts"]
            )
            if same_name and target.exists():
                version_no = validate_version_no(archive_version_no or "")
                size = target.stat().st_size
                path = archive_file(self.settings, filename, target, version_no)
                archived.append(
                    {
                        "doc_relative_path": filename,
                        "version_no": version_no,
                        "file_name": path.name,
                        "original_name": filename,
                        "size": size,
                        "note": (archive_note or "").strip(),
                    }
                )
                logger.info("同名重传：旧文件已归档为 %s", path)
            target.write_bytes(raw)
            logger.info("已保存文件：%s", filename)
        if not defer_index:
            self.ensure_index()
        return UploadOutcome(
            mode="committed",
            documents=self.list_documents(),
            archived=archived,
            index_pending=self.parse_upgrade_pending(),
            index_deferred=defer_index,
        )


    def delete_document(self, relative_path: str) -> None:
        """删除文件并同步移除其向量块（per-doc：指纹 diff 驱动，无需全量重建）。"""
        data_dir = self.settings.data_dir.resolve()
        target = (data_dir / relative_path).resolve()
        if data_dir not in target.parents:
            raise ValueError("非法的文件路径")
        if not target.exists():
            raise FileNotFoundError(f"文件不存在：{relative_path}")
        # 与索引维护共用锁：重建期间快速失败，避免删除的文件被重建读到一半
        with self.index_lock():
            target.unlink()
            logger.info("已删除文件：%s", relative_path)
            self.ensure_index()


    def rebuild_index(self) -> dict:
        """强制重建索引。"""
        self.ensure_index(force_rebuild=True)
        return self.index_status()


    def index_status(self) -> dict:
        """返回索引状态：向量条数、文本块数、数据目录、别名指向的物理索引。"""
        manifest: dict = self._read_manifest() or {}
        error: str | None = None
        doc_count = 0
        physical: str | None = None
        try:
            if self.store.index_exists():
                physical = self.store.resolve_write_index()
                doc_count = self.store.doc_count()
        except Exception as exc:
            error = str(exc)
        return {
            "index_name": self.settings.opensearch_index,
            "alias": self.serving_embedding_alias(),
            "active_embedding_model": active_embedding_entry(self.settings).get("id"),
            "serving_embedding_model": self.serving_embedding_entry().get("id"),
            "physical_index": physical,
            "doc_count": doc_count,
            "chunk_count": manifest.get("child_count", 0),
            "parent_count": manifest.get("parent_count", 0),
            "data_dir": str(self.settings.data_dir),
            "error": error,
        }

    def index_stats(self, top: int = 20) -> dict:
        """OpenSearch 原生聚合：按文档块数分布 + 解析后端分布（只读）。"""
        return self.store.stats(top_docs=top)

    def document_related(self, relative_path: str, limit: int = 5) -> dict:
        """more_like_this 相关文档（同库相似块按文档折叠取最佳块）。"""
        return self.store.related_documents(relative_path, limit=limit)

    def document_tag_suggestions(self, relative_path: str, size: int = 10) -> dict:
        """significant_text 提取显著词作为标签候选。"""
        return self.store.tag_suggestions(relative_path, size=size)


    def index_health(self) -> dict:
        """索引健康：账本指纹 vs 当前数据目录，给出待增量/缺失文件。

        manifest 只记文件指纹（大小+修改时间），因此这里不做内容级校验；
        它回答的是"下次 ensure_index 会重嵌哪些文件 / 哪些文件已从磁盘消失"。
        """
        from ..loader import PARSE_SCHEMA_VERSION

        manifest = self._read_manifest() or {}
        old = manifest.get("files") or {}
        current = self._compute_file_fingerprints()
        added = sorted(k for k in current if k not in old)
        changed = sorted(
            k for k in old if k in current and old[k] != current[k]
        )
        missing = sorted(k for k in old if k not in current)
        parse_version = manifest.get("parse_version") or ""
        status = self.index_status()
        # 只读已加载实例：健康检查（含前端轮询）绝不能触发 BGE 懒加载，
        # 否则空闲释放后每 2 秒一次的轮询会把模型重新拉回显存。
        embeddings = getattr(self, "_embeddings", None)
        model_dimension = getattr(embeddings, "cached_dimension", None)
        compat = evaluate_index_compat(
            manifest,
            status.get("physical_index"),
            model_dimension,
            PARSE_SCHEMA_VERSION,
            IDX_SCHEMA_VERSION,
        )
        manifest_path = self._manifest_file()
        last_built = None
        if manifest_path.exists():
            try:
                last_built = datetime.fromtimestamp(
                    manifest_path.stat().st_mtime
                ).isoformat(timespec="seconds")
            except OSError:
                last_built = None
        paddle_status: dict = {}
        paddle = getattr(self, "paddle_ocr", None)
        if paddle is not None:
            try:
                available = paddle.available()
                paddle_status = {
                    "url": paddle.base_url,
                    "available": available,
                    "error": "" if available else paddle.last_error,
                }
            except Exception as exc:  # 健康检查失败不能拖垮索引面板
                paddle_status = {"available": False, "error": str(exc)[:200]}
        return {
            **status,
            # 精简宿主（测试替身）只需实现指纹 diff 部分，不强制多模型探针
            **(
                self._embedding_models_health()
                if hasattr(self, "_embedding_models_health")
                else {}
            ),
            "tracked_files": len(old),
            "current_files": len(current),
            "added_count": len(added),
            "changed_count": len(changed),
            "missing_count": len(missing),
            # 列表截断：面板只需要定位问题文件，不做全量传输
            "added_files": added[:50],
            "changed_files": changed[:50],
            "missing_files": missing[:50],
            "stale": bool(added or changed or missing) or compat["rebuild_required"],
            "last_built_at": last_built,
            "parse_version": parse_version,
            **compat,
            "parse_reports": manifest.get("parse_reports") or {},
            "rebuild": self.rebuild_state(),
            "ingest": self.ingest_state(),
            "ai_meta": (
                self.ai_meta_state() if hasattr(self, "ai_meta_state") else {}
            ),
            "paddle_ocr": paddle_status,
            "last_job": self.latest_job() if hasattr(self, "latest_job") else None,
            "jobs": self.list_jobs(limit=10) if hasattr(self, "list_jobs") else [],
        }

    def _embedding_models_health(self) -> dict:
        """多模型索引状态：每个模型条目的别名/物理索引/文档数/就绪与否。"""
        active = active_embedding_entry(self.settings)
        serving = self.serving_embedding_entry()
        models: list[dict] = []
        for entry in embedding_model_entries(self.settings):
            alias = embedding_entry_alias(self.settings, entry)
            info: dict = {
                "id": entry.get("id"),
                "name": entry.get("name") or entry.get("id"),
                "provider": entry.get("provider") or "local",
                "model": entry.get("model")
                or Path(str(entry.get("model_dir") or "")).name,
                "alias": alias,
                "active": str(entry.get("id")) == str(active.get("id")),
                "serving": str(entry.get("id")) == str(serving.get("id")),
                "physical": None,
                "doc_count": 0,
                "ready": False,
                "last_built_at": None,
            }
            try:
                probe = OpenSearchStore(
                    url=self._opensearch_url(), index_name=alias, dimension=1
                )
                physical, via_alias = probe.resolve()
                if physical and via_alias:
                    info["physical"] = physical
                    info["ready"] = True
                    info["doc_count"] = probe.doc_count(alias)
            except Exception as exc:  # noqa: BLE001 - 单个模型探测失败不影响整体
                info["error"] = str(exc)[:200]
            manifest_path = self.settings.meta_dir / alias / "manifest.json"
            legacy_path = (
                self.settings.meta_dir
                / self.settings.opensearch_index
                / "manifest.json"
            )
            path = manifest_path if manifest_path.exists() else legacy_path
            if path.exists():
                try:
                    info["last_built_at"] = datetime.fromtimestamp(
                        path.stat().st_mtime
                    ).isoformat(timespec="seconds")
                except OSError:
                    pass
            models.append(info)
        return {
            "embedding_models": models,
            "active_embedding_model": active.get("id"),
            "serving_embedding_model": serving.get("id"),
            "embedding_switch_pending": str(active.get("id")) != str(serving.get("id")),
        }

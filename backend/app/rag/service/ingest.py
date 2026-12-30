"""RAG 服务 · 入库与索引账本（从 rag/service.py 拆出，2026-10-10）。

ensure_index 全量/增量重建、manifest/指纹账本、Parent-Child 切分。"""


from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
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
from ..loader import (
    PARSE_SCHEMA_VERSION,
    SUPPORTED_SUFFIXES,
    list_data_files,
    load_documents,
)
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
from ..ir import (
    build_parents,
    parse_page_blocks,
    split_table_children,
    strip_image_markers,
)
from ..versioning import archive_file, validate_version_no
from ..jobs import JobCancelled
from ...runtime_config import (
    active_embedding_entry,
    chat_provider_config,
    effective,
    effective_or,
    embedding_entry_alias,
    embedding_entry_slug,
    embedding_model_entries,
)
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


class _CancelAwareGuard:
    """bulk_index 每批嵌入前检查取消；取消时在取 GPU 许可前抛 JobCancelled。"""

    def __init__(self, guard, check) -> None:
        self._guard = guard
        self._check = check

    def __call__(self):
        self._check()
        return self._guard() if self._guard is not None else nullcontext()


class IngestMixin:
    def _index_meta_dir(self) -> Path:
        """每个模型别名独立的账本目录，避免多模型互相覆盖。

        升级前的单目录（meta_dir/<opensearch_index>）在首次使用时复制到
        新目录（多模型之前只有一份账本，复制而不是移动，保留回退余地）。
        """
        alias = self.serving_embedding_alias()
        target = self.settings.meta_dir / alias
        legacy = self.settings.meta_dir / self.settings.opensearch_index
        if (
            alias != self.settings.opensearch_index
            and not target.exists()
            and legacy.exists()
        ):
            try:
                shutil.copytree(legacy, target)
                logger.info("索引账本迁移：%s → %s", legacy, target)
            except Exception as exc:  # noqa: BLE001 - 迁移失败继续用旧目录
                logger.warning("索引账本迁移失败（继续用旧目录）：%s", exc)
                return legacy
        return target

    def _cancel_guard(self, job_id: str | None):
        """批量嵌入的取消检查包装：命中取消时在下一批开始前退出。"""
        return _CancelAwareGuard(self.gpu_guard, lambda: self._check_cancelled(job_id))


    def _manifest_file(self) -> Path:
        return self._index_meta_dir() / "manifest.json"


    def _chunks_file(self) -> Path:
        return self._index_meta_dir() / "chunks.json"


    def _compute_file_fingerprints(self) -> dict[str, str]:
        """为 data/ 下每个文件生成指纹 {相对路径: SHA-256(大小+修改时间)}。"""
        fingerprints: dict[str, str] = {}
        for file_path in list_data_files(self.settings.data_dir):
            stat = file_path.stat()
            raw = f"{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8")
            fingerprints[file_path.relative_to(self.settings.data_dir).as_posix()] = (
                hashlib.sha256(raw).hexdigest()
            )
        return fingerprints


    def _save_meta(
        self,
        file_fps: dict[str, str],
        parents: list[Document],
        child_count: int,
        parse_reports: dict | None = None,
        parse_version: str | None = None,
        dimension: int | None = None,
        meta_dir: Path | None = None,
    ) -> None:
        """保存文件指纹账本和 parent 副本（OpenSearch 才是主存储）。

        parse_version=None 表示刚做过全量重建，写当前解析器版本；增量/单文件
        重解析必须传入旧版本，否则会把"解析器升级待重建"标记清掉，整库混合
        新旧解析结果却不再提示重建。

        dimension/meta_dir：为指定模型构建时传入（独立于当前服务模型的账本）。
        """
        target = Path(meta_dir) if meta_dir is not None else self._index_meta_dir()
        target.mkdir(parents=True, exist_ok=True)
        manifest = json.dumps(
            {
                "files": file_fps,
                "parent_count": len(parents),
                "child_count": child_count,
                "parse_version": (
                    PARSE_SCHEMA_VERSION if parse_version is None else parse_version
                ),
                "parse_reports": parse_reports or {},
                # 供启动/健康检查对比：换模型或改索引结构时提示重建
                "dimension": int(
                    dimension
                    or getattr(self.embeddings, "cached_dimension", None)
                    or self.embeddings.dimension
                ),
                "idx_schema_version": IDX_SCHEMA_VERSION,
            },
            ensure_ascii=False,
            indent=2,
        )
        # 原子替换：上传路径/健康检查会在不持 index_lock 时读 manifest，
        # 直接 write_text 会让读方看到半个 JSON（解析失败会被当成"账本缺失"）。
        # Windows 上目标文件正被读方打开时 replace 会 PermissionError，短暂重试。
        tmp_manifest = target / "manifest.json.tmp"
        tmp_manifest.write_text(manifest, encoding="utf-8")
        for attempt in range(10):
            try:
                os.replace(tmp_manifest, target / "manifest.json")
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)
        (target / "chunks.json").write_text(
            json.dumps(
                {
                    "chunks": [
                        {"page_content": doc.page_content, "metadata": doc.metadata}
                        for doc in parents
                    ]
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


    def _load_parents(self) -> list[Document] | None:
        """读取本地 parent 副本（增量追加时复用）；缺失或损坏时返回 None。"""
        if not self._chunks_file().exists():
            return None
        try:
            data = json.loads(self._chunks_file().read_text(encoding="utf-8"))
            return [
                Document(
                    page_content=item["page_content"],
                    metadata=item.get("metadata", {}),
                )
                for item in data["chunks"]
            ]
        except Exception:
            return None


    def _split_parent_child(
        self,
        documents: list[Document],
    ) -> tuple[list[Document], list[Document]]:
        """把文档切成 parent 与 child。

        PDF 页文档走 IR：标题/题目边界 + 跨页续接 + 表格原子块；
        其他格式保持“每 Document 段落分组”的旧行为。去重作用域仍=单文件。
        """
        parents: list[Document] = []
        children: list[Document] = []
        skipped = 0
        seen_by_file: dict[str, set[str]] = {}
        groups: list[tuple[str, list[Document]]] = []
        for document in documents:
            file_key = str(
                document.metadata.get("relative_path")
                or document.metadata.get("source")
                or ""
            )
            if not groups or groups[-1][0] != file_key:
                groups.append((file_key, [document]))
            else:
                groups[-1][1].append(document)

        for file_key, group in groups:
            seen_child_md5 = seen_by_file.setdefault(file_key, set())
            if self._use_ir(group):
                group_parents, group_children, group_skipped = self._split_pdf_ir(
                    group, seen_child_md5
                )
            else:
                group_parents, group_children, group_skipped = (
                    self._split_documents_legacy(group, seen_child_md5)
                )
            parents.extend(group_parents)
            children.extend(group_children)
            skipped += group_skipped

        if skipped:
            logger.info("块级去重：跳过 %d 个重复 child", skipped)
        return parents, children


    @staticmethod
    def _use_ir(group: list[Document]) -> bool:
        if not group:
            return False
        if not str(group[0].metadata.get("source") or "").lower().endswith(".pdf"):
            return False
        return all(document.metadata.get("page") is not None for document in group)


    def _split_documents_legacy(
        self,
        documents: list[Document],
        seen_child_md5: set[str],
    ) -> tuple[list[Document], list[Document], int]:
        parents: list[Document] = []
        children: list[Document] = []
        skipped = 0
        for document in documents:
            for parent_text in self._parent_splitter.split_text(document.page_content):
                parent_id = hashlib.md5(parent_text.encode("utf-8")).hexdigest()
                parent_meta = dict(document.metadata)
                parent_meta["parent_id"] = parent_id
                parents.append(Document(page_content=parent_text, metadata=parent_meta))
                for child_text in self._child_splitter.split_text(parent_text):
                    child_md5 = hashlib.md5(child_text.encode("utf-8")).hexdigest()
                    if child_md5 in seen_child_md5:
                        skipped += 1
                        continue
                    seen_child_md5.add(child_md5)
                    child_meta = dict(parent_meta)
                    child_meta["parent_content"] = parent_text
                    children.append(
                        Document(page_content=child_text, metadata=child_meta)
                    )
        return parents, children, skipped


    def _split_pdf_ir(
        self,
        group: list[Document],
        seen_child_md5: set[str],
    ) -> tuple[list[Document], list[Document], int]:
        blocks = []
        # 按页码排序：稀疏页 VLM OCR / 其它补页逻辑可能把页文档追加到列表末尾，
        # 直接按列表顺序建块会让跨页 parent 把末页与更早的页拼在一起
        for document in sorted(
            group, key=lambda doc: int(doc.metadata.get("page") or 0)
        ):
            page = int(document.metadata.get("page") or 1)
            blocks.extend(parse_page_blocks(document.page_content, page))
        if not blocks:
            return self._split_documents_legacy(group, seen_child_md5)

        layout = str(group[0].metadata.get("doc_layout") or "book")
        parent_blocks = build_parents(
            blocks,
            target=self.settings.parent_chunk_size,
            max_size=self.settings.parent_max_chunk_size,
            layout=layout,
        )
        image_map: dict[str, dict] = {}
        for document in group:
            for image in document.metadata.get("image_refs") or []:
                image_id = str(image.get("id") or "")
                if image_id and image_id not in image_map:
                    image_map[image_id] = image

        base_meta = dict(group[0].metadata)
        backends = {
            str(document.metadata.get("parse_backend") or "") for document in group
        }
        backends.discard("")
        backend = "paddle" if "paddle" in backends else (sorted(backends)[0] if backends else None)

        parents: list[Document] = []
        children: list[Document] = []
        skipped = 0
        for parent_block in parent_blocks:
            parent_meta = dict(base_meta)
            parent_meta.pop("image_refs", None)
            parent_meta.update(
                {
                    "page": parent_block.page,
                    "pages": parent_block.pages,
                    "heading_path": parent_block.heading_path,
                    "block_kinds": parent_block.block_kinds,
                    "is_table": parent_block.is_table,
                }
            )
            if backend:
                parent_meta["parse_backend"] = backend
            image_refs = [
                image_map[image_id]
                for image_id in parent_block.image_ids
                if image_id in image_map
            ]
            if image_refs:
                parent_meta["image_refs"] = image_refs
            # 标记只用于定位图片：图片信息已在 image_refs 元数据里，正文去掉标记
            text = strip_image_markers(parent_block.text) or parent_block.text
            parent_id = hashlib.md5(text.encode("utf-8")).hexdigest()
            parent_meta["parent_id"] = parent_id
            parents.append(
                Document(page_content=text, metadata=parent_meta)
            )

            if parent_block.is_table:
                child_texts = split_table_children(
                    text, self.settings.child_chunk_size
                )
                if not child_texts:
                    child_texts = self._child_splitter.split_text(text)
            else:
                child_texts = self._child_splitter.split_text(text)
            for child_text in child_texts:
                child_md5 = hashlib.md5(child_text.encode("utf-8")).hexdigest()
                if child_md5 in seen_child_md5:
                    skipped += 1
                    continue
                seen_child_md5.add(child_md5)
                child_meta = dict(parent_meta)
                child_meta["parent_content"] = text
                children.append(
                    Document(page_content=child_text, metadata=child_meta)
                )
        return parents, children, skipped


    def _physical_base(self) -> str:
        """当前服务模型的物理索引名前缀：{逻辑名}_{模型}_{维度}_v{schema}。"""
        return self._physical_base_for(
            self.serving_embedding_entry(), self._index_dimension()
        )

    def _physical_base_for(self, entry: dict, dimension: int) -> str:
        return (
            f"{self.settings.opensearch_index}_{embedding_entry_slug(entry)}"
            f"_{dimension}_v{IDX_SCHEMA_VERSION}"
        )


    def _read_manifest(self) -> dict | None:
        path = self._manifest_file()
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None


    def parse_upgrade_pending(self) -> bool:
        """解析器版本与账本不一致：需显式后台重建，写路径暂不更新索引。"""
        manifest = self._read_manifest() or {}
        return bool(manifest) and (
            manifest.get("parse_version") != PARSE_SCHEMA_VERSION
        )


    def ensure_index(
        self, force_rebuild: bool = False, allow_full_rebuild: bool = True
    ) -> OpenSearchStore:
        """校验/维护索引；成功后刷新检索侧短路时间戳（写路径也走这里）。

        后台重建期间直接返回当前索引（蓝绿重建完成前旧别名仍可检索），
        避免上传/检索请求被数小时的重建锁阻塞。

        allow_full_rebuild=False（检索路径）：索引缺失/需重建时**不做同步
        全量重建**，直接返回当前索引并由 /api/index/rebuild 后台构建。
        """
        if self._rebuild_state.get("running"):
            return self.store
        old_manifest = self._read_manifest() or {}
        parse_changed = bool(old_manifest) and (
            old_manifest.get("parse_version") != PARSE_SCHEMA_VERSION
        )
        if parse_changed and not force_rebuild:
            # 解析器升级需要数小时，不能在检索/上传请求线程里同步重建；
            # 标记 stale（见 index_health），由 POST /api/index/rebuild 后台执行。
            logger.warning("解析器版本已变化：需后台重建索引，当前继续使用旧索引")
            return self.store
        store = self._run_ensure_index(force_rebuild, allow_full_rebuild)
        self._last_ensured_at = time.monotonic()
        return store


    def rebuild_state(self) -> dict:
        return dict(self._rebuild_state)


    def reparse_file(self, relative_path: str) -> dict:
        """只重新解析/重嵌一个文件（缓存命中优先；用于重试 fallback 页）。"""
        job_id = self._job_start(
            "reparse", note=relative_path, stats={"path": relative_path}
        )
        try:
            with self.index_lock():
                file_fps = self._compute_file_fingerprints()
                if relative_path not in file_fps:
                    raise FileNotFoundError(f"文件不存在：{relative_path}")
                old_manifest = self._read_manifest() or {}
                old_fps = old_manifest.get("files") or {}
                store = self.store
                store.ping()
                if relative_path in old_fps:
                    self._apply_incremental(
                        store,
                        file_fps,
                        old_fps,
                        added=[],
                        changed=[relative_path],
                        removed=[],
                        job_id=job_id,
                    )
                else:
                    self._apply_incremental(
                        store,
                        file_fps,
                        old_fps,
                        added=[relative_path],
                        changed=[],
                        removed=[],
                        job_id=job_id,
                    )
                self._last_ensured_at = time.monotonic()
                report = (
                    (self._read_manifest() or {})
                    .get("parse_reports", {})
                    .get(relative_path)
                )
            self._job_finish(job_id, "succeeded", stats={"path": relative_path})
            # 单文件重解析成功：顺带重生成该文档的 AI 元数据（受开关约束）
            if effective_or(self.settings, "kb_auto_meta_enabled", True):
                try:
                    self.start_ai_meta_backfill(
                        [relative_path], only_missing=False, reason="reparse"
                    )
                except Exception as exc:  # noqa: BLE001 - 元数据失败不影响重解析结果
                    logger.warning("重解析后触发 AI 元数据失败：%s", exc)
            return {"ok": True, "path": relative_path, "report": report}
        except JobCancelled as exc:
            self._job_finish(job_id, "cancelled", error=str(exc))
            raise
        except Exception as exc:
            self._job_finish(
                job_id, "failed", error=f"{type(exc).__name__}: {exc}"
            )
            raise


    def start_background_rebuild(
        self, force: bool = True, model_id: str | None = None
    ) -> dict:
        """启动后台重建线程（解析器升级/换模型后显式触发）。

        model_id 缺省 = 当前激活模型；指定其他模型 = 为该模型单独构建索引
        （构建期间当前服务索引不受影响，完成后若它正是激活模型则自动切换）。
        """
        if self._rebuild_state.get("running"):
            return {
                "started": False,
                "reason": "already_running",
                **self.rebuild_state(),
            }
        # 重建线程会长期持有 _index_lock：这里不能无限排队等锁
        if not self._index_lock.acquire(timeout=5.0):
            return {
                "started": False,
                "reason": "index_busy",
                **self.rebuild_state(),
            }
        try:
            if self._rebuild_state.get("running"):
                return {
                    "started": False,
                    "reason": "already_running",
                    **self.rebuild_state(),
                }
            entries = embedding_model_entries(self.settings)
            target_entry = None
            for entry in entries:
                if str(entry.get("id")) == str(model_id or ""):
                    target_entry = entry
                    break
            if target_entry is None:
                target_entry = active_embedding_entry(self.settings)
            target_id = str(target_entry.get("id"))
            job_id = self._job_start(
                "rebuild",
                note=f"全量重建：{target_entry.get('name') or target_id}",
            )
            self._rebuild_state = {
                "running": True,
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
                "error": None,
                "job_id": job_id,
                "model_id": target_id,
                "progress": {
                    "phase": "queued",
                    "files_done": 0,
                    "files_total": 0,
                    "pages_done": 0,
                    "current": "",
                },
            }
        finally:
            self._index_lock.release()

        explicit_model = bool(str(model_id or "").strip())

        def _run() -> None:
            try:
                if explicit_model:
                    doc_count = self._build_model_index(target_entry, job_id)
                    active = active_embedding_entry(self.settings)
                    if str(target_entry.get("id")) == str(active.get("id")):
                        serving = self._serving_entry
                        if serving is not None and str(serving.get("id")) != str(
                            active.get("id")
                        ):
                            # 之前回退在旧模型上服务：切回目标模型，丢弃旧绑定
                            with self._gpu_guard_lock:
                                self._embeddings = None
                            self._serving_entry = None
                            self._store = None
                        self._last_ensured_at = time.monotonic()
                else:
                    # 默认路径（未指定模型）：维持原有语义，重建当前服务模型
                    self._run_ensure_index(True)
                    self._last_ensured_at = time.monotonic()
                    try:
                        doc_count = self.store.doc_count()
                    except Exception as exc:  # noqa: BLE001 - 统计失败不影响任务结果
                        logger.warning("重建完成后读取文档数失败：%s", exc)
                        doc_count = 0
                self._rebuild_state.update(
                    {
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                        "error": None,
                    }
                )
                self._rebuild_state.setdefault("progress", {})["phase"] = "done"
                self._job_finish(
                    job_id, "succeeded", stats={"doc_count": doc_count}
                )
                logger.info("后台索引重建完成（模型 %s）", target_id)
            except JobCancelled as exc:
                logger.info("后台索引重建已取消")
                self._rebuild_state.update(
                    {
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                        "error": "用户取消",
                    }
                )
                self._rebuild_state.setdefault("progress", {})["phase"] = "cancelled"
                self._job_finish(job_id, "cancelled", error=str(exc))
            except Exception as exc:  # noqa: BLE001
                logger.exception("后台索引重建失败")
                self._rebuild_state.update(
                    {
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                self._job_finish(
                    job_id, "failed", error=f"{type(exc).__name__}: {exc}"
                )
            finally:
                self._rebuild_state["running"] = False

        self._rebuild_thread = threading.Thread(
            target=_run, name="index-rebuild", daemon=True
        )
        self._rebuild_thread.start()
        return {"started": True, **self.rebuild_state()}

    def ensure_model_index(self, model_id: str | None = None) -> dict:
        """为指定模型条目构建索引（后台线程；复用重建任务账本与进度）。"""
        return self.start_background_rebuild(force=True, model_id=model_id)

    def _build_model_index(self, entry: dict, job_id: str | None = None) -> int:
        """后台构建指定模型的全量索引（不依赖当前服务模型的 store/embeddings）。"""
        from ..model_registry import build_embeddings

        alias = embedding_entry_alias(self.settings, entry)
        embeddings = build_embeddings(entry, self.settings)
        target_store = OpenSearchStore(
            url=self._opensearch_url(),
            index_name=alias,
            dimension=embeddings.dimension,
        )
        with self._index_lock:
            target_store.ping()
            file_fps = self._compute_file_fingerprints()
            base = self._physical_base_for(entry, embeddings.dimension)
            self._full_rebuild(
                target_store,
                file_fps,
                use_alias=True,
                job_id=job_id,
                embeddings=embeddings,
                base=base,
                alias=alias,
                meta_dir=self.settings.meta_dir / alias,
            )
        try:
            return int(target_store.doc_count(alias))
        except Exception:  # noqa: BLE001 - 统计失败不影响构建结果
            return 0

    def ingest_state(self) -> dict:
        """后台增量索引状态（/api/index/health 的 ingest 字段）。"""
        return dict(self._ingest_state)

    def _finish_ingest(self) -> None:
        """入库线程收尾：清运行标记；收尾窗口内被上传置位的 rerun 再拉一轮。

        竞态窗口：上传看到 running=True 置 rerun 后，线程恰好已过 rerun 检查；
        不补这一下，最后一批文件要等到下次触发才入库。出错/重建中不自动重启，
        避免失败循环。
        """
        self._ingest_state["running"] = False
        rerun = self._ingest_state.pop("rerun", False)
        if (
            rerun
            and not self._ingest_state.get("error")
            and not self._rebuild_state.get("running")
        ):
            self.start_background_ingest(
                reason=self._ingest_state.get("reason") or "upload"
            )
        elif self._ingest_state.get("error"):
            # 出错/取消：本次候选不可信，丢弃（下次入库或手动补全再处理）
            self._clear_ai_meta_candidates()
        else:
            # 本轮真正收尾：按开关把成功入库的文件交给 AI 元数据生成
            self._start_auto_ai_meta()

    def start_background_ingest(self, reason: str = "upload") -> dict:
        """启动后台增量索引线程（上传/改名/恢复版本的大文件解析+嵌入）。

        与 start_background_rebuild 同款模式：HTTP 请求只负责落盘/移动文件，
        重活交给后台线程；进度经 ingest_state()（/api/index/health）暴露。
        - 已有 ingest 在跑：置 rerun 标记，当前线程跑完后再补一轮（新落盘
          的文件可能晚于本轮指纹计算）；
        - 后台重建进行中：不启动（index_busy），重建完成后可走 /api/index/refresh。
        """
        if self._rebuild_state.get("running"):
            return {
                "started": False,
                "skip_reason": "index_busy",
                **self.ingest_state(),
            }
        if self._ingest_state.get("running"):
            self._ingest_state["rerun"] = True
            return {
                "started": False,
                "skip_reason": "already_running",
                **self.ingest_state(),
            }
        job_id = self._job_start("ingest", note=reason)
        self._ingest_state = {
            "running": True,
            "reason": reason,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": None,
            "error": None,
            "job_id": job_id,
        }

        def _run() -> None:
            try:
                while True:
                    # 与公开 ensure_index 相同的前置守卫（重建中/解析器待升级不硬来），
                    # 但取锁用阻塞获取：后台线程不该被 5s 超时静默跳过
                    if self._rebuild_state.get("running"):
                        note = "后台重建进行中，本次增量索引未执行（完成后可点「应用增量」）"
                        self._ingest_state.update(
                            finished_at=datetime.now().isoformat(timespec="seconds"),
                            error=note,
                        )
                        self._job_finish(job_id, "failed", error=note)
                        return
                    manifest = self._read_manifest() or {}
                    if manifest and manifest.get("parse_version") != PARSE_SCHEMA_VERSION:
                        note = "解析器待重建：本次增量索引跳过（需先全量重建）"
                        self._ingest_state.update(
                            finished_at=datetime.now().isoformat(timespec="seconds"),
                            error=None,
                            note=note,
                        )
                        self._job_finish(
                            job_id, "succeeded", stats={"skipped": True, "note": note}
                        )
                        return
                    with self._index_lock:
                        self._run_ensure_index_locked(False)
                    self._last_ensured_at = time.monotonic()
                    if not self._ingest_state.get("rerun"):
                        self._ingest_state.update(
                            finished_at=datetime.now().isoformat(timespec="seconds"),
                            error=None,
                        )
                        stats: dict = {}
                        try:
                            stats["doc_count"] = self.store.doc_count()
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("增量索引完成后读取文档数失败：%s", exc)
                        self._job_finish(job_id, "succeeded", stats=stats)
                        return
                    # 期间又有新文件落盘：再补一轮指纹 diff
                    self._ingest_state["rerun"] = False
            except JobCancelled as exc:
                logger.info("后台增量索引已取消")
                self._ingest_state.update(
                    finished_at=datetime.now().isoformat(timespec="seconds"),
                    error="用户取消",
                )
                self._job_finish(job_id, "cancelled", error=str(exc))
            except Exception as exc:  # noqa: BLE001 - 失败写入状态，不抛出线程
                logger.exception("后台增量索引失败")
                self._ingest_state.update(
                    finished_at=datetime.now().isoformat(timespec="seconds"),
                    error=f"{type(exc).__name__}: {exc}",
                )
                self._job_finish(
                    job_id, "failed", error=f"{type(exc).__name__}: {exc}"
                )
            finally:
                self._finish_ingest()

        self._ingest_thread = threading.Thread(
            target=_run, name="index-ingest", daemon=True
        )
        self._ingest_thread.start()
        return {"started": True, **self.ingest_state()}


    def _run_ensure_index(
        self, force_rebuild: bool = False, allow_full_rebuild: bool = True
    ) -> OpenSearchStore:
        """索引维护入口：限时抢锁，避免被后台重建的长期持锁挂住。"""
        if self._rebuild_state.get("running") and not force_rebuild:
            return self.store
        if not self._index_lock.acquire(timeout=5.0):
            logger.warning(
                "索引维护锁被长时间占用（后台重建进行中？），本次跳过索引维护"
            )
            return self.store
        try:
            return self._run_ensure_index_locked(force_rebuild, allow_full_rebuild)
        finally:
            self._index_lock.release()


    def _run_ensure_index_locked(
        self, force_rebuild: bool = False, allow_full_rebuild: bool = True
    ) -> OpenSearchStore:
        """切分 -> 本地嵌入 -> 写入 OpenSearch（per-doc 增量 + 别名蓝绿重建）。

        指纹 diff 驱动（docs/INDEX_REDESIGN_PLAN.md §1.5）：
          1. 无变化            -> 直接复用；
          2. 新增/修改/删除    -> 按文件粒度应用（删除零嵌入、修改只重嵌该文件）；
          3. 首次/换模型/改切分/强制/账本缺失 -> 蓝绿全量重建（新物理索引 + 原子切别名）。
        检索路径（allow_full_rebuild=False）不触发 3，交给后台 rebuild。
        """
        # 调用方（_run_ensure_index / 已持锁的写路径）保证串行；RLock 同线程重入立即返回
        with self._index_lock:
            self.settings.ensure_dirs()
            store = self.store
            store.ping()
            file_fps = self._compute_file_fingerprints()
            old_manifest = self._read_manifest() or {}
            old_fps = old_manifest.get("files", {})
            # 解析器版本变化必须全量重建：文件指纹不变时，否则会永远复用旧解析产物
            parse_changed = bool(old_manifest) and (
                old_manifest.get("parse_version") != PARSE_SCHEMA_VERSION
            )
            if parse_changed:
                logger.info(
                    "解析器版本变化（%s → %s），触发全量重建",
                    old_manifest.get("parse_version") or "legacy",
                    PARSE_SCHEMA_VERSION,
                )

            write_index, via_alias = store.resolve()
            base = self._physical_base()
            managed = bool(write_index) and via_alias and write_index.startswith(base)

            # 裸物理索引（旧脚本显式指定索引名）：保持历史行为，不做别名管理
            if write_index and not via_alias:
                return self._ensure_legacy(
                    store, file_fps, old_fps, force_rebuild, allow_full_rebuild
                )

            # 情况 1：指纹命中 -> 直接复用（解析器版本一致才允许）
            if (
                not force_rebuild
                and not parse_changed
                and managed
                and old_fps
                and file_fps == old_fps
                and store.doc_count() > 0
            ):
                logger.info("命中 OpenSearch 索引缓存，直接复用")
                return store

            # 情况 2：全量重建（首次/别名缺失/换模型/改 schema/改解析器/强制/账本缺失）
            need_rebuild = force_rebuild or not managed or parse_changed
            if not need_rebuild and not old_fps:
                if not file_fps and store.doc_count() == 0:
                    return store  # 空知识库是合法稳态（等待首次上传）
                need_rebuild = True
            if need_rebuild:
                if not allow_full_rebuild:
                    logger.warning(
                        "索引 %s 需要重建（首次/换模型/解析器升级）：检索请求不触发"
                        "同步全量重建，请调用 /api/index/rebuild 背后台构建",
                        store.index_name,
                    )
                    return store
                self._full_rebuild(store, file_fps)
                return store

            # 情况 3：增量（按文件 diff）
            added = [k for k in file_fps if k not in old_fps]
            changed = [k for k in old_fps if k in file_fps and old_fps[k] != file_fps[k]]
            removed = [k for k in old_fps if k not in file_fps]
            if added or changed or removed:
                self._apply_incremental(
                    store, file_fps, old_fps, added, changed, removed
                )
            return store


    def ensure_index_cached(
        self, ttl: float = 60.0, allow_full_rebuild: bool = False
    ) -> OpenSearchStore:
        """检索侧入口：ttl 内跳过 ensure_index 的 ping + 全目录扫描 + 别名查询。

        在线检索每次都做一次全目录 stat/SHA256 + 3 次 OpenSearch HTTP 太贵。
        写路径（上传/删除/重建/工具写入）仍直接调 ensure_index()，变更立即
        生效；只有绕过服务直接改 data/ 目录时，最多延迟 ttl 秒被发现。

        allow_full_rebuild 默认 False：检索线程里绝不同步跑全量重建
        （换模型后的首次提问曾因此卡分钟级），需要时走后台 rebuild。
        """
        if self._rebuild_state.get("running"):
            return self.store  # 蓝绿重建写新索引，旧别名继续服务检索
        now = time.monotonic()
        if now - self._last_ensured_at < ttl:
            return self.store
        # 重建线程长期持锁：限时抢锁失败就直接用当前索引，绝不排队等重建
        if not self._index_lock.acquire(timeout=5.0):
            logger.warning("索引维护锁被占用（后台重建？），本次检索直接使用当前索引")
            return self.store
        try:
            now = time.monotonic()
            if now - self._last_ensured_at < ttl:
                return self.store
            store = self.ensure_index(allow_full_rebuild=allow_full_rebuild)
            self._last_ensured_at = time.monotonic()
            return store
        finally:
            self._index_lock.release()


    def _apply_incremental(
        self,
        store: OpenSearchStore,
        file_fps: dict[str, str],
        old_fps: dict[str, str],
        added: list[str],
        changed: list[str],
        removed: list[str],
        job_id: str | None = None,
    ) -> None:
        """按文件粒度应用差异：先逐文件解析（失败隔离），成功项再删旧块并写入。

        单个坏文件不能拖垮整库检索：解析/切分失败的条目保留旧指纹（下次
        增量重试），其余文件照常更新。删除旧块放在新内容准备好之后，避免
        "先删后失败"把旧内容也弄丢。
        """
        if job_id is None and self._ingest_state.get("running"):
            job_id = self._ingest_state.get("job_id")
        parse_total = len(added) + len(changed)
        self._job_update(
            job_id,
            phase="parsing",
            progress={
                "phase": "parsing",
                "files_done": 0,
                "files_total": parse_total,
                "current": "",
            },
        )
        parents = self._load_parents()
        if parents is None:
            logger.warning("parent 副本账本缺失，降级为全量重建")
            self._full_rebuild(store, file_fps, job_id=job_id)
            return

        old_manifest = self._read_manifest() or {}
        old_reports = dict(old_manifest.get("parse_reports") or {})
        parse_reports = dict(old_reports)

        loaded: list[tuple[str, list, list]] = []
        failures: dict[str, str] = {}
        file_reports: dict = {}
        parsed_done = 0

        def _page_progress(done: int, total: int, rel_path: str) -> None:
            self._check_cancelled(job_id)
            self._job_update(
                job_id,
                progress={
                    "pages_done": done,
                    "pages_total": total,
                    "current": rel_path,
                },
            )

        for rel in added + changed:
            self._check_cancelled(job_id)
            try:
                docs = load_documents(
                    self.settings.data_dir,
                    {rel},
                    **self._loader_kwargs(report=file_reports),
                    page_progress_cb=_page_progress,
                )
                if not docs:
                    raise ValueError("未解析出内容")
                new_parents, new_children = self._split_parent_child(docs)
                loaded.append((rel, new_parents, new_children))
            except Exception as exc:
                failures[rel] = str(exc)[:200]
                logger.warning("增量索引跳过失败文件 %s：%s", rel, exc)
            parsed_done += 1
            self._job_update(
                job_id,
                progress={
                    "phase": "parsing",
                    "files_done": parsed_done,
                    "files_total": parse_total,
                    "current": rel,
                },
            )

        # 删除旧块：全量删除项 + 已成功解析的修改项（新增项没有旧块）
        # 删除前再检查一次取消：一旦开始删旧块，就尽量往前跑完（否则该文件
        # 会暂时缺席检索，直到下一次增量补回）。
        self._check_cancelled(job_id)
        replaced = {rel for rel, _, _ in loaded if rel in changed}
        for rel in removed + sorted(replaced):
            deleted = store.delete_by_document(rel)
            if deleted:
                logger.info("已删除文件 %s 的 %d 个旧块", rel, deleted)
            else:
                logger.warning(
                    "删除 %s 命中 0 块（若为旧版 schema 索引，请手动全量重建）", rel
                )
        dropped = set(removed) | replaced
        if dropped:
            parents = [
                p
                for p in parents
                if str(p.metadata.get("relative_path") or "") not in dropped
            ]

        indexed = 0
        embed_total = len(loaded)
        embed_done = 0
        self._job_update(
            job_id,
            phase="embedding",
            progress={
                "phase": "embedding",
                "files_done": 0,
                "files_total": embed_total,
                "pages_total": 0,
                "current": "",
            },
        )
        for rel, new_parents, new_children in loaded:
            self._check_cancelled(job_id)
            if not new_children:
                parents.extend(new_parents)
                embed_done += 1
                continue
            try:
                store.bulk_index(
                    new_children,
                    self.embeddings,
                    batch_size=self.settings.embed_batch_size,
                    batch_guard=self._cancel_guard(job_id),
                    refresh=False,
                )
                parents.extend(new_parents)
                indexed += len(new_children)
            except Exception as exc:
                failures[rel] = str(exc)[:200]
                logger.warning("增量索引写入失败 %s：%s", rel, exc)
            embed_done += 1
            self._job_update(
                job_id,
                progress={
                    "phase": "embedding",
                    "files_done": embed_done,
                    "files_total": embed_total,
                    "current": rel,
                },
            )

        # 失败文件保留旧指纹（下次继续重试）；新增但失败的文件不记账。
        effective_fps = dict(file_fps)
        for rel in failures:
            if rel in old_fps:
                effective_fps[rel] = old_fps[rel]
            else:
                effective_fps.pop(rel, None)
        # 解析报告：成功项覆盖；失败项保留旧报告；删除项移除
        for rel, report in file_reports.items():
            if rel not in failures:
                parse_reports[rel] = report
        for rel in failures:
            if rel in old_reports:
                parse_reports[rel] = old_reports[rel]
            else:
                parse_reports.pop(rel, None)
        for rel in removed:
            parse_reports.pop(rel, None)
        logger.info(
            "增量索引：%d 个文件成功（%d 块），%d 个失败待重试",
            len(loaded) - len(failures),
            indexed,
            len(failures),
        )
        self._job_update(
            job_id,
            stats={
                "files": len(loaded),
                "failures": len(failures),
                "indexed_chunks": indexed,
            },
        )
        # bulk_index(refresh=False) 的收尾：整批只 refresh 一次（逐文件 refresh
        # 在重建/批量导入时是主要耗时之一）。放在 _save_meta 前，doc_count 才准。
        if indexed:
            refresh = getattr(store, "refresh_index", None)
            if callable(refresh):
                refresh()
        self._save_meta(
            effective_fps,
            parents,
            child_count=store.doc_count(),
            parse_reports=parse_reports,
            # 增量只重解析了部分文件，必须沿用账本里的旧版本：写当前版本会让
            # index_health 误判"解析器已升级完成"，整库停在混合版本
            parse_version=old_manifest.get("parse_version") or "",
        )
        # 成功入库的文件记入 AI 元数据候选（仅后台 ingest 线程触发；请求路径
        # 的同步维护不自动烧模型调用）。内容变更的文件即使已有简介也强制重生成。
        if self._ingest_state.get("running"):
            ok_paths = [rel for rel, _, _ in loaded if rel not in failures]
            if ok_paths:
                ok_set = set(ok_paths)
                self._note_ingested_docs(
                    ok_paths, changed=[rel for rel in changed if rel in ok_set]
                )


    @staticmethod
    def _parsed_fingerprints(
        file_fps: dict[str, str], parse_reports: dict
    ) -> dict[str, str]:
        """只给解析成功的文件记账。

        失败文件若也写入指纹，下一次 ensure_index 会指纹命中直接复用，文件
        永久缺席索引；不记账则它会以 added 身份在下次增量里自动重试。
        """
        return {
            rel: fp
            for rel, fp in file_fps.items()
            if (parse_reports.get(rel) or {}).get("ok", True)
        }


    def _full_rebuild(
        self,
        store: OpenSearchStore,
        file_fps: dict[str, str],
        use_alias: bool = True,
        job_id: str | None = None,
        *,
        embeddings=None,
        base: str | None = None,
        alias: str | None = None,
        meta_dir: Path | None = None,
    ) -> None:
        """全量重建。别名模式 = 蓝绿：写新物理索引 -> 原子切别名 -> 清理旧索引。

        embeddings/base/alias/meta_dir：为指定模型（非当前服务模型）构建时传入；
        缺省取当前服务模型（旧行为完全不变）。
        """
        embeddings = embeddings or self.embeddings
        alias = alias or store.index_name
        base = base or self._physical_base_for(
            self.serving_embedding_entry(), embeddings.dimension
        )
        if job_id is None:
            if self._rebuild_state.get("running"):
                job_id = self._rebuild_state.get("job_id")
            elif self._ingest_state.get("running"):
                job_id = self._ingest_state.get("job_id")
        parse_reports: dict = {}
        files_total = len(list_data_files(self.settings.data_dir))
        if self._rebuild_state.get("running"):
            self._rebuild_state["progress"] = {
                "phase": "parsing",
                "files_done": 0,
                "files_total": files_total,
                "pages_done": 0,
                "current": "",
            }
        self._job_update(
            job_id,
            phase="parsing",
            progress={
                "phase": "parsing",
                "files_done": 0,
                "files_total": files_total,
                "current": "",
            },
        )

        parsed_done = 0

        def _progress(rel_path: str, pages: int) -> None:
            nonlocal parsed_done
            self._check_cancelled(job_id)
            parsed_done += 1
            if self._rebuild_state.get("running"):
                p = self._rebuild_state.setdefault("progress", {})
                p["files_done"] = parsed_done
                p["pages_done"] = int(p.get("pages_done") or 0) + int(pages)
                p["current"] = rel_path
            self._job_update(
                job_id,
                progress={
                    "phase": "parsing",
                    "files_done": parsed_done,
                    "files_total": files_total,
                    "current": rel_path,
                },
            )

        def _page_progress(done: int, total: int, rel_path: str) -> None:
            # 逐页进度只写任务账本；_rebuild_state 的 pages_done 仍由 _progress
            # 按文件累计，避免两套计数互相覆盖/重复累加。
            self._check_cancelled(job_id)
            self._job_update(
                job_id,
                progress={
                    "pages_done": done,
                    "pages_total": total,
                    "current": rel_path,
                },
            )

        documents = load_documents(
            self.settings.data_dir,
            **self._loader_kwargs(report=parse_reports, progress_cb=_progress),
            page_progress_cb=_page_progress,
        )
        if not documents:
            raise RuntimeError(
                f"数据目录 {self.settings.data_dir} 没有可索引的文档，请先上传文件"
            )
        parsed_fps = self._parsed_fingerprints(file_fps, parse_reports)
        if len(parsed_fps) != len(file_fps):
            logger.warning(
                "全量重建：%d 个文件解析失败，指纹不记账（下次增量自动重试）",
                len(file_fps) - len(parsed_fps),
            )
        parents, children = self._split_parent_child(documents)
        if self._rebuild_state.get("running"):
            self._rebuild_state.setdefault("progress", {})["phase"] = "embedding"
        self._job_update(
            job_id,
            phase="embedding",
            progress={
                "phase": "embedding",
                "files_done": files_total,
                "files_total": files_total,
                "pages_total": 0,
                "current": "",
            },
        )
        logger.info(
            "切分为 %d 个 parent、%d 个 child，开始本地嵌入",
            len(parents),
            len(children),
        )
        self._check_cancelled(job_id)
        if use_alias:
            physical = store.create_physical_index(
                base, dimension=embeddings.dimension
            )
            self._job_update(job_id, stats={"target_index": physical})
            try:
                store.bulk_index(
                    children,
                    embeddings,
                    batch_size=self.settings.embed_batch_size,
                    target=physical,
                    batch_guard=self._cancel_guard(job_id),
                )
                # 嵌入完成后再确认一次：取消请求在最后一批之后到达时，
                # 不切换别名（清理逻辑会删掉半成品索引，旧索引继续服务）。
                self._check_cancelled(job_id)
                store.swap_alias(physical, alias=alias)
            except Exception:
                # 失败清理新索引，别名仍指向旧索引（不影响检索）
                store.delete_index(physical)
                raise
            self._save_meta(
                parsed_fps,
                parents,
                child_count=len(children),
                parse_reports=parse_reports,
                dimension=embeddings.dimension,
                meta_dir=meta_dir,
            )
            for old in store.list_physical_indices(base):
                if old == physical:
                    continue
                try:
                    store.delete_index(old)
                    logger.info("已清理旧物理索引 %s", old)
                except Exception as exc:
                    logger.warning("清理旧物理索引 %s 失败：%s", old, exc)
            logger.info(
                "索引重建完成：别名 %s → %s",
                alias,
                physical,
            )
        else:
            if store.index_exists():
                store.delete_index()
            store.create_index(
                self.settings.opensearch_index, dimension=embeddings.dimension
            )
            store.bulk_index(
                children,
                embeddings,
                batch_size=self.settings.embed_batch_size,
                batch_guard=self._cancel_guard(job_id),
            )
            self._save_meta(
                parsed_fps,
                parents,
                child_count=len(children),
                parse_reports=parse_reports,
                dimension=embeddings.dimension,
                meta_dir=meta_dir,
            )
        self._job_update(
            job_id,
            stats={
                "files": len(parsed_fps),
                "parents": len(parents),
                "chunks": len(children),
            },
        )
        # 首次上传（索引不存在）由 ingest 线程走全量重建：解析成功的文件记入
        # AI 元数据候选；手动「重建索引」线程不触发（避免整库书全部重生成）。
        if self._ingest_state.get("running") and not self._rebuild_state.get("running"):
            self._note_ingested_docs(sorted(parsed_fps))


    def _ensure_legacy(
        self,
        store: OpenSearchStore,
        file_fps: dict[str, str],
        old_fps: dict[str, str],
        force_rebuild: bool,
        allow_full_rebuild: bool = True,
    ) -> OpenSearchStore:
        """裸物理索引（非别名）：保持历史语义——指纹命中复用，否则原地重建。"""
        if (
            not force_rebuild
            and old_fps
            and file_fps == old_fps
            and store.doc_count() > 0
        ):
            return store
        if not allow_full_rebuild:
            logger.warning(
                "裸物理索引 %s 需要重建：检索请求不触发同步重建",
                self.settings.opensearch_index,
            )
            return store
        logger.info("索引 %s 为裸物理索引，原地全量重建", self.settings.opensearch_index)
        self._full_rebuild(store, file_fps, use_alias=False)
        return store

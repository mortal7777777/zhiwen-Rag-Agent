"""RAG 服务 · 文档 AI 元数据（简介 / 标签 / 分类）。

入库完成后由后台线程逐篇调用聊天模型生成；也支持手动批量补全与单篇重生成。
状态经 /api/index/health 的 ai_meta 字段暴露（独立于 ingest_state 的键集契约）。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from ...db import repository as repo
from ...llm_text import message_text
from ...runtime_config import (
    build_chat_model,
    chat_provider_config,
    effective,
    effective_or,
    resolve_task_model_name,
)
from ..ai_meta import (
    MAX_SAMPLE_CHARS,
    build_meta_prompt,
    parse_meta_response,
    sample_from_parents,
)
from ..loader import TEXT_SUFFIXES, load_documents, read_text_robust

logger = logging.getLogger(__name__)


class AiMetaMixin:
    """文档 AI 元数据：队列 + 后台 worker + 生成/保存。"""

    # ---------------- 状态与队列 ----------------

    def ai_meta_state(self) -> dict:
        with self._ai_meta_lock:
            return dict(self._ai_meta_state)

    def _note_ingested_docs(self, paths, changed=None) -> None:
        """入库线程记录本次成功入库的文件（只记内存，收尾时统一触发）。"""
        with self._ai_meta_lock:
            for path in paths:
                path = str(path or "")
                if path and path not in self._ai_meta_candidates_set:
                    self._ai_meta_candidates.append(path)
                    self._ai_meta_candidates_set.add(path)
            if changed:
                self._ai_meta_changed.update(str(p) for p in changed if p)

    def _clear_ai_meta_candidates(self) -> tuple[list[str], set[str]]:
        with self._ai_meta_lock:
            candidates = list(self._ai_meta_candidates)
            changed = set(self._ai_meta_changed)
            self._ai_meta_candidates.clear()
            self._ai_meta_candidates_set.clear()
            self._ai_meta_changed.clear()
        return candidates, changed

    def _start_auto_ai_meta(self) -> None:
        """入库收尾：按开关把本次成功文件交给 AI 生成（默认只补缺失）。"""
        candidates, changed = self._clear_ai_meta_candidates()
        if not candidates:
            return
        if not effective_or(self.settings, "kb_auto_meta_enabled", True):
            return
        self.start_ai_meta_backfill(
            candidates,
            only_missing=True,
            force_paths=changed,
            reason="ingest",
        )

    def start_ai_meta_backfill(
        self,
        paths=None,
        *,
        only_missing: bool = True,
        force_paths=None,
        reason: str = "manual",
    ) -> dict:
        """把文档加入 AI 元数据队列（worker 未运行则启动）。

        - paths=None 表示全部文档；
        - only_missing=True 跳过已有成功结果的文档（force_paths 里的除外，
          内容变更的文件即使有旧简介也要重生成）；
        - 返回 {started, queued, ...state}。
        """
        documents = self.list_documents()
        valid = {str(d.get("relative_path") or "") for d in documents}
        metas = self._ai_meta_meta_map()
        force = {str(p) for p in (force_paths or []) if p}
        requested = [str(p) for p in (paths if paths is not None else valid)]
        targets: list[str] = []
        for path in requested:
            if path not in valid:
                continue
            if (
                only_missing
                and path not in force
                and self._ai_meta_done(metas.get(path))
            ):
                continue
            targets.append(path)

        with self._ai_meta_lock:
            added = 0
            for path in targets:
                if path in self._ai_meta_pending_set:
                    continue
                self._ai_meta_pending.append(path)
                self._ai_meta_pending_set.add(path)
                added += 1
            running = bool(self._ai_meta_state.get("running"))
            if not running:
                if not self._ai_meta_pending:
                    return {
                        "started": False,
                        "queued": 0,
                        "skip_reason": "no_targets",
                        **dict(self._ai_meta_state),
                    }
                self._ai_meta_state.update(
                    running=True,
                    reason=reason,
                    started_at=datetime.now().isoformat(timespec="seconds"),
                    finished_at=None,
                    total=len(self._ai_meta_pending),
                    done=0,
                    failed=0,
                    current="",
                    error=None,
                )
                self._ai_meta_thread = threading.Thread(
                    target=self._ai_meta_worker, name="ai-meta", daemon=True
                )
                self._ai_meta_thread.start()
            else:
                self._ai_meta_state["total"] = int(
                    self._ai_meta_state.get("total") or 0
                ) + added
        return {"started": True, "queued": added, **self.ai_meta_state()}

    # ---------------- worker ----------------

    def _ai_meta_worker(self) -> None:
        try:
            chat, model_id = self._build_ai_meta_chat()
        except Exception as exc:  # noqa: BLE001 - 批量初始化失败：记状态并结束
            logger.exception("AI 元数据生成初始化失败")
            with self._ai_meta_lock:
                self._ai_meta_state.update(
                    running=False,
                    finished_at=datetime.now().isoformat(timespec="seconds"),
                    current="",
                    error=f"{type(exc).__name__}: {exc}",
                )
                self._ai_meta_pending.clear()
                self._ai_meta_pending_set.clear()
                self._ai_meta_thread = None
            return

        while True:
            with self._ai_meta_lock:
                if not self._ai_meta_pending:
                    self._ai_meta_state.update(
                        running=False,
                        finished_at=datetime.now().isoformat(timespec="seconds"),
                        current="",
                        total=int(self._ai_meta_state.get("done") or 0)
                        + int(self._ai_meta_state.get("failed") or 0),
                    )
                    self._ai_meta_thread = None
                    return
                rel = self._ai_meta_pending.popleft()
                self._ai_meta_pending_set.discard(rel)
                self._ai_meta_state["current"] = rel
            ok = self._generate_one(rel, chat, model_id)
            with self._ai_meta_lock:
                key = "done" if ok else "failed"
                self._ai_meta_state[key] = int(self._ai_meta_state.get(key) or 0) + 1

    def _generate_one(self, relative_path: str, chat, model_id: str) -> bool:
        name = Path(relative_path).name
        metas = self._ai_meta_meta_map()
        # 只统计当前仍存在的文档分类：已删除文件的残留元数据不能继续影响归类
        valid_paths = {
            str(item.get("relative_path") or "") for item in self.list_documents()
        }
        existing = sorted(
            {
                str(meta.get("category") or "").strip()
                for path, meta in metas.items()
                if str(path or "") in valid_paths
                and str(meta.get("category") or "").strip()
            }
        )
        try:
            sample = self._sample_document(relative_path)
            if not sample.strip():
                raise ValueError("文档没有可用文本（扫描件或解析失败）")
            system_text, user_text = build_meta_prompt(name, sample, existing)
            self.acquire_llm()
            try:
                response = chat.invoke(
                    [
                        SystemMessage(content=system_text),
                        HumanMessage(content=user_text),
                    ]
                )
            finally:
                self.release_llm()
            parsed = parse_meta_response(message_text(getattr(response, "content", "")))
            if parsed is None:
                raise ValueError("模型输出无法解析为 JSON")
            category = parsed["category"]
            apply_category = category if category and category in set(existing) else None
            self._save_ai_meta(
                relative_path,
                description=parsed["description"],
                auto_tags=",".join(parsed["tags"]),
                ai_category=category,
                ai_model=model_id,
                status="ok",
                apply_category=apply_category,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - 单篇失败不中断批次
            logger.warning("AI 元数据生成失败 %s：%s", relative_path, exc)
            try:
                self._save_ai_meta(
                    relative_path,
                    description="",
                    auto_tags="",
                    ai_category="",
                    ai_model=model_id,
                    status="error",
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception as db_exc:  # noqa: BLE001 - 状态也存不上只记日志
                logger.warning("记录 AI 元数据失败状态出错 %s：%s", relative_path, db_exc)
            return False

    # ---------------- 模型与采样 ----------------

    def _build_ai_meta_chat(self):
        """构建批量共用的低温模型（空设置 = 主对话模型）。"""
        cfg = chat_provider_config(self.settings) or {}
        model_id = resolve_task_model_name(self.settings, "kb_auto_meta_model", cfg)
        chat = build_chat_model(
            cfg,
            model=model_id or None,
            temperature=0.0,
            timeout=60,
            max_retries=1,
            thinking={"type": "disabled"},
            extra_body={"thinking": {"type": "disabled"}},
        )
        return chat, model_id

    def _sample_document(self, relative_path: str) -> str:
        """优先读本地 parent 账本采样；缺失时回退原文件开头。"""
        parents = None
        try:
            parents = self._load_parents()
        except Exception:  # noqa: BLE001 - 账本损坏走文件回退
            parents = None
        if parents:
            sample = sample_from_parents(parents, relative_path)
            if sample.strip():
                return sample

        data_dir = Path(self.settings.data_dir)
        target = (data_dir / relative_path).resolve()
        try:
            if target.suffix.lower() in TEXT_SUFFIXES:
                return read_text_robust(target)[:MAX_SAMPLE_CHARS]
            documents = load_documents(data_dir, {relative_path}, layout_pdf=False)
            return "\n\n".join(d.page_content or "" for d in documents)[:MAX_SAMPLE_CHARS]
        except Exception as exc:  # noqa: BLE001 - 交给上层记 ai_status=error
            raise RuntimeError(f"读取文档内容失败：{exc}") from exc

    # ---------------- DB ----------------

    def _ai_meta_meta_map(self) -> dict[str, dict]:
        from ...db.database import SessionLocal, db_ready

        if not db_ready or SessionLocal is None:
            return {}
        db = SessionLocal()
        try:
            return repo.list_document_meta(db)
        except Exception as exc:  # noqa: BLE001 - 读不到元数据时退化为无分类
            logger.warning("读取文档元数据失败：%s", exc)
            return {}
        finally:
            db.close()

    @staticmethod
    def _ai_meta_done(meta: dict | None) -> bool:
        return bool(
            meta
            and str(meta.get("ai_status") or "") == "ok"
            and str(meta.get("description") or "").strip()
        )

    def _save_ai_meta(self, relative_path: str, **fields) -> None:
        from ...db.database import SessionLocal, db_ready

        if not db_ready or SessionLocal is None:
            raise RuntimeError("数据库不可用，无法保存 AI 元数据")
        db = SessionLocal()
        try:
            repo.save_ai_meta(db, relative_path, **fields)
        finally:
            db.close()

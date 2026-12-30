"""LearningService：校验/落地/撤销学习动作，全部经 CognitionStore 串行写文件。

- 动作默认生效条件见 N10（``evidence.decide_file_status``）：不满足时只写
  ``learning_actions(status='proposed', payload_after=完整字段)``，不写文件；
- ``apply_proposed_action`` 由用户触发落地（视为用户确认）；``revert_action``
  按 before_snapshot + hash 校验原样恢复（二次撤销 409）；
- 技能动作经共享 ``write_agent_skill``（仅 agent 目录、备份、原子写）。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import date, datetime
from pathlib import Path

from ..cognition.render import brief_text
from ..cognition.schema import (
    CONTENT_LIMITS,
    block_hash,
    canonical_block,
    canonical_node_file,
    make_node_id,
    normalize_node,
    today_str,
)
from ..cognition.search import _scope_allowed, default_scopes
from ..cognition.store import (
    CognitionConflict,
    CognitionError,
    CognitionNotFound,
    get_store,
)
from ..runtime_config import effective_or
from ..skills.agent_skills import (
    SkillCollisionError,
    clean_skill_name,
    restore_agent_skill_backup,
    write_agent_skill,
)
from . import repository as lrepo
from .cleanup import ACTION_REVERT_WINDOW_DAYS, action_within_revert_window
from .decision import ACTION_TYPES, coerce_decision, enforce_action_limits
from .evidence import (
    MIN_INDEPENDENT_SUCCESS,
    classify_failure,
    decide_file_status,
    evidence_counts,
    is_instructional_content,
    is_protected_content,
    is_user_confirmed_trigger,
    next_review_after,
)

logger = logging.getLogger(__name__)


class LearningActionError(RuntimeError):
    """动作校验/落地错误（携带 409 语义时用 CognitionConflict）。"""


def _as_float(value, default: float = 0.7) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return default


def _node_canonical_hash(node: dict) -> str:
    """节点落盘规范文本 hash（与 store 的单文件/块 hash 口径一致）。"""
    item = normalize_node(node)
    if str(item.get("type") or "") in ("method", "note", "skill_digest"):
        return block_hash(canonical_node_file(item))
    return block_hash(canonical_block(item))


def _current_node_hash(node: dict) -> str:
    clean = {k: v for k, v in (node or {}).items() if not str(k).startswith("_")}
    return _node_canonical_hash(clean)


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")[:40]


def _json_load(value, default):
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _review_days_for(settings, node_type: str) -> int:
    key = "learning_preference_review_days" if node_type == "preference" else "learning_review_days"
    fallback = 365 if node_type == "preference" else 180
    try:
        return int(effective_or(settings, key, fallback) or 0)
    except (TypeError, ValueError):
        return fallback


def _combine_snapshots(snaps: list[dict]) -> dict:
    files: list[dict] = []
    node_ids: list[str] = []
    for snap in snaps or []:
        files.extend(list((snap or {}).get("files") or []))
        node_ids.extend(str(x) for x in ((snap or {}).get("node_ids") or []))
    return {"files": files, "node_ids": list(dict.fromkeys(node_ids))}


def _ensure_verified_in(node: dict, scope: str, *, record_id=None) -> list[dict]:
    verified = [
        dict(v) for v in (node.get("verified_in") or []) if isinstance(v, dict) and v.get("scope")
    ]
    if not any(v.get("scope") == scope for v in verified):
        verified.append(
            {"scope": scope, "run_id": None, "date": today_str(), "record_id": record_id}
        )
    return verified


def _has_external_provenance(node: dict, snapshot=None) -> bool:
    prov = str(node.get("provenance") or "self")
    if prov in ("external", "mixed"):
        return True
    for sid in (node.get("links") or {}).get("sources") or []:
        sn = (snapshot.nodes.get(sid) if snapshot is not None else None) or {}
        if str(sn.get("provenance") or "") == "external":
            return True
        if str(sid).startswith("skill:") and not str(sid).startswith("skill:agent/"):
            return True
    return False


class LearningService:
    def __init__(self, settings, *, store=None, rag=None):
        self.settings = settings
        self._store = store
        self.rag = rag

    @property
    def store(self):
        if self._store is None:
            self._store = get_store(self.settings)
        return self._store

    # ---------------- scope / 来源计算 ----------------

    def resolve_scope(
        self, raw_scope: str | None, scope_note: str | None, *, project_dir: str | None = None
    ) -> str:
        raw = str(raw_scope or "global").strip()
        if raw in ("", "global"):
            return "global"
        if raw.startswith("task:"):
            value = _slugify(raw.split(":", 1)[1])
            return f"task:{value}" if value else "task:general"
        if raw.startswith("project:"):
            slug = _slugify(raw.split(":", 1)[1])
            if slug == "unspecified":
                return "project:unspecified"
            # P1-4：只接受已登记/已存在的项目 slug，防止模型发明永远不可见的孤儿项目作用域
            if slug and self.store.project_slug_exists(slug):
                return f"project:{slug}"
            return "project:unspecified"
        if raw == "project":
            if project_dir:
                try:
                    slug = self.store.register_project(project_dir)
                    return f"project:{slug}"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("登记项目失败（回退 unspecified）：%s", exc)
            return "project:unspecified"
        if raw == "task":
            note = str(scope_note or "").strip()
            match = re.search(r"task:([a-z0-9][a-z0-9\-]*)", note)
            if match:
                return f"task:{match.group(1)}"
            slug = _slugify(note.split()[0] if note else "")
            return f"task:{slug}" if slug else "task:general"
        return "global"

    def _origin(self, user_trigger: str | None) -> str:
        mapping = {
            "feedback": "feedback",
            "feedback_answer": "feedback",
            "review": "review",
            "tool": "tool",
            "manual": "manual",
            "digest": "digest",
            "migration": "legacy",
        }
        return mapping.get(str(user_trigger or ""), "manual")

    def _context_refs(
        self, *, conversation_id: int | None, message_id: int | None, record_id: int | None, run_id: int | None = None
    ) -> list[str]:
        refs: list[str] = []
        if conversation_id is not None:
            refs.append(f"conv#{int(conversation_id)}")
        if message_id is not None:
            refs.append(f"msg#{int(message_id)}")
        if record_id is not None:
            refs.append(f"record#{int(record_id)}")
        if run_id is not None:
            refs.append(f"run#{int(run_id)}")
        return refs

    def _event_ids(self, record) -> list[int]:
        if record is None:
            return []
        raw = getattr(record, "practice_event_ids", None)
        data = _json_load(raw, [])
        out = []
        for item in data if isinstance(data, list) else []:
            try:
                out.append(int(item))
            except (TypeError, ValueError):
                continue
        return out

    def _event_map(self, db, ids: list[int]) -> dict[int, dict]:
        if db is None or not ids:
            return {}
        try:
            return lrepo.get_events_by_ids(db, ids)
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取实践事件失败：%s", exc)
            return {}

    def _success_event_ids(self, event_ids: list[int], event_map: dict[int, dict]) -> list[int]:
        if not event_map:
            return []
        return [
            int(eid)
            for eid in event_ids
            if event_map.get(int(eid)) and event_map[int(eid)].get("outcome") == "ok"
        ]

    def _provenance_for_sources(self, sources: list[str], snapshot) -> str:
        provs = set()
        for sid in sources or []:
            s = str(sid)
            if s.startswith("skill:"):
                origin = s.split(":", 1)[1].split("/", 1)[0]
                provs.add("self" if origin == "agent" else ("system" if origin == "zhiwen" else "external"))
                continue
            node = snapshot.nodes.get(s)
            if node is not None:
                provs.add(str(node.get("provenance") or "self"))
        if not provs:
            return "self"
        if provs == {"external"}:
            return "external"
        if "external" in provs and ({"self", "mixed"} & provs):
            return "mixed"
        if provs == {"system"}:
            return "system"
        if "mixed" in provs:
            return "mixed"
        return "self"

    def _external_only(self, sources: list[str], snapshot) -> bool:
        if not sources:
            return False
        found = 0
        for sid in sources:
            s = str(sid)
            if s.startswith("skill:"):
                origin = s.split(":", 1)[1].split("/", 1)[0]
                if origin == "agent":
                    return False
                found += 1
                continue
            node = snapshot.nodes.get(s)
            if node is None:
                continue
            found += 1
            if str(node.get("provenance") or "self") != "external":
                return False
        return found > 0

    def _self_skill_enabled(self, sources: list[str], snapshot, enabled_keys: set[str]) -> bool | None:
        """若原则来源含自创技能 digest → 返回是否至少一个启用；否则 None。"""
        self_keys: list[str] = []
        for sid in sources or []:
            s = str(sid)
            if s.startswith("skill:agent/"):
                self_keys.append(re.sub(r"[^a-z0-9]+", "", s.split("/", 1)[1].lower()))
                continue
            node = snapshot.nodes.get(s)
            if node is not None and node.get("type") == "skill_digest" and node.get("provenance") != "external":
                self_keys.append(re.sub(r"[^a-z0-9]+", "", str(node.get("skill_name") or "").lower()))
        if not self_keys:
            return None
        return any(k in enabled_keys for k in self_keys if k)

    def _enabled_keys(self, db) -> set[str]:
        try:
            from ..skills import load_prefs

            prefs = load_prefs(db) if db is not None else {}
            names = prefs.get("enabled") or []
            return {re.sub(r"[^a-z0-9]+", "", str(n).lower()) for n in names}
        except Exception:  # noqa: BLE001
            return set()

    # ---------------- 决策入口 ----------------

    def apply_decision(self, record, decision, *, db, force_apply: bool = False) -> dict:
        """执行模型决策（0~3 动作）；返回结果摘要与逐动作结果。"""
        data = coerce_decision(decision)
        raw_actions = list(data.get("actions") or [])
        actions, dropped = enforce_action_limits(raw_actions)
        results: list[dict] = []
        for reason in dropped:
            results.append({"type": "limit", "status": "rejected", "reason": reason})
        user_trigger = getattr(record, "trigger", None) if record is not None else None
        rating = getattr(record, "rating", None) if record is not None else None
        event_ids = self._event_ids(record)
        # 会话所在项目作为 scope 判定上下文（resolve_scope / node_update 范围校验）
        project_dir = None
        conv_id = getattr(record, "conversation_id", None) if record is not None else None
        if conv_id and db is not None:
            try:
                from ..db.models import Conversation

                conv = db.get(Conversation, int(conv_id))
                project_dir = str(getattr(conv, "project_dir", "") or "") or None
            except Exception:  # noqa: BLE001
                project_dir = None
        for raw in actions:
            result = self._apply_action(
                raw,
                db=db,
                trigger="learning",
                record_id=getattr(record, "id", None),
                conversation_id=conv_id,
                message_id=getattr(record, "message_id", None),
                user_trigger=user_trigger,
                rating=rating,
                event_ids=event_ids,
                force_apply=force_apply,
                project_dir=project_dir,
            )
            results.append(result)
        applied = [r for r in results if r.get("status") == "applied"]
        proposed = [r for r in results if r.get("status") == "proposed"]
        rejected = [r for r in results if r.get("status") in ("rejected", "failed")]
        summary_parts = []
        if applied:
            summary_parts.append(
                "已应用：" + "、".join(
                    f"{r.get('type')}->{r.get('target_id') or '-'}" for r in applied[:4]
                )
            )
        if proposed:
            summary_parts.append(
                "待确认：" + "、".join(
                    f"{r.get('type')}->{r.get('target_id') or '-'}" for r in proposed[:4]
                )
            )
        if rejected and not (applied or proposed):
            summary_parts.append("未落地：" + "；".join(str(r.get("reason") or r.get("error") or "")[:80] for r in rejected[:2]))
        summary = "；".join(summary_parts) if summary_parts else (str(data.get("skip_reason") or "")[:200] or "无动作")
        return {
            "summary": summary[:500],
            "skip_reason": (str(data.get("skip_reason") or "")[:300] or None),
            "applied": len(applied),
            "proposed": len(proposed),
            "rejected": len(rejected),
            "results": results,
        }

    # ---------------- 单动作落地 ----------------

    def _reject(self, db, *, action_type: str, trigger: str, record_id, conversation_id, reason: str, status: str = "rejected", error: str | None = None) -> dict:
        action_id = None
        try:
            action_id = lrepo.insert_action(
                db,
                record_id=record_id,
                trigger=trigger,
                conversation_id=conversation_id,
                action_type=action_type or "unknown",
                status="failed" if status in ("rejected", "failed") else status,
                reason=reason,
                error=error,
            )
            # 拒绝类动作不保留为可撤销动作，但留审计行（failed）
        except Exception:  # noqa: BLE001
            pass
        return {
            "type": action_type,
            "status": "rejected",
            "action_id": action_id,
            "target_id": None,
            "reason": reason,
            "error": error or reason,
        }

    def _insert_partial(
        self, db, *, action_type: str, payload: dict | None, snapshot: dict, target_id: str | None,
        trigger: str, record_id, conversation_id, reason: str, error: str,
    ) -> dict:
        """多文件动作失败且回滚未完全成功：留 partial 动作 + 快照供用户撤销。"""
        action_id = None
        try:
            action_id = lrepo.insert_action(
                db,
                record_id=record_id,
                trigger=trigger,
                conversation_id=conversation_id,
                action_type=action_type,
                status="partial",
                target_id=target_id,
                payload_after=payload,
                before_snapshot=snapshot,
                reason=reason or "部分写入失败，可撤销",
                error=error[:500],
            )
        except Exception:  # noqa: BLE001
            pass
        return {
            "type": action_type,
            "status": "failed",
            "partial": True,
            "action_id": action_id,
            "target_id": target_id,
            "reason": "部分写入失败，已保留可撤销快照",
            "error": error[:500],
        }

    def _rollback_snaps(self, snaps: list[dict]) -> dict | None:
        """多步文件写回滚；成功返回 None，失败返回剩余快照（可后续撤销）。"""
        combined = _combine_snapshots(snaps)
        if not combined.get("files"):
            return None
        try:
            self.store.revert_snapshot(combined)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("多文件动作回滚失败（保留快照供撤销）：%s", exc)
            return combined

    def _reject_or_partial(
        self, db, exc: Exception, *, action_type: str, trigger: str, record_id, conversation_id,
        reason: str,
    ) -> dict:
        partial = getattr(exc, "cognition_partial_snapshot", None)
        if isinstance(partial, dict) and partial.get("files"):
            return self._insert_partial(
                db, action_type=action_type, payload=None, snapshot=partial,
                target_id=None, trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=reason, error=str(exc),
            )
        return self._reject(
            db, action_type=action_type, trigger=trigger, record_id=record_id,
            conversation_id=conversation_id, reason=str(exc), error=str(exc),
        )

    def _insert_proposed(
        self, db, *, action_type: str, payload: dict, target_id: str | None, trigger: str,
        record_id, conversation_id, reason: str,
    ) -> dict:
        action_id = lrepo.insert_action(
            db,
            record_id=record_id,
            trigger=trigger,
            conversation_id=conversation_id,
            action_type=action_type,
            status="proposed",
            target_id=target_id,
            payload_after=payload,
            before_snapshot=None,
            reason=reason,
        )
        return {
            "type": action_type,
            "status": "proposed",
            "action_id": action_id,
            "target_id": target_id,
            "reason": reason or "待确认",
        }

    def _insert_applied(
        self, db, *, action_type: str, payload: dict, snapshot: dict, target_id: str | None,
        trigger: str, record_id, conversation_id, reason: str,
    ) -> dict:
        action_id = lrepo.insert_action(
            db,
            record_id=record_id,
            trigger=trigger,
            conversation_id=conversation_id,
            action_type=action_type,
            status="applied",
            target_id=target_id,
            payload_after=payload,
            before_snapshot=snapshot,
            reason=reason,
        )
        return {
            "type": action_type,
            "status": "applied",
            "action_id": action_id,
            "target_id": target_id,
            "reason": reason,
        }

    def _applying_expectation(
        self, action_type: str, payload: dict | None, target_id: str | None = None
    ) -> dict:
        """P2-5：applying 动作记录预期落盘后的节点 hash + 目标文件，启动恢复据此精确对账。"""
        payload = payload if isinstance(payload, dict) else {}
        meta: dict = {}
        try:
            node = None
            if action_type in ("node_add", "note_add"):
                node = normalize_node(payload)
            elif action_type == "method_add":
                raw = dict(payload.get("node") or payload)
                raw["type"] = "method"
                sources = [str(s) for s in (payload.get("sources") or []) if str(s).strip()]
                if sources:
                    links = dict(raw.get("links") or {})
                    links["sources"] = list(
                        dict.fromkeys(list(links.get("sources") or []) + sources)
                    )
                    raw["links"] = links
                node = normalize_node(raw)
            elif action_type == "node_update":
                existing = self.store.node_by_id(target_id) if target_id else None
                if existing is not None:
                    clean = {k: v for k, v in existing.items() if not str(k).startswith("_")}
                    update = payload.get("_update")
                    if isinstance(update, dict):
                        node = normalize_node({**clean, **update})
                    else:
                        extra = {
                            k: v for k, v in payload.items()
                            if not str(k).startswith("_")
                        }
                        node = normalize_node({**clean, **extra})
            elif action_type == "node_supersede":
                raw = payload.get("node")
                if isinstance(raw, dict) and raw:
                    node = normalize_node(raw)
            elif action_type == "node_confirm":
                existing = self.store.node_by_id(target_id) if target_id else None
                if existing is not None:
                    clean = {k: v for k, v in existing.items() if not str(k).startswith("_")}
                    changes = {
                        k: v for k, v in payload.items()
                        if not str(k).startswith("_") and k != "_update"
                    }
                    node = normalize_node({**clean, **changes})
            if node is not None:
                meta["_expected_after_hash"] = _node_canonical_hash(node)
                try:
                    meta["_target_path"] = str(self.store.file_for_node(node))
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("计算 applying 预期 hash 失败（忽略）：%s", exc)
            return {}
        return meta

    def _run_applied(
        self, db, *, action_type: str, payload: dict | None, target_id: str | None,
        trigger: str, record_id, conversation_id, reason: str, writer,
    ) -> dict:
        """P1-9：文件写入前先落 applying 动作并提交，写成功后再置 applied。

        - ``writer`` 返回 ``(payload_after, snapshot, target_id)``；
        - P2-5：applying payload 带预期节点 hash/目标路径，崩溃恢复按 hash 对账；
        - 写失败：动作置 failed（回滚未完全成功则置 partial + 快照可撤销）；
        - 进程在写入前后被杀：启动恢复 ``recover_applying_actions`` 按文件现状对账。
        """
        action_id: int | None = None
        meta = self._applying_expectation(action_type, payload, target_id)
        stored_payload = dict(payload) if isinstance(payload, dict) else payload
        if isinstance(stored_payload, dict) and meta:
            stored_payload.update(meta)
        try:
            action_id = lrepo.insert_action(
                db,
                record_id=record_id,
                trigger=trigger,
                conversation_id=conversation_id,
                action_type=action_type,
                status="applying",
                target_id=target_id,
                payload_after=stored_payload,
                reason=reason or None,
            )
            db.flush()
            db.commit()
        except Exception as exc:  # noqa: BLE001 - 审计预写失败不阻断动作
            logger.debug("预写 applying 动作失败（忽略）：%s", exc)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            action_id = None
        try:
            final_payload, snapshot, final_target = writer()
        except Exception as exc:
            partial = getattr(exc, "cognition_partial_snapshot", None)
            has_partial = isinstance(partial, dict) and bool(partial.get("files"))
            if action_id is not None:
                try:
                    if has_partial:
                        lrepo.update_action(
                            db, action_id, status="partial", before_snapshot=partial,
                            error=str(exc)[:500],
                        )
                    else:
                        lrepo.update_action(db, action_id, status="failed", error=str(exc)[:500])
                    db.flush()
                except Exception:  # noqa: BLE001
                    pass
            if has_partial:
                return {
                    "type": action_type,
                    "status": "failed",
                    "partial": True,
                    "action_id": action_id,
                    "target_id": target_id,
                    "reason": "部分写入失败，已保留可撤销快照",
                    "error": str(exc)[:500],
                }
            return {
                "type": action_type,
                "status": "failed",
                "action_id": action_id,
                "target_id": None,
                "reason": str(exc),
                "error": str(exc)[:500],
            }
        now = datetime.now()
        if isinstance(final_payload, dict) and meta:
            final_payload = {**final_payload, **meta}
        if action_id is None:
            action_id = lrepo.insert_action(
                db,
                record_id=record_id,
                trigger=trigger,
                conversation_id=conversation_id,
                action_type=action_type,
                status="applied",
                target_id=final_target,
                payload_after=final_payload,
                before_snapshot=snapshot,
                reason=reason or None,
            )
        else:
            try:
                lrepo.update_action(
                    db,
                    action_id,
                    status="applied",
                    payload_after=final_payload,
                    before_snapshot=snapshot,
                    target_id=final_target,
                    applied_at=now,
                )
                db.flush()
            except Exception as exc:  # noqa: BLE001
                logger.warning("更新动作 %s 为 applied 失败：%s", action_id, exc)
        return {
            "type": action_type,
            "status": "applied",
            "action_id": action_id,
            "target_id": final_target,
            "reason": reason,
        }

    def _build_entry_node(
        self, action: dict, *, node_type: str, scope: str, refs: list[str], origin: str,
        event_supports: list[int], extra_links: dict | None = None,
    ) -> tuple[dict, list[str]]:
        title = " ".join(str(action.get("title") or "").split())[:80]
        content = str(action.get("content") or "").strip()
        context = str(action.get("context") or "").strip()[:300]
        not_applicable = str(action.get("not_applicable") or "").strip()[:200]
        scope_note = str(action.get("scope_note") or "").strip()[:200]
        when = str(action.get("when_to_use") or "").strip()[:120] or brief_text(context or title, 60)
        errors: list[str] = []
        if node_type not in ("fact", "preference", "experience"):
            errors.append(f"不支持的节点类型：{node_type}")
        if not title:
            errors.append("缺少 title")
        if not content:
            errors.append("缺少 content")
        limit = CONTENT_LIMITS.get(node_type, 600)
        if len(content) > limit and node_type != "method":
            errors.append(f"正文超过上限 {limit} 字")
        if node_type in ("preference", "experience") and not context:
            errors.append(f"{node_type} 必须提供 context")
        if scope == "project:unspecified" and not scope_note:
            scope_note = "待确认项目范围"
        if errors:
            return {}, errors
        confidence = _as_float(action.get("confidence"), 0.7)
        links = dict(action.get("links") or {})
        if extra_links:
            links.update(extra_links)
        node = normalize_node(
            {
                "id": make_node_id(node_type),
                "type": node_type,
                "title": title,
                "content": content,
                "scope": scope,
                "scope_note": scope_note,
                "status": "active",
                "confidence": confidence,
                "provenance": "self",
                "origin": origin,
                "level": "case" if node_type == "experience" else "entry",
                "context": context,
                "when_to_use": when,
                "not_applicable": not_applicable,
                "source_refs": list(dict.fromkeys(refs)),
                "created": today_str(),
                "verified": today_str(),
                "review_after": next_review_after(_review_days_for(self.settings, node_type)),
                "links": links,
                "evidence": {"supports": list(dict.fromkeys(event_supports))},
                "verified_in": [],
            }
        )
        return node, []

    def _apply_action(
        self,
        raw: dict,
        *,
        db,
        trigger: str,
        record_id: int | None,
        conversation_id: int | None,
        message_id: int | None,
        user_trigger: str | None,
        rating: int | None,
        event_ids: list[int],
        force_apply: bool = False,
        user_confirmed: bool | None = None,
        user_accepted: bool | None = None,
        project_dir: str | None = None,
        source_skill_enabled: bool | None = None,
    ) -> dict:
        action = dict(raw or {})
        action_type = str(action.get("type") or "").strip()
        reason = str(action.get("reason") or "").strip()[:300]
        if action_type not in ACTION_TYPES:
            return self._reject(
                db, action_type=action_type or "unknown", trigger=trigger,
                record_id=record_id, conversation_id=conversation_id,
                reason=f"未知动作类型：{action_type or '(空)'}",
            )
        try:
            if action_type == "node_add":
                return self._action_node_add(
                    action, db=db, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, message_id=message_id,
                    user_trigger=user_trigger, rating=rating, event_ids=event_ids,
                    force_apply=force_apply, user_confirmed=user_confirmed,
                    project_dir=project_dir, reason=reason, source_skill_enabled=source_skill_enabled,
                )
            if action_type == "node_update":
                return self._action_node_update(
                    action, db=db, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, message_id=message_id,
                    user_trigger=user_trigger, rating=rating, event_ids=event_ids,
                    force_apply=force_apply, user_confirmed=user_confirmed,
                    project_dir=project_dir, reason=reason,
                )
            if action_type == "node_supersede":
                return self._action_node_supersede(
                    action, db=db, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, message_id=message_id,
                    user_trigger=user_trigger, rating=rating, event_ids=event_ids,
                    force_apply=force_apply, user_confirmed=user_confirmed,
                    project_dir=project_dir, reason=reason,
                )
            if action_type == "node_confirm":
                return self._action_node_confirm(
                    action, db=db, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, force_apply=force_apply,
                    reason=reason, project_dir=project_dir,
                )
            if action_type == "method_add":
                return self._action_method_add(
                    action, db=db, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, message_id=message_id,
                    user_trigger=user_trigger, rating=rating, event_ids=event_ids,
                    force_apply=force_apply, user_confirmed=user_confirmed,
                    user_accepted=user_accepted, project_dir=project_dir,
                    reason=reason, source_skill_enabled=source_skill_enabled,
                )
            if action_type == "method_link":
                return self._action_method_link(
                    action, db=db, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, reason=reason,
                    project_dir=project_dir,
                )
            if action_type in ("skill_create", "skill_update"):
                return self._action_skill(
                    action, action_type=action_type, db=db, trigger=trigger,
                    record_id=record_id, conversation_id=conversation_id,
                    force_apply=force_apply, user_confirmed=user_confirmed,
                    project_dir=project_dir, reason=reason,
                    user_trigger=user_trigger, rating=rating,
                )
            if action_type == "note_add":
                return self._action_note_add(
                    action, db=db, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, message_id=message_id,
                    user_trigger=user_trigger, rating=rating, event_ids=event_ids,
                    force_apply=force_apply, user_confirmed=user_confirmed,
                    project_dir=project_dir, reason=reason,
                )
        except (SkillCollisionError, ValueError) as exc:
            return self._reject(
                db, action_type=action_type, trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=str(exc),
            )
        except (CognitionConflict, CognitionError, CognitionNotFound) as exc:
            logger.warning("动作 %s 落地失败：%s", action_type, exc)
            partial = getattr(exc, "cognition_partial_snapshot", None)
            if isinstance(partial, dict) and partial.get("files"):
                return self._reject_or_partial(
                    db, exc, action_type=action_type, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, reason=str(exc),
                )
            return self._reject(
                db, action_type=action_type, trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=str(exc), error=str(exc),
            )
        except Exception as exc:  # noqa: BLE001 - 单动作失败不拖垮其他动作
            logger.warning("动作 %s 异常：%s", action_type, exc, exc_info=False)
            partial = getattr(exc, "cognition_partial_snapshot", None)
            if isinstance(partial, dict) and partial.get("files"):
                return self._reject_or_partial(
                    db, exc, action_type=action_type, trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id, reason=f"动作执行异常：{exc}",
                )
            return self._reject(
                db, action_type=action_type, trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"动作执行异常：{exc}", error=str(exc),
            )
        return self._reject(
            db, action_type=action_type, trigger=trigger, record_id=record_id,
            conversation_id=conversation_id, reason="未处理动作",
        )

    # ---- 具体动作 ----

    def _auto_save(self) -> bool:
        return bool(effective_or(self.settings, "learning_auto_save_memory", True))

    def _action_node_add(
        self, action, *, db, trigger, record_id, conversation_id, message_id,
        user_trigger, rating, event_ids, force_apply, user_confirmed, project_dir,
        reason, source_skill_enabled,
    ) -> dict:
        node_type = str(action.get("node_type") or action.get("type") or "").strip()
        if node_type not in ("fact", "preference", "experience"):
            return self._reject(
                db, action_type="node_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"node_add 需要 node_type∈fact/preference/experience（得到 {node_type!r}）",
            )
        scope = self.resolve_scope(action.get("scope"), action.get("scope_note"), project_dir=project_dir)
        refs = self._context_refs(
            conversation_id=conversation_id, message_id=message_id, record_id=record_id
        )
        event_map = self._event_map(db, event_ids)
        supports = self._success_event_ids(event_ids, event_map)
        node, errs = self._build_entry_node(
            action, node_type=node_type, scope=scope, refs=refs,
            origin=self._origin(user_trigger), event_supports=supports,
        )
        if errs:
            return self._reject(
                db, action_type="node_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="；".join(errs),
            )
        # 重复检测：同 type + scope + 规范化正文完全相同 → 拒绝重复
        snapshot = self.store.scan()
        for existing in snapshot.nodes.values():
            if (
                existing.get("type") == node_type
                and existing.get("scope") == scope
                and " ".join(str(existing.get("content") or "").split())
                == " ".join(str(node.get("content") or "").split())
            ):
                return self._reject(
                    db, action_type="node_add", trigger=trigger, record_id=record_id,
                    conversation_id=conversation_id,
                    reason=f"重复内容已存在：#{existing.get('id')}",
                )
        counts = evidence_counts(supports, [], event_map)
        protected = is_protected_content(node["title"] + "\n" + node["content"] + "\n" + node["context"])
        confirmed = bool(user_confirmed) or is_user_confirmed_trigger(user_trigger, rating)
        status = decide_file_status(
            node_type=node_type,
            provenance="self",
            confidence=node["confidence"],
            auto_save=(True if force_apply else self._auto_save()),
            protected=protected and not force_apply,
            supports_independent=counts["supports_independent"],
            user_confirmed=confirmed,
            trigger=user_trigger,
            rating=rating,
        )
        if status != "active" and not force_apply:
            return self._insert_proposed(
                db, action_type="node_add", payload=node, target_id=node["id"],
                trigger=trigger, record_id=record_id, conversation_id=conversation_id,
                reason=reason or ("低置信/防护/证据不足，待确认"),
            )
        node["status"] = "active"

        def _write_node_add():
            written, snap = self.store.add_node(node)
            return written, snap, written["id"]

        return self._run_applied(
            db, action_type="node_add", payload=node, target_id=node["id"],
            trigger=trigger, record_id=record_id, conversation_id=conversation_id,
            reason=reason, writer=_write_node_add,
        )

    def _action_node_update(
        self, action, *, db, trigger, record_id, conversation_id, message_id,
        user_trigger, rating, event_ids, force_apply, user_confirmed, project_dir,
        reason,
    ) -> dict:
        target = str(action.get("target_id") or "").strip().lstrip("#")
        snapshot = self.store.scan()
        existing = snapshot.nodes.get(target)
        if existing is None:
            return self._reject(
                db, action_type="node_update", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"目标节点不存在：{target}",
            )
        # P1-11：模型只能更新当前上下文可见范围（global + task:* + 当前项目）内的节点
        project_scope = self.store.scope_for_project(project_dir) if project_dir else None
        if not _scope_allowed(str(existing.get("scope") or "global"), default_scopes(project_scope)):
            return self._reject(
                db, action_type="node_update", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id,
                reason=f"目标节点不在当前可修改范围（{existing.get('scope')}）：{target}",
            )
        if existing.get("status") not in ("active", "stale"):
            return self._reject(
                db, action_type="node_update", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"目标状态不允许更新：{existing.get('status')}",
            )
        if existing.get("type") in ("method", "skill_digest", "note"):
            # 单节点文件更新同样走通用 replace；method 更新需保留 type
            pass
        changes: dict = {}
        for field in ("content", "title", "context", "not_applicable", "when_to_use", "scope_note"):
            if action.get(field):
                changes[field] = str(action.get(field)).strip()
        if action.get("scope"):
            changes["scope"] = self.resolve_scope(
                action.get("scope"), action.get("scope_note") or existing.get("scope_note"), project_dir=project_dir
            )
        if action.get("links") and isinstance(action.get("links"), dict):
            merged_links = dict(existing.get("links") or {})
            for k, v in action["links"].items():
                if k in ("related", "sources", "supersedes"):
                    merged_links[k] = v
            changes["links"] = merged_links
        if not changes:
            return self._reject(
                db, action_type="node_update", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="没有可更新字段",
            )
        event_map = self._event_map(db, event_ids)
        supports_new = self._success_event_ids(event_ids, event_map)
        old_ev = dict(existing.get("evidence") or {})
        supports = list(dict.fromkeys(list(old_ev.get("supports") or []) + supports_new))
        contradicts = list(old_ev.get("contradicts") or [])
        counts = evidence_counts(supports, contradicts, event_map)
        old_clean = {k: v for k, v in existing.items() if not k.startswith("_")}
        candidate = normalize_node({**old_clean, **changes})
        candidate["evidence"] = {"supports": supports, **({"contradicts": contradicts} if contradicts else {})}
        errs = self.store.validate_node(candidate)
        if errs:
            return self._reject(
                db, action_type="node_update", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="；".join(errs),
            )
        protected = is_protected_content(candidate.get("content") or "")
        confirmed = bool(user_confirmed) or is_user_confirmed_trigger(user_trigger, rating)
        confidence = _as_float(action.get("confidence"), float(existing.get("confidence") or 0.7))
        status = decide_file_status(
            node_type=str(existing.get("type") or "fact"),
            provenance=str(existing.get("provenance") or "self"),
            confidence=confidence,
            auto_save=(True if force_apply else self._auto_save()),
            protected=protected and not force_apply,
            supports_independent=counts["supports_independent"],
            user_confirmed=confirmed,
            trigger=user_trigger,
            rating=rating,
        )
        update_changes = dict(changes)
        update_changes["evidence"] = candidate["evidence"]
        if status != "active" and not force_apply:
            # P1-11：记录提案时的块 hash，用户 apply 时若节点已被改动 → 409 不覆盖
            base_text = (
                canonical_block(old_clean)
                if existing.get("_kind") == "block"
                else canonical_node_file(old_clean)
            )
            payload = dict(candidate)
            payload["_expected_block_hash"] = block_hash(base_text)
            return self._insert_proposed(
                db, action_type="node_update", payload=payload, target_id=target,
                trigger=trigger, record_id=record_id, conversation_id=conversation_id,
                reason=reason or "证据不足/低置信，待确认",
            )
        def _write_node_update():
            written, snap, _old = self.store.replace_node(target, update_changes)
            return written, snap, target

        return self._run_applied(
            db, action_type="node_update", payload=dict(candidate, _update=update_changes), target_id=target,
            trigger=trigger, record_id=record_id, conversation_id=conversation_id,
            reason=reason, writer=_write_node_update,
        )

    def _action_node_supersede(
        self, action, *, db, trigger, record_id, conversation_id, message_id,
        user_trigger, rating, event_ids, force_apply, user_confirmed, project_dir,
        reason,
    ) -> dict:
        old_id = str(action.get("target_id") or "").strip().lstrip("#")
        snapshot = self.store.scan()
        old = snapshot.nodes.get(old_id)
        if old is None:
            return self._reject(
                db, action_type="node_supersede", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"目标节点不存在：{old_id}",
            )
        project_scope = self.store.scope_for_project(project_dir) if project_dir else None
        if not _scope_allowed(str(old.get("scope") or "global"), default_scopes(project_scope)):
            return self._reject(
                db, action_type="node_supersede", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id,
                reason=f"目标节点不在当前可修改范围（{old.get('scope')}）：{old_id}",
            )
        if old.get("status") not in ("active", "stale"):
            return self._reject(
                db, action_type="node_supersede", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"目标状态不允许替代：{old.get('status')}",
            )
        node_type = str(action.get("node_type") or old.get("type") or "fact")
        if node_type not in ("fact", "preference", "experience"):
            node_type = str(old.get("type") or "fact")
        scope = self.resolve_scope(
            action.get("scope") or old.get("scope"), action.get("scope_note") or old.get("scope_note"),
            project_dir=project_dir,
        )
        refs = self._context_refs(conversation_id=conversation_id, message_id=message_id, record_id=record_id)
        event_map = self._event_map(db, event_ids)
        supports = self._success_event_ids(event_ids, event_map)
        new_node, errs = self._build_entry_node(
            {**action, "node_type": node_type},
            node_type=node_type, scope=scope, refs=refs,
            origin=self._origin(user_trigger), event_supports=supports,
            extra_links={"supersedes": [old_id]},
        )
        if errs:
            return self._reject(
                db, action_type="node_supersede", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="；".join(errs),
            )
        counts = evidence_counts(supports, [], event_map)
        protected = is_protected_content(new_node.get("title") + "\n" + new_node.get("content") + "\n" + new_node.get("context"))
        confirmed = bool(user_confirmed) or is_user_confirmed_trigger(user_trigger, rating)
        status = decide_file_status(
            node_type=node_type, provenance="self", confidence=new_node["confidence"],
            auto_save=(True if force_apply else self._auto_save()),
            protected=protected and not force_apply,
            supports_independent=counts["supports_independent"],
            user_confirmed=confirmed, trigger=user_trigger, rating=rating,
        )
        if status != "active" and not force_apply:
            return self._insert_proposed(
                db, action_type="node_supersede",
                payload={"old_id": old_id, "node": new_node},
                target_id=new_node["id"], trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=reason or "证据不足/低置信，待确认",
            )
        # P0-8：两步文件写（旧节点 superseded + 新节点）中途失败 → 回滚；回滚失败留 partial 可撤销
        def _write_supersede():
            snaps: list[dict] = []
            try:
                _old_written, snap_old, _ = self.store.replace_node(
                    old_id,
                    {"status": "superseded", "links": {**(old.get("links") or {}), "superseded_by": new_node["id"]}},
                )
                snaps.append(snap_old)
                written_new, snap_new = self.store.add_node(new_node)
                snaps.append(snap_new)
            except Exception as exc:
                leftover = self._rollback_snaps(snaps)
                if leftover is not None:
                    try:
                        setattr(exc, "cognition_partial_snapshot", leftover)
                    except Exception:  # noqa: BLE001
                        pass
                raise
            combined = {
                "files": list(snap_old.get("files") or []) + list(snap_new.get("files") or []),
                "node_ids": [old_id, new_node["id"]],
                "old_id": old_id,
                "new_id": new_node["id"],
            }
            return {"old_id": old_id, "node": written_new}, combined, new_node["id"]

        return self._run_applied(
            db, action_type="node_supersede",
            payload={"old_id": old_id, "node": new_node},
            target_id=new_node["id"], trigger=trigger, record_id=record_id,
            conversation_id=conversation_id, reason=reason, writer=_write_supersede,
        )

    def _action_node_confirm(
        self, action, *, db, trigger, record_id, conversation_id, force_apply, reason,
        project_dir=None,
    ) -> dict:
        target = str(action.get("target_id") or action.get("principle_id") or "").strip().lstrip("#")
        snapshot = self.store.scan()
        existing = snapshot.nodes.get(target)
        if existing is None:
            return self._reject(
                db, action_type="node_confirm", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"目标节点不存在：{target}",
            )
        if existing.get("status") not in ("active", "stale"):
            return self._reject(
                db, action_type="node_confirm", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"目标状态不允许确认：{existing.get('status')}",
            )
        project_scope = self.store.scope_for_project(project_dir) if project_dir else None
        if not _scope_allowed(
            str(existing.get("scope") or "global"), default_scopes(project_scope)
        ):
            return self._reject(
                db, action_type="node_confirm", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id,
                reason=f"目标节点不在当前作用域范围：{existing.get('scope')}",
            )
        ntype = str(existing.get("type") or "fact")
        changes = {
            "status": "active",
            "verified": today_str(),
            "review_after": next_review_after(_review_days_for(self.settings, ntype)),
            "stale_reason": "",
        }
        # P0-7：verified_in 只能由用户在 UI 确认/应用（apply_proposed_action 或
        # /cognition/nodes/{id}/confirm）写入；模型输出的 validated_in_current_scope /
        # scope 一律不接受，避免模型自称「已验证」。
        def _write_confirm():
            w, snap, _old = self.store.replace_node(target, changes)
            return w, snap, target

        return self._run_applied(
            db, action_type="node_confirm", payload=dict(changes), target_id=target,
            trigger=trigger, record_id=record_id,
            conversation_id=conversation_id, reason=reason, writer=_write_confirm,
        )

    def _action_method_add(
        self, action, *, db, trigger, record_id, conversation_id, message_id,
        user_trigger, rating, event_ids, force_apply, user_confirmed, user_accepted,
        project_dir, reason, source_skill_enabled,
    ) -> dict:
        title = " ".join(str(action.get("title") or "").split())[:80]
        content = str(action.get("content") or "").strip()
        if not title or not content:
            return self._reject(
                db, action_type="method_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="method_add 需要 title 与 content",
            )
        if len(content) > CONTENT_LIMITS["method"]:
            return self._reject(
                db, action_type="method_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"原则正文超过上限 {CONTENT_LIMITS['method']} 字",
            )
        sources_raw = list(action.get("sources") or [])
        links_in = action.get("links") or {}
        for sid in links_in.get("sources") or []:
            if sid not in sources_raw:
                sources_raw.append(sid)
        snapshot = self.store.scan()
        sources = [str(s).strip() for s in sources_raw if str(s).strip() in snapshot.nodes or str(s).startswith("skill:")]
        missing = [str(s) for s in sources_raw if str(s).strip() not in snapshot.nodes and not str(s).startswith("skill:")]
        if missing:
            return self._reject(
                db, action_type="method_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"来源节点不存在：{', '.join(missing[:4])}",
            )
        provenance = self._provenance_for_sources(sources, snapshot)
        external_only = self._external_only(sources, snapshot)
        enabled_keys = self._enabled_keys(db)
        skill_enabled = source_skill_enabled
        if skill_enabled is None:
            skill_enabled = self._self_skill_enabled(sources, snapshot, enabled_keys)
        scope = self.resolve_scope(action.get("scope"), action.get("scope_note"), project_dir=project_dir)
        scope_note = str(action.get("scope_note") or "").strip()[:200]
        if scope == "project:unspecified" and not scope_note:
            scope_note = "待确认项目范围"
        context = str(action.get("context") or "").strip()[:300] or brief_text(title, 180)
        refs = self._context_refs(conversation_id=conversation_id, message_id=message_id, record_id=record_id)
        event_map = self._event_map(db, event_ids)
        supports = self._success_event_ids(event_ids, event_map)
        counts = evidence_counts(supports, [], event_map)
        confidence = _as_float(action.get("confidence"), 0.7)
        protected = is_protected_content(title + "\n" + content + "\n" + context)
        confirmed = bool(user_confirmed) or is_user_confirmed_trigger(user_trigger, rating)
        # P0-7：模型动作里的 verified_in 不可信（不接收）；外部原则的 verified_in 只能
        # 由用户 apply（apply_proposed_action）或 UI confirm 写入并绑定节点自身 scope
        verified_in: list = []
        status = decide_file_status(
            node_type="method",
            provenance=provenance,
            confidence=confidence,
            auto_save=(True if force_apply else self._auto_save()),
            protected=protected and not force_apply,
            supports_independent=counts["supports_independent"],
            user_confirmed=confirmed,
            external_only=external_only,
            verified_in=verified_in,
            user_accepted=bool(user_accepted),
            self_skill_enabled=skill_enabled,
            trigger=user_trigger,
            rating=rating,
        )
        node = normalize_node(
            {
                "id": make_node_id("method"),
                "type": "method",
                "title": title,
                "content": content,
                "scope": scope,
                "scope_note": scope_note,
                "status": "active",
                "confidence": confidence,
                "provenance": provenance,
                "origin": self._origin(user_trigger) if provenance != "external" else (
                    str(action.get("origin") or "digest")
                ),
                "level": "principle",
                "context": context,
                "when_to_use": str(action.get("when_to_use") or "").strip()[:120] or brief_text(context, 60),
                "not_applicable": str(action.get("not_applicable") or "").strip()[:200],
                "source_refs": list(dict.fromkeys(refs)),
                "created": today_str(),
                "verified": today_str() if status == "active" else "",
                "review_after": next_review_after(_review_days_for(self.settings, "method")),
                "links": {"sources": sources},
                "evidence": {"supports": supports},
                "verified_in": verified_in,
                "validation": "unverified" if external_only else "",
            }
        )
        payload = {"node": node, "sources": sources}
        if status != "active" and not force_apply:
            return self._insert_proposed(
                db, action_type="method_add", payload=payload, target_id=node["id"],
                trigger=trigger, record_id=record_id, conversation_id=conversation_id,
                reason=reason or ("仅外部来源/证据不足，待确认"),
            )
        node["status"] = "active"
        if node.get("verified") == "":
            node["verified"] = today_str()
        # add_principle 内部多文件写失败会回滚，回滚失败时异常携带 partial 快照
        def _write_method_add():
            w, snap = self.store.add_principle(node, sources)
            return {"node": w, "sources": sources}, snap, w["id"]

        return self._run_applied(
            db, action_type="method_add", payload={"node": node, "sources": sources},
            target_id=node["id"], trigger=trigger,
            record_id=record_id, conversation_id=conversation_id, reason=reason,
            writer=_write_method_add,
        )

    def _action_method_link(
        self, action, *, db, trigger, record_id, conversation_id, reason,
        project_dir=None,
    ) -> dict:
        principle_id = str(action.get("principle_id") or action.get("target_id") or "").strip().lstrip("#")
        sources = action.get("sources") or []
        source_id = str(action.get("source_id") or (sources[0] if sources else "") or "").strip().lstrip("#")
        snapshot = self.store.scan()
        principle = snapshot.nodes.get(principle_id)
        source = snapshot.nodes.get(source_id)
        if principle is None or principle.get("type") != "method":
            return self._reject(
                db, action_type="method_link", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"原则不存在：{principle_id}",
            )
        if source is None:
            return self._reject(
                db, action_type="method_link", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"来源节点不存在：{source_id}",
            )
        if principle.get("status") not in ("active", "stale") or source.get("status") not in ("active", "stale"):
            return self._reject(
                db, action_type="method_link", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="原则或来源状态不允许链接（需 active/stale）",
            )
        project_scope = self.store.scope_for_project(project_dir) if project_dir else None
        allowed = default_scopes(project_scope)
        if not _scope_allowed(str(principle.get("scope") or "global"), allowed) or not _scope_allowed(
            str(source.get("scope") or "global"), allowed
        ):
            return self._reject(
                db, action_type="method_link", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="原则或来源不在当前作用域范围",
            )
        def _write_method_link():
            w, snap = self.store.link_principle_sources(principle_id, source_id, add=True)
            return {"principle_id": principle_id, "source_id": source_id}, snap, principle_id

        return self._run_applied(
            db, action_type="method_link",
            payload={"principle_id": principle_id, "source_id": source_id},
            target_id=principle_id, trigger=trigger,
            record_id=record_id, conversation_id=conversation_id, reason=reason,
            writer=_write_method_link,
        )

    def _prefs_sets(self, db):
        try:
            from ..skills import load_prefs

            prefs = load_prefs(db) if db is not None else {}
            return set(prefs.get("enabled") or []), set(prefs.get("hidden") or [])
        except Exception:  # noqa: BLE001
            return set(), set()

    def _save_prefs_sets(self, db, enabled: set[str], hidden: set[str]) -> None:
        if db is None:
            return
        from ..skills import save_prefs

        save_prefs(db, enabled=sorted(enabled), hidden=sorted(hidden))

    def _action_skill(
        self, action, *, action_type, db, trigger, record_id, conversation_id,
        force_apply, user_confirmed, project_dir, reason,
        user_trigger=None, rating=None,
    ) -> dict:
        name = clean_skill_name(action.get("name") or action.get("target_id") or "")
        description = str(action.get("description") or "").strip()
        content = str(action.get("content") or "").strip()
        category = str(action.get("category") or "other").strip() or "other"
        scope = self.resolve_scope(action.get("scope") or "global", action.get("scope_note"), project_dir=project_dir)
        if not name or not description or not content:
            return self._reject(
                db, action_type=action_type, trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="技能动作需要 name/description/content",
            )
        if action_type == "skill_update":
            snapshot = self.store.scan()
            scan_try = None
            try:
                from ..skills import scan_skills

                for sk in scan_skills():
                    if clean_skill_name(sk.get("name") or "") == name:
                        scan_try = sk
                        break
            except Exception:
                scan_try = None
            if scan_try is not None:
                primary = str(scan_try.get("primary_source") or scan_try.get("source") or "")
                if primary != "agent":
                    return self._reject(
                        db, action_type=action_type, trigger=trigger, record_id=record_id,
                        conversation_id=conversation_id,
                        reason=f"仅允许更新自创技能（{name} 来源：{primary}）",
                    )
            del snapshot
        auto_save = True if force_apply else self._auto_save()
        auto_enable = bool(effective_or(self.settings, "learning_auto_enable_skills", False))
        # P0-B：技能是可执行指令——自动启用只认「正向用户来源」且内容过防护；
        # manual/review/👎 反馈产出的技能只落草稿；project scope 永不自动启用。
        positive_source = (
            (str(user_trigger or "") == "feedback" and rating is not None and int(rating) == 1)
            or (
                str(user_trigger or "") == "feedback_answer"
                and (rating is None or int(rating) != -1)
            )
        )
        suspicious = (
            is_protected_content(description + "\n" + content)
            or is_instructional_content(description + "\n" + content)
        )
        wants_enable = (
            auto_enable
            and positive_source
            and not suspicious
            and scope not in ("project:unspecified",)
            and not scope.startswith("project:")
        )
        if (not auto_save or suspicious) and not force_apply:
            return self._insert_proposed(
                db, action_type=action_type,
                payload={
                    "name": name, "description": description, "content": content,
                    "category": category, "scope": scope, "enable": wants_enable,
                },
                target_id=name, trigger=trigger, record_id=record_id,
                conversation_id=conversation_id,
                reason=reason or (
                    "内容含防护/指令性文本，待确认" if suspicious else "自动保存关闭，待确认"
                ),
            )
        def _write_skill():
            info = write_agent_skill(
                self.settings,
                name=name,
                description=description,
                content=content,
                category=category,
                enable=False,
                when_to_use=str(action.get("when_to_use") or ""),
            )
            enabled, hidden = self._prefs_sets(db)
            enabled_before = bool(info.get("enabled_before"))
            enabled_now = enabled_before
            if wants_enable and name not in hidden:
                if name not in enabled:
                    enabled.add(name)
                    enabled_now = True
                try:
                    self._save_prefs_sets(db, enabled, hidden)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("自动启用技能失败：%s", exc)
            snapshot = {
                "skill": info,
                "enabled_before": enabled_before,
                "enabled_now": enabled_now,
                "hidden": sorted(hidden),
                "scope": scope,
                "files": [],
            }
            payload_after = {
                "name": name, "category": info.get("category"), "scope": scope,
                "enabled": enabled_now, "sha256": info.get("sha256"),
            }
            return payload_after, snapshot, name

        return self._run_applied(
            db, action_type=action_type,
            payload={"name": name, "category": category, "scope": scope, "enable": wants_enable},
            target_id=name, trigger=trigger,
            record_id=record_id, conversation_id=conversation_id, reason=reason,
            writer=_write_skill,
        )

    def _action_note_add(
        self, action, *, db, trigger, record_id, conversation_id, message_id,
        user_trigger, rating, event_ids, force_apply, user_confirmed, project_dir,
        reason,
    ) -> dict:
        title = " ".join(str(action.get("title") or "").split())[:80]
        content = str(action.get("content") or "").strip()
        if not title or not content:
            return self._reject(
                db, action_type="note_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="note_add 需要 title 与 content",
            )
        if len(content) > CONTENT_LIMITS["note"]:
            return self._reject(
                db, action_type="note_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason=f"笔记正文超过上限 {CONTENT_LIMITS['note']} 字",
            )
        refs = [str(s) for s in (action.get("source_refs") or []) if str(s).strip()]
        if not refs:
            refs = self._context_refs(conversation_id=conversation_id, message_id=message_id, record_id=record_id)
        if not refs:
            return self._reject(
                db, action_type="note_add", trigger=trigger, record_id=record_id,
                conversation_id=conversation_id, reason="note_add 必须带 source_refs",
            )
        scope = self.resolve_scope(action.get("scope"), action.get("scope_note"), project_dir=project_dir)
        node = normalize_node(
            {
                "id": make_node_id("note"),
                "type": "note",
                "title": title,
                "content": content,
                "scope": scope,
                "scope_note": str(action.get("scope_note") or "").strip()[:200],
                "status": "active",
                "confidence": _as_float(action.get("confidence"), 0.7),
                "provenance": "self",
                "origin": self._origin(user_trigger),
                "level": "entry",
                "context": str(action.get("context") or "").strip()[:300],
                "when_to_use": str(action.get("when_to_use") or "").strip()[:120],
                "source_refs": refs,
                "created": today_str(),
                "verified": today_str(),
                "review_after": next_review_after(_review_days_for(self.settings, "note")),
                "links": action.get("links") or {},
            }
        )
        auto_save = True if force_apply else bool(effective_or(self.settings, "learning_auto_save_knowledge", False))
        protected = is_protected_content(title + "\n" + content)
        confirmed = bool(user_confirmed) or is_user_confirmed_trigger(user_trigger, rating)
        status = decide_file_status(
            node_type="note", provenance="self", confidence=node["confidence"],
            auto_save=auto_save, protected=protected and not force_apply,
            user_confirmed=confirmed, trigger=user_trigger, rating=rating,
        )
        if status != "active" and not force_apply:
            return self._insert_proposed(
                db, action_type="note_add", payload=node, target_id=node["id"],
                trigger=trigger, record_id=record_id, conversation_id=conversation_id,
                reason=reason or "笔记默认待确认（learning_auto_save_knowledge=false）",
            )
        node["status"] = "active"

        def _write_note_add():
            w, snap = self.store.add_node(node)
            return w, snap, w["id"]

        return self._run_applied(
            db, action_type="note_add", payload=node, target_id=node["id"],
            trigger=trigger, record_id=record_id,
            conversation_id=conversation_id, reason=reason, writer=_write_note_add,
        )

    # ---------------- proposed 应用 / 撤销 ----------------

    def _resolve_unspecified_scope(
        self, scope: str | None, *, db, conversation_id, scope_override: str | None = None
    ) -> str:
        """P1-5：project:unspecified 的 proposed 动作在用户 apply 时转成可见 scope。

        优先级：显式 scope_override > 会话项目（register_project）> global。
        """
        raw = str(scope or "global")
        if raw != "project:unspecified":
            return raw
        project_dir = None
        if conversation_id and db is not None:
            try:
                from ..db.models import Conversation

                conv = db.get(Conversation, int(conversation_id))
                project_dir = str(getattr(conv, "project_dir", "") or "") or None
            except Exception:  # noqa: BLE001
                project_dir = None
        raw_override = str(scope_override or "").strip()
        if raw_override:
            resolved = self.resolve_scope(raw_override, None, project_dir=project_dir)
        elif project_dir:
            resolved = self.resolve_scope("project", None, project_dir=project_dir)
        else:
            resolved = "global"
        return resolved if resolved != "project:unspecified" else "global"

    def _persist_applying_meta(self, db, action, payload: dict, meta: dict) -> None:
        if not meta:
            return
        payload.update(meta)
        try:
            lrepo.update_action(db, action.id, payload_after=payload)
            db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.debug("持久化 applying 预期 hash 失败（忽略）：%s", exc)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass

    def apply_proposed_action(self, db, action, *, scope_override: str | None = None) -> dict:
        """用户点击应用：把 proposed 动作落地（幂等：已 applied 直接返回）。"""
        if action.status == "applied":
            return lrepo.action_to_dict(action)
        if action.status != "proposed":
            raise CognitionConflict(f"动作状态 {action.status} 不可应用（仅 proposed 可 apply）")
        payload = _json_load(action.payload_after, {}) or {}
        atype = action.action_type
        now = datetime.now()
        store = self.store
        snapshot = None
        target_id = action.target_id
        # P1-9：文件写入前先持久化 applying（进程被杀后启动恢复按现状对账）
        action.status = "applying"
        action.error = None
        db.flush()
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            pass
        try:
            if atype in ("node_add", "note_add"):
                node = normalize_node({**payload, "status": "active"})
                node["scope"] = self._resolve_unspecified_scope(
                    node.get("scope"), db=db, conversation_id=action.conversation_id,
                    scope_override=scope_override,
                )
                errs = store.validate_node(node)
                if errs:
                    raise CognitionError("；".join(errs))
                target_id = target_id or node.get("id")
                self._persist_applying_meta(
                    db, action, payload,
                    self._applying_expectation(atype, node, target_id),
                )
                written, snapshot = store.add_node(node)
                target_id = written["id"]
            elif atype == "node_update":
                node = normalize_node({**payload, "status": "active"})
                changes = {
                    k: node.get(k)
                    for k in ("title", "content", "context", "not_applicable", "when_to_use", "scope", "scope_note", "links", "evidence")
                }
                if str(changes.get("scope") or "") == "project:unspecified":
                    changes["scope"] = self._resolve_unspecified_scope(
                        changes.get("scope"), db=db, conversation_id=action.conversation_id,
                        scope_override=scope_override,
                    )
                expected_block_hash = payload.get("_expected_block_hash") or None
                target_id = action.target_id or node["id"]
                self._persist_applying_meta(
                    db, action, payload,
                    self._applying_expectation("node_update", {"_update": changes}, target_id),
                )
                written, snapshot, _old = store.replace_node(
                    target_id,
                    changes,
                    expected_block_hash=expected_block_hash,
                )
            elif atype == "node_supersede":
                old_id = str(payload.get("old_id") or "").strip()
                node = normalize_node({**payload.get("node", {}), "status": "active"})
                node["scope"] = self._resolve_unspecified_scope(
                    node.get("scope"), db=db, conversation_id=action.conversation_id,
                    scope_override=scope_override,
                )
                old = store.node_by_id(old_id)
                if old is None:
                    raise CognitionNotFound(f"旧节点不存在：{old_id}")
                self._persist_applying_meta(
                    db, action, payload,
                    self._applying_expectation("node_supersede", {"node": node}, node["id"]),
                )
                snaps: list[dict] = []
                try:
                    _w, snap_old, _ = store.replace_node(
                        old_id, {"status": "superseded", "links": {**(old.get("links") or {}), "superseded_by": node["id"]}}
                    )
                    snaps.append(snap_old)
                    written, snap_new = store.add_node(node)
                    snaps.append(snap_new)
                except Exception as exc:
                    leftover = self._rollback_snaps(snaps)
                    if leftover is not None:
                        try:
                            setattr(exc, "cognition_partial_snapshot", leftover)
                        except Exception:  # noqa: BLE001
                            pass
                    raise
                snapshot = {"files": list(snap_old["files"]) + list(snap_new["files"]), "old_id": old_id, "new_id": node["id"]}
                target_id = node["id"]
            elif atype == "node_confirm":
                existing = store.node_by_id(action.target_id)
                ntype = str((existing or {}).get("type") or "fact")
                changes = {
                    "status": "active",
                    "verified": today_str(),
                    "review_after": next_review_after(_review_days_for(self.settings, ntype)),
                    "stale_reason": "",
                }
                # P0-7：用户 apply 视为当前 scope 验证有效（仅外部/混合来源追加 verified_in）
                if existing is not None and _has_external_provenance(existing, store.scan()):
                    scope = str(existing.get("scope") or "global")
                    changes["verified_in"] = _ensure_verified_in(existing, scope)
                self._persist_applying_meta(
                    db, action, payload,
                    self._applying_expectation("node_confirm", changes, action.target_id),
                )
                written, snapshot, _old = store.replace_node(action.target_id, changes)
                target_id = action.target_id
            elif atype == "method_add":
                node = normalize_node({**payload.get("node", {}), "status": "active", "verified": today_str()})
                node["scope"] = self._resolve_unspecified_scope(
                    node.get("scope"), db=db, conversation_id=action.conversation_id,
                    scope_override=scope_override,
                )
                node["review_after"] = next_review_after(_review_days_for(self.settings, "method"))
                sources = list(payload.get("sources") or [])
                if str(node.get("provenance") or "self") == "external":
                    # 用户 apply 外部原则 = 在其声明 scope 内接受并验证有效
                    node["verified_in"] = _ensure_verified_in(node, str(node.get("scope") or "global"))
                self._persist_applying_meta(
                    db, action, payload,
                    self._applying_expectation("method_add", {"node": node, "sources": sources}, node["id"]),
                )
                written, snapshot = store.add_principle(node, sources)
                target_id = written["id"]
            elif atype == "method_link":
                written, snapshot = store.link_principle_sources(
                    payload.get("principle_id") or action.target_id,
                    payload.get("source_id"),
                    add=True,
                )
            elif atype in ("skill_create", "skill_update"):
                info = write_agent_skill(
                    self.settings,
                    name=payload.get("name") or action.target_id,
                    description=payload.get("description") or "",
                    content=payload.get("content") or "",
                    category=payload.get("category") or "other",
                    enable=False,
                    when_to_use=payload.get("when_to_use") or "",
                )
                enabled, hidden = self._prefs_sets(db)
                enabled_before = bool(info.get("enabled_before"))
                enabled_now = enabled_before
                if payload.get("enable") and info["name"] not in hidden:
                    enabled.add(info["name"])
                    enabled_now = True
                    self._save_prefs_sets(db, enabled, hidden)
                snapshot = {
                    "skill": info, "enabled_before": enabled_before, "enabled_now": enabled_now,
                    "hidden": sorted(hidden), "files": [],
                }
                target_id = info["name"]
            else:
                raise CognitionError(f"未知动作类型：{atype}")
            action.status = "applied"
            action.applied_at = now
            action.before_snapshot = json.dumps(snapshot or {}, ensure_ascii=False, sort_keys=True)
            action.target_id = target_id
            action.error = None
            db.flush()
        except (CognitionConflict, CognitionError, CognitionNotFound, SkillCollisionError, ValueError) as exc:
            partial = getattr(exc, "cognition_partial_snapshot", None)
            if isinstance(partial, dict) and partial.get("files"):
                # P0-8：多文件写失败且回滚未完全成功 → 落 partial + 快照（用户可在前端撤销）
                action.status = "partial"
                action.before_snapshot = json.dumps(partial, ensure_ascii=False, sort_keys=True)
                action.error = str(exc)[:500]
                db.flush()
                return lrepo.action_to_dict(action)
            # 失败：回到 proposed 可重试（保持已提交状态一致，避免停在 applying）
            action.status = "proposed"
            action.error = str(exc)[:500]
            db.flush()
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                pass
            raise
        return lrepo.action_to_dict(action)

    def revert_action(self, db, action) -> dict:
        """撤销 applied/partial 动作（二次撤销/冲突 409；按 before_snapshot hash 校验）。"""
        if action.status == "reverted":
            raise CognitionConflict("动作已撤销（二次撤销 409）")
        if action.status == "proposed":
            # proposed 取消：置 cancelled（不触碰文件）
            action.status = "cancelled"
            action.reverted_at = datetime.now()
            db.flush()
            return lrepo.action_to_dict(action)
        if action.status not in ("applied", "partial"):
            raise CognitionConflict(f"动作状态 {action.status} 不可撤销")
        if not action_within_revert_window(action):
            raise CognitionConflict(
                f"已超过撤销窗口（{ACTION_REVERT_WINDOW_DAYS} 天），不可撤销"
            )
        snapshot = _json_load(action.before_snapshot, {}) or {}
        skill_info = snapshot.get("skill")
        if skill_info:
            restore_agent_skill_backup(skill_info)
            name = str(skill_info.get("name") or "")
            enabled, hidden = self._prefs_sets(db)
            enabled_before = bool(snapshot.get("enabled_before"))
            if name:
                if enabled_before:
                    if name not in hidden:
                        enabled.add(name)
                else:
                    enabled.discard(name)
                self._save_prefs_sets(db, enabled, hidden)
        files = snapshot.get("files") or []
        if files:
            self.store.revert_snapshot(snapshot)
        if not files and not skill_info:
            raise CognitionError("动作没有可撤销快照")
        action.status = "reverted"
        action.reverted_at = datetime.now()
        action.error = None
        db.flush()
        return lrepo.action_to_dict(action)


# ---------------- 启动恢复（P1-9） ----------------


def recover_applying_actions(store, db, *, now: datetime | None = None) -> dict:
    """启动恢复：上次进程在文件写入中途被杀遗留的 applying 动作 → 按文件现状对账。

    - 能确认写入已生效 → ``applied``（无 before_snapshot，不可撤销）；
    - 确认未写入 → ``failed(interrupted_before_write)``；
    - 多文件只写了一部分 → ``partial(recovered_partial_write)``（留审计）。
    调用方负责 commit。
    """
    from sqlalchemy import select

    from ..db.models import LearningAction

    now = now or datetime.now()
    rows = list(
        db.execute(select(LearningAction).where(LearningAction.status == "applying")).scalars()
    )
    recovered = {"applied": 0, "failed": 0, "partial": 0, "total": len(rows)}
    if not rows:
        return recovered
    try:
        nodes = dict(store.scan(force=True).nodes)
    except Exception:  # noqa: BLE001
        nodes = {}
    skills_names: set[str] | None = None

    def _hash_verdict(node: dict | None, payload: dict) -> bool | None:
        """P2-5：有预期 hash 时返回是否匹配；无预期 hash（旧数据）返回 None 走启发式。"""
        expected = str(payload.get("_expected_after_hash") or "")
        if not expected:
            return None
        if node is None:
            return False
        try:
            if _current_node_hash(node) != expected:
                return False
            target_path = str(payload.get("_target_path") or "")
            if target_path and str(node.get("_file") or "") != target_path:
                return False
            return True
        except Exception:  # noqa: BLE001
            return False

    for row in rows:
        payload = _json_load(row.payload_after, {}) or {}
        atype = str(row.action_type or "")
        verdict = "failed"
        try:
            if atype in ("node_add", "note_add"):
                nid = str(row.target_id or payload.get("id") or "")
                node = nodes.get(nid)
                by_hash = _hash_verdict(node, payload)
                if by_hash is not None:
                    verdict = "applied" if by_hash else "failed"
                elif (
                    node is not None
                    and str(node.get("content") or "") == str(payload.get("content") or "")
                    and str(node.get("title") or "") == str(payload.get("title") or "")
                ):
                    verdict = "applied"
            elif atype == "method_add":
                node_payload = payload.get("node") or {}
                nid = str(row.target_id or node_payload.get("id") or "")
                node = nodes.get(nid)
                by_hash = _hash_verdict(node, payload)
                if by_hash is not None:
                    if by_hash:
                        sources = [str(s) for s in (payload.get("sources") or [])]
                        linked = list((node.get("links") or {}).get("sources") or [])
                        missing = [
                            s for s in sources if s not in linked and not s.startswith("skill:")
                        ]
                        verdict = "partial" if missing else "applied"
                    else:
                        verdict = "failed"
                elif node is not None and str(node.get("content") or "") == str(
                    node_payload.get("content") or ""
                ):
                    sources = [str(s) for s in (payload.get("sources") or [])]
                    linked = list((node.get("links") or {}).get("sources") or [])
                    missing = [
                        s for s in sources if s not in linked and not s.startswith("skill:")
                    ]
                    verdict = "partial" if missing else "applied"
            elif atype == "node_update":
                nid = str(row.target_id or "")
                node = nodes.get(nid)
                by_hash = _hash_verdict(node, payload)
                if by_hash is not None:
                    verdict = "applied" if by_hash else "failed"
                elif node is not None:
                    update = payload.get("_update") if isinstance(payload.get("_update"), dict) else None
                    clean = {k: v for k, v in payload.items() if not str(k).startswith("_")}
                    cand = normalize_node({**clean, **(update or {})})
                    fields = (
                        list(update.keys())
                        if update
                        else [
                            "title",
                            "content",
                            "context",
                            "not_applicable",
                            "when_to_use",
                            "scope",
                            "scope_note",
                            "links",
                            "evidence",
                        ]
                    )
                    if fields and all(node.get(f) == cand.get(f) for f in fields if f in cand):
                        verdict = "applied"
            elif atype == "node_confirm":
                node = nodes.get(str(row.target_id or ""))
                by_hash = _hash_verdict(node, payload)
                if by_hash is not None:
                    verdict = "applied" if by_hash else "failed"
                elif (
                    node is not None
                    and payload.get("verified")
                    and node.get("verified") == payload.get("verified")
                    and node.get("status") == "active"
                ):
                    verdict = "applied"
            elif atype == "node_supersede":
                old_id = str(payload.get("old_id") or "")
                new_id = str((payload.get("node") or {}).get("id") or "")
                old = nodes.get(old_id)
                new = nodes.get(new_id)
                old_done = bool(old and old.get("status") == "superseded")
                by_hash = _hash_verdict(new, payload)
                if by_hash is not None:
                    if by_hash and old_done:
                        verdict = "applied"
                    elif by_hash or old_done:
                        verdict = "partial"
                    else:
                        verdict = "failed"
                elif old_done and new is not None:
                    verdict = "applied"
                elif old_done or new is not None:
                    verdict = "partial"
            elif atype == "method_link":
                principle_id = str(payload.get("principle_id") or row.target_id or "")
                source_id = str(payload.get("source_id") or "")
                principle = nodes.get(principle_id)
                source = nodes.get(source_id)
                in_sources = bool(
                    principle and source_id in ((principle.get("links") or {}).get("sources") or [])
                )
                back_link = bool(
                    source
                    and (
                        source.get("principle_id") == principle_id
                        or (source.get("links") or {}).get("principle_id") == principle_id
                    )
                )
                if in_sources and back_link:
                    verdict = "applied"
                elif in_sources or back_link:
                    verdict = "partial"
            elif atype in ("skill_create", "skill_update"):
                if skills_names is None:
                    try:
                        from ..skills import scan_skills

                        skills_names = {str(s.get("name") or "") for s in scan_skills(force=True)}
                    except Exception:  # noqa: BLE001
                        skills_names = set()
                target = str(row.target_id or payload.get("name") or "")
                if target and target in skills_names:
                    verdict = "applied"
        except Exception:  # noqa: BLE001 - 单条对账失败保持 failed
            verdict = "failed"
        row.status = verdict
        row.updated_at = now
        if verdict == "applied":
            row.applied_at = row.applied_at or now
            row.error = "recovered_applying"
        elif verdict == "partial":
            row.error = "recovered_partial_write"
        else:
            row.error = "interrupted_before_write"
        recovered[verdict] = recovered.get(verdict, 0) + 1
    try:
        db.flush()
    except Exception:  # noqa: BLE001
        pass
    return recovered

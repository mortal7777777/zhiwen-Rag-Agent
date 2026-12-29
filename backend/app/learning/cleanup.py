"""学习闭环清理：会话删除/回退/保留策略 + 认知节点到期/休眠维护。

口径（P1-11.5 / N14）：
- 删除会话：删该会话 records/state/practice_events/message_feedback，非 applied 动作删除，
  applied 动作保留并标 orphaned_at（record_id 置空），认知文件节点不动；
- rewind：删 boundary 及之后消息关联的 records/actions，applied 动作保留并标 orphaned_at，
  message_feedback 与 practice_events 同步清理，last_reviewed_message_id 回退到 boundary-1；
- 保留策略：learning_retention_days 到期清理 records/actions/practice_events，
  但保留仍可撤销的 applied 动作及其记录（目标 hash 仍等于 after_hash），
  且保留仍被节点 evidence（supports/contradicts）引用的 practice_events；
- 节点维护：active 到期复核（review_after < today）→ stale（按类型周期，0=不自动）；
  长期未应用（>90 天 0 次 applied）→ 标 dormant=True（L0 降权）。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, func, select, update

from .evidence import is_dormant

logger = logging.getLogger(__name__)

# P2-3：已落地动作的撤销窗口（天；0=不限）。保留策略与撤销接口共用同一口径，
# 超过窗口的 applied 动作不再无限期占着记录/动作表。
ACTION_REVERT_WINDOW_DAYS = 365


def action_within_revert_window(
    action, *, now: datetime | None = None,
    window_days: int = ACTION_REVERT_WINDOW_DAYS,
) -> bool:
    if not window_days or int(window_days) <= 0:
        return True
    created = getattr(action, "created_at", None)
    if created is None:
        return True
    ref = now or datetime.now()
    try:
        return created >= ref - timedelta(days=int(window_days))
    except TypeError:
        return True


def _loads(raw, default):
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def action_revertible(store, action) -> bool:
    """撤销判据：动作仍在撤销窗口内，且快照文件 hash 未变/技能备份仍存在。"""
    snap = _loads(action.before_snapshot, {}) or {}
    if snap.get("skill"):
        info = snap["skill"]
        if not isinstance(info, dict):
            return False
        backup_path = str(info.get("backup_path") or "").strip()
        if backup_path:
            return Path(backup_path).is_file()
        dir_path = str(info.get("dir_path") or "").strip()
        return bool(dir_path) and Path(dir_path).is_dir()
    files = snap.get("files") or []
    if not files:
        return False
    try:
        return not store.check_snapshot_revertible(snap)
    except Exception:  # noqa: BLE001
        return False


def _event_ref_in(item, ids: set[int]) -> bool:
    try:
        return int(item) in ids
    except (TypeError, ValueError):
        return False


def _prune_evidence_refs(store, removed_event_ids: set[int]) -> tuple[int, int]:
    """P2-4：从节点 evidence.supports/contradicts 移除已删实践事件引用。

    被挑战(stale_reason=challenged)且不再有 contradict 的节点自动恢复 active。
    返回 (修剪节点数, 恢复节点数)。
    """
    if not removed_event_ids:
        return 0, 0
    try:
        snapshot = store.scan(force=True)
    except Exception as exc:  # noqa: BLE001
        logger.debug("清理证据引用扫描失败：%s", exc)
        return 0, 0
    pruned = 0
    recovered = 0
    for node in list((snapshot.nodes or {}).values()):
        nid = node.get("id")
        if not nid:
            continue
        ev = node.get("evidence")
        if not isinstance(ev, dict):
            continue
        changed = False
        new_ev = dict(ev)
        for key in ("supports", "contradicts"):
            items = list(ev.get(key) or [])
            kept = [x for x in items if not _event_ref_in(x, removed_event_ids)]
            if len(kept) != len(items):
                changed = True
                if kept:
                    new_ev[key] = kept
                else:
                    new_ev.pop(key, None)
        if not changed:
            continue
        changes: dict = {"evidence": new_ev}
        if (
            node.get("status") == "stale"
            and str(node.get("stale_reason") or "") == "challenged"
            and not (new_ev.get("contradicts") or [])
        ):
            changes["status"] = "active"
            changes["stale_reason"] = ""
            recovered += 1
        try:
            store.replace_node(str(nid), changes, rebuild=False)
            pruned += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("修剪节点 %s 证据引用失败：%s", nid, exc)
    if pruned:
        try:
            store.rebuild_index()
        except Exception as exc:  # noqa: BLE001
            logger.debug("证据修剪后重建索引失败：%s", exc)
    return pruned, recovered


def cleanup_conversation_learning(
    db, conversation_id: int, *, now: datetime | None = None, store=None
) -> dict:
    """会话删除附属清理（不改认知文件节点）。调用方负责 commit。"""
    from ..db.models import (
        ConversationLearningState,
        LearningAction,
        LearningRecord,
        MessageFeedback,
        PracticeEvent,
    )

    now = now or datetime.now()
    cid = int(conversation_id)
    rec_ids = [
        int(r)
        for r in db.execute(
            select(LearningRecord.id).where(LearningRecord.conversation_id == cid)
        ).scalars()
    ]
    from sqlalchemy import or_

    conds = [LearningAction.conversation_id == cid]
    if rec_ids:
        conds.append(LearningAction.record_id.in_(rec_ids))
    actions = list(db.execute(select(LearningAction).where(or_(*conds))).scalars())
    kept = 0
    deleted_actions = 0
    for action in actions:
        if action.status in ("applied", "partial"):
            action.orphaned_at = now
            action.record_id = None
            kept += 1
        else:
            db.delete(action)
            deleted_actions += 1
    deleted_records = 0
    if rec_ids:
        res = db.execute(delete(LearningRecord).where(LearningRecord.conversation_id == cid))
        deleted_records = int(res.rowcount or 0)
    db.execute(delete(ConversationLearningState).where(ConversationLearningState.conversation_id == cid))
    pe_ids = [
        int(x)
        for x in db.execute(
            select(PracticeEvent.id).where(PracticeEvent.conversation_id == cid)
        ).scalars()
    ]
    res_pe = db.execute(delete(PracticeEvent).where(PracticeEvent.conversation_id == cid))
    res_fb = db.execute(delete(MessageFeedback).where(MessageFeedback.conversation_id == cid))
    db.flush()
    pruned_nodes, recovered_nodes = _prune_evidence_refs(store, set(pe_ids)) if store else (0, 0)
    return {
        "records_deleted": deleted_records,
        "actions_deleted": deleted_actions,
        "actions_orphaned": kept,
        "practice_events_deleted": int(res_pe.rowcount or 0),
        "feedback_deleted": int(res_fb.rowcount or 0),
        "evidence_pruned_nodes": pruned_nodes,
        "nodes_recovered": recovered_nodes,
    }


def cleanup_rewind_learning(
    db, conversation_id: int, boundary_message_id: int, *, now: datetime | None = None, store=None
) -> dict:
    """rewind 后清理 boundary 及之后消息的学习记录/反馈/实践事件。调用方负责 commit。"""
    from ..db.models import (
        AgentRun,
        ConversationLearningState,
        LearningAction,
        LearningRecord,
        Message,
        MessageFeedback,
        PracticeEvent,
    )

    now = now or datetime.now()
    cid = int(conversation_id)
    boundary = int(boundary_message_id)
    rec_rows = list(
        db.execute(
            select(LearningRecord).where(
                LearningRecord.conversation_id == cid,
                (LearningRecord.message_id >= boundary)
                | (
                    LearningRecord.message_id.is_(None)
                    & LearningRecord.status.in_(("pending", "running", "asked"))
                ),
            )
        ).scalars()
    )
    rec_ids = [int(r.id) for r in rec_rows]
    actions = (
        list(
            db.execute(
                select(LearningAction).where(LearningAction.record_id.in_(rec_ids))
            ).scalars()
        )
        if rec_ids
        else []
    )
    kept = 0
    deleted_actions = 0
    for action in actions:
        if action.status in ("applied", "partial"):
            action.orphaned_at = now
            action.record_id = None
            kept += 1
        else:
            db.delete(action)
            deleted_actions += 1
    deleted_records = 0
    if rec_ids:
        res = db.execute(delete(LearningRecord).where(LearningRecord.id.in_(rec_ids)))
        deleted_records = int(res.rowcount or 0)
    # 重置学习台账游标（不超过 boundary-1）
    state = db.get(ConversationLearningState, cid)
    if state is not None:
        cursor = int(state.last_reviewed_message_id or 0)
        if cursor >= boundary:
            state.last_reviewed_message_id = max(0, boundary - 1)
        state.updated_at = now
    # 消息反馈
    res_fb = db.execute(
        delete(MessageFeedback).where(
            MessageFeedback.conversation_id == cid,
            MessageFeedback.message_id >= boundary,
        )
    )
    # 实践事件：删除 boundary 及之后 run 的事件（或时间不早于 boundary 消息）
    boundary_msg = db.get(Message, boundary)
    boundary_ts = getattr(boundary_msg, "created_at", None) if boundary_msg is not None else None
    run_ids = [
        int(r)
        for r in db.execute(
            select(AgentRun.id).where(
                AgentRun.conversation_id == cid,
                AgentRun.message_id >= boundary,
            )
        ).scalars()
    ]
    conds = []
    if run_ids:
        conds.append(PracticeEvent.run_id.in_(run_ids))
    if boundary_ts is not None:
        conds.append(
            PracticeEvent.run_id.is_(None) & (PracticeEvent.ts >= boundary_ts)
        )
    pe_deleted = 0
    pe_ids: list[int] = []
    if conds:
        from sqlalchemy import or_

        pe_where = (PracticeEvent.conversation_id == cid, or_(*conds))
        pe_ids = [int(x) for x in db.execute(select(PracticeEvent.id).where(*pe_where)).scalars()]
        res_pe = db.execute(delete(PracticeEvent).where(*pe_where))
        pe_deleted = int(res_pe.rowcount or 0)
    db.flush()
    pruned_nodes, recovered_nodes = _prune_evidence_refs(store, set(pe_ids)) if store else (0, 0)
    return {
        "records_deleted": deleted_records,
        "actions_deleted": deleted_actions,
        "actions_orphaned": kept,
        "practice_events_deleted": pe_deleted,
        "feedback_deleted": int(res_fb.rowcount or 0),
        "evidence_pruned_nodes": pruned_nodes,
        "nodes_recovered": recovered_nodes,
    }


def apply_learning_maintenance(
    settings,
    store,
    db,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict:
    """学习认知维护：到期复核 + 休眠标记 + asked 过期 + 保留策略清理。"""
    from ..db.models import LearningAction, LearningRecord, PracticeEvent
    from ..runtime_config import effective_or

    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    result: dict = {
        "stale_marked": 0,
        "dormant_marked": 0,
        "expired_asked": 0,
        "expired_tool_records": 0,
        "records_cleaned": 0,
        "actions_cleaned": 0,
        "actions_kept_revertible": 0,
        "practice_events_cleaned": 0,
        "practice_events_kept_referenced": 0,
        "errors": [],
    }

    # 1) 节点到期复核 → stale；长期未应用 → dormant
    try:
        snapshot = store.scan(force=True)
        stale_limit_days = int(effective_or(settings, "learning_review_days", 180) or 0)
        pref_days = int(
            effective_or(settings, "learning_preference_review_days", 365) or 0
        )
        pending_changes: list[tuple[str, dict]] = []
        for node in list(snapshot.nodes.values()):
            nid = node.get("id")
            if not nid:
                continue
            status = node.get("status")
            changes: dict = {}
            if status == "active":
                review_after = str(node.get("review_after") or "")
                days_conf = pref_days if node.get("type") == "preference" else stale_limit_days
                if review_after and days_conf > 0 and review_after < today:
                    changes["status"] = "stale"
                    changes["stale_reason"] = "review_due"
            if (
                not node.get("dormant")
                and status == "active"
                and is_dormant(node, today=now.date())
            ):
                changes["dormant"] = True
            if not changes:
                continue
            if dry_run:
                if "status" in changes:
                    result["stale_marked"] += 1
                if changes.get("dormant"):
                    result["dormant_marked"] += 1
                continue
            pending_changes.append((nid, changes))
        # P2：批量写后统一重建一次派生索引（避免逐节点 rebuild_index）
        for nid, changes in pending_changes:
            try:
                store.replace_node(nid, changes, rebuild=False)
                if "status" in changes:
                    result["stale_marked"] += 1
                if changes.get("dormant"):
                    result["dormant_marked"] += 1
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"node {nid}: {exc}")
        if pending_changes:
            try:
                store.rebuild_index()
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"rebuild_index: {exc}")
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"nodes: {exc}")

    # 2) asked 超过 7 天未回答 → expired
    try:
        asked_cutoff = now - timedelta(days=7)
        asked_rows = list(
            db.execute(
                select(LearningRecord).where(
                    LearningRecord.status == "asked",
                    LearningRecord.updated_at < asked_cutoff,
                )
            ).scalars()
        )
        result["expired_asked"] = len(asked_rows)
        if not dry_run:
            for row in asked_rows:
                row.status = "expired"
                row.finished_at = now
                row.updated_at = now
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"asked: {exc}")

    # 2b) 超时仍未回填 message_id 的 tool 记录（run 报错/停止/进程被杀）→ cancelled
    try:
        from .repository import expire_unbound_tool_records

        if dry_run:
            from .repository import UNBOUND_TOOL_RECORD_TTL_HOURS

            cutoff = now - timedelta(hours=UNBOUND_TOOL_RECORD_TTL_HOURS)
            result["expired_tool_records"] = int(
                db.execute(
                    select(func.count())
                    .select_from(LearningRecord)
                    .where(
                        LearningRecord.trigger == "tool",
                        LearningRecord.status == "pending",
                        LearningRecord.message_id.is_(None),
                        LearningRecord.created_at < cutoff,
                    )
                ).scalar()
                or 0
            )
        else:
            result["expired_tool_records"] = expire_unbound_tool_records(db, now=now)
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"tool_records: {exc}")

    # 3) 保留策略：learning_retention_days（0=不清理）
    try:
        retention_days = int(effective_or(settings, "learning_retention_days", 180) or 0)
        result["retention_days"] = retention_days
        if retention_days > 0:
            cutoff = now - timedelta(days=retention_days)
            # P1-9：仍被节点 evidence.supports/contradicts 引用的旧事件保留，避免证据链断档
            referenced: set[int] = set()
            scan_failed = False
            try:
                snapshot = store.scan()
                for node in (snapshot.nodes or {}).values():
                    ev = node.get("evidence") or {}
                    for key in ("supports", "contradicts"):
                        for item in ev.get(key) or []:
                            try:
                                referenced.add(int(item))
                            except (TypeError, ValueError):
                                continue
            except Exception as exc:  # noqa: BLE001
                scan_failed = True
                result["errors"].append(f"retention events: {exc}")
            old_events = list(
                db.execute(
                    select(PracticeEvent).where(PracticeEvent.ts < cutoff)
                ).scalars()
            )
            if scan_failed:
                kept_events = old_events
                delete_ids: list[int] = []
            else:
                kept_events = [e for e in old_events if int(e.id) in referenced]
                delete_ids = [int(e.id) for e in old_events if int(e.id) not in referenced]
            result["practice_events_cleaned"] = len(delete_ids)
            result["practice_events_kept_referenced"] = len(kept_events)
            if not dry_run and delete_ids:
                for start in range(0, len(delete_ids), 500):
                    chunk = delete_ids[start : start + 500]
                    db.execute(delete(PracticeEvent).where(PracticeEvent.id.in_(chunk)))
            old_actions = list(
                db.execute(
                    select(LearningAction).where(LearningAction.created_at < cutoff)
                ).scalars()
            )
            kept_record_ids: set[int] = set()
            for action in old_actions:
                keep = False
                if action.status in ("applied", "partial"):
                    if action_within_revert_window(action, now=now) and action_revertible(store, action):
                        keep = True
                if keep:
                    result["actions_kept_revertible"] += 1
                    if action.record_id is not None:
                        kept_record_ids.add(int(action.record_id))
                else:
                    result["actions_cleaned"] += 1
                    if not dry_run:
                        db.delete(action)
            old_records = list(
                db.execute(
                    select(LearningRecord).where(LearningRecord.created_at < cutoff)
                ).scalars()
            )
            for rec in old_records:
                rid = int(rec.id)
                if rid in kept_record_ids:
                    continue
                if rec.status in ("pending", "running"):
                    continue
                # 记录本身较旧，但仍挂着可撤销的 applied 动作（可能动作晚于记录创建）→ 保留
                rec_applied = list(
                    db.execute(
                        select(LearningAction).where(
                            LearningAction.record_id == rid,
                            LearningAction.status == "applied",
                        )
                    ).scalars()
                )
                rec_revertible = [
                    a for a in rec_applied
                    if action_within_revert_window(a, now=now) and action_revertible(store, a)
                ]
                if rec_revertible:
                    result["actions_kept_revertible"] += len(rec_revertible)
                    continue
                result["records_cleaned"] += 1
                if not dry_run:
                    db.delete(rec)
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"retention: {exc}")

    # 4) 清理仍残留的已删消息反馈（孤儿 message_feedback）
    try:
        from ..db.models import Message, MessageFeedback

        if not dry_run:
            from sqlalchemy import exists

            sub = exists().where(Message.id == MessageFeedback.message_id)
            db.execute(delete(MessageFeedback).where(~sub))
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"feedback: {exc}")

    return result

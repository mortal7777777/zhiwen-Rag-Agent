"""反馈保存 + 学习记录同事务（P0-3 / N3）。

- ``MessageFeedback`` 行同事务 upsert（rating=0 删除行）；
- 同消息未完成记录（pending/running/asked）取消；
- 幂等键 ``sha1(f"{message_id}|{rating}|{normalized_reason}")``：
  pending/running → 返回现有；终态（含刚取消的）→ 复用同一行重置（epoch+1）
  并清空旧结果；唯一索引冲突用 nested savepoint 回滚后重查；
- ``rating``/``reason`` 同时落不可变列到 ``learning_records``（feedback 行被改/删
  后 worker 仍可还原）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db.models import AgentRun, LearningRecord, MessageFeedback
from ..runtime_config import effective_or
from . import repository as lrepo

logger = logging.getLogger(__name__)


def _learning_active(settings) -> bool:
    """总开关：cognition_enabled 与 learning_enabled 都开启才建/重置学习记录。"""
    if settings is None:
        try:
            from ..config import get_settings

            settings = get_settings()
        except Exception:  # noqa: BLE001
            return True
    try:
        return bool(effective_or(settings, "cognition_enabled", True)) and bool(
            effective_or(settings, "learning_enabled", True)
        )
    except Exception:  # noqa: BLE001
        return True


def normalize_reason(reason: str | None) -> str:
    """与 ``MessageFeedbackIn.reason`` 一致：strip + 截断 500。"""
    return str(reason or "").strip()[:500]


def feedback_idem_key(message_id: int, rating: int, reason: str | None) -> str:
    raw = f"{int(message_id)}|{int(rating)}|{normalize_reason(reason)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _upsert_feedback_row(
    db, *, conversation_id: int, message_id: int, rating: int, reason: str, run_id: int | None
) -> MessageFeedback:
    row = db.execute(
        select(MessageFeedback).where(MessageFeedback.message_id == int(message_id))
    ).scalar_one_or_none()
    now = datetime.now()
    if row is None:
        row = MessageFeedback(
            conversation_id=int(conversation_id),
            message_id=int(message_id),
            run_id=run_id,
            rating=int(rating),
            reason=reason or None,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        row.rating = int(rating)
        row.reason = reason or None
        row.updated_at = now
        if run_id is not None:
            row.run_id = run_id
    db.flush()
    return row


def _latest_record_for_message(db, message_id: int) -> LearningRecord | None:
    return db.execute(
        select(LearningRecord)
        .where(LearningRecord.message_id == int(message_id))
        .order_by(LearningRecord.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def set_message_feedback_with_learning(
    db,
    *,
    conversation_id: int,
    message_id: int,
    rating: int,
    reason: str | None = "",
    run_id: int | None = None,
    commit: bool = True,
    settings=None,
) -> dict:
    """同事务保存反馈 + 取消未完成记录 + 建/重置学习记录（N3）。

    学习闭环总开关（cognition_enabled/learning_enabled）关闭时仍保存反馈行，
    但不建/不重置学习记录、不唤醒 worker。
    """
    rating = int(rating)
    reason_norm = normalize_reason(reason)
    now = datetime.now()
    if rating == 0:
        row = db.execute(
            select(MessageFeedback).where(MessageFeedback.message_id == int(message_id))
        ).scalar_one_or_none()
        if row is not None:
            db.delete(row)
        cancelled = lrepo.cancel_unfinished_for_message(db, message_id)
        db.flush()
        latest = _latest_record_for_message(db, message_id)
        learning = _learning_brief(latest) if latest is not None else None
        if latest is not None and latest.status == "cancelled":
            learning["cancelled_now"] = bool(cancelled)
        if commit:
            db.commit()
        return {"feedback": None, "learning": learning, "cancelled": cancelled}

    feedback_row = _upsert_feedback_row(
        db,
        conversation_id=conversation_id,
        message_id=message_id,
        rating=rating,
        reason=reason_norm,
        run_id=run_id,
    )
    feedback_id = int(feedback_row.id)
    cancelled = lrepo.cancel_unfinished_for_message(db, message_id)
    if not _learning_active(settings):
        db.flush()
        result = {
            "feedback": {
                "message_id": int(feedback_row.message_id),
                "conversation_id": int(feedback_row.conversation_id),
                "run_id": feedback_row.run_id,
                "rating": int(feedback_row.rating or 0),
                "reason": feedback_row.reason or "",
                "updated_at": feedback_row.updated_at,
                "id": feedback_id,
            },
            "learning": None,
            "cancelled": cancelled,
            "learning_disabled": True,
        }
        if commit:
            db.commit()
        return result
    key = feedback_idem_key(message_id, rating, reason_norm)
    existing = lrepo.get_record_by_idem(db, key)
    if existing is not None:
        if existing.status in ("pending", "running"):
            record = existing
        else:
            record = lrepo.reset_record_for_epoch(
                existing,
                trigger="feedback",
                rating=rating,
                reason=reason_norm or None,
                message_id=int(message_id),
                feedback_id=feedback_id,
            )
            record.updated_at = now
            db.flush()
    else:
        try:
            with db.begin_nested():
                record = lrepo.create_record(
                    db,
                    conversation_id=conversation_id,
                    trigger="feedback",
                    status="pending",
                    message_id=int(message_id),
                    feedback_id=feedback_id,
                    idem_key=key,
                    rating=rating,
                    reason=reason_norm or None,
                )
        except IntegrityError:
            existing = lrepo.get_record_by_idem(db, key)
            if existing is None:
                raise
            if existing.status in ("pending", "running"):
                record = existing
            else:
                record = lrepo.reset_record_for_epoch(
                    existing,
                    trigger="feedback",
                    rating=rating,
                    reason=reason_norm or None,
                    message_id=int(message_id),
                    feedback_id=feedback_id,
                )
                db.flush()
    # 关联 practice_event_ids：精确取被反馈消息对应 run 的事件（AgentRun.message_id）
    try:
        event_run_id = run_id
        if event_run_id is None:
            event_run_id = db.execute(
                select(AgentRun.id)
                .where(AgentRun.conversation_id == int(conversation_id))
                .where(AgentRun.message_id == int(message_id))
                .order_by(AgentRun.id.desc())
                .limit(1)
            ).scalar()
        run_event_ids = lrepo.practice_event_ids_for_run(db, event_run_id)
        record.practice_event_ids = json.dumps(run_event_ids) if run_event_ids else None
    except Exception:  # noqa: BLE001
        pass
    db.flush()
    result = {
        "feedback": {
            "message_id": int(feedback_row.message_id),
            "conversation_id": int(feedback_row.conversation_id),
            "run_id": feedback_row.run_id,
            "rating": int(feedback_row.rating or 0),
            "reason": feedback_row.reason or "",
            "updated_at": feedback_row.updated_at,
            "id": feedback_id,
        },
        "learning": _learning_brief(record),
        "cancelled": cancelled,
    }
    if commit:
        db.commit()
    try:
        from .worker import wake_learning_worker

        wake_learning_worker()
    except Exception:  # noqa: BLE001
        pass
    return result


def _learning_brief(record: LearningRecord | None) -> dict | None:
    if record is None:
        return None
    return {
        "record_id": int(record.id),
        "id": int(record.id),
        "status": record.status,
        "trigger": record.trigger,
        "question": record.question,
        "epoch": int(record.epoch or 1),
        "rating": record.rating,
        "reason": record.reason,
    }

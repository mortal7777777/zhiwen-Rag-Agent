"""学习闭环数据访问（独立短会话；不共享请求级 Session）。

所有写操作只 ``flush`` 不 ``commit``（由调用方/短会话上下文提交），
方便反馈端点做「反馈 + 取消旧记录 + 建/重置 record」同事务（P0-3）。
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Iterator

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from ..db import database as db_module
from ..db.models import (
    AgentRun,
    ConversationLearningState,
    LearningAction,
    LearningRecord,
    Message,
    PracticeEvent,
)

logger = logging.getLogger(__name__)

UNFINISHED_STATUSES = ("pending", "running", "asked")
TERMINAL_STATUSES = ("applied", "noop", "failed", "cancelled", "expired")
# save_memory 产生的 tool 记录若迟迟没回填 message_id（run 报错/停止/进程被杀），
# 超过该时限不再视为「未完成」并会被维护任务置 cancelled，避免永久堵死会话。
UNBOUND_TOOL_RECORD_TTL_HOURS = 24

_TRIGGER_PRIORITY = {
    "feedback": 0,
    "feedback_answer": 0,
    "tool": 1,
    "manual": 2,
    "review": 3,
}


def _loads(raw: Any, default):
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@contextmanager
def short_session() -> Iterator[Any]:
    """独立短会话（后台线程/钩子用；数据库未就绪抛 RuntimeError）。"""
    if not (db_module.db_ready and db_module.SessionLocal is not None):
        raise RuntimeError("数据库未就绪")
    db = db_module.SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            db.close()
        except Exception:
            pass


# ---------------- records ----------------


def create_record(
    db,
    *,
    conversation_id: int,
    trigger: str,
    status: str = "pending",
    message_id: int | None = None,
    feedback_id: int | None = None,
    idem_key: str | None = None,
    input_payload: dict | None = None,
    rating: int | None = None,
    reason: str | None = None,
    question: str | None = None,
    practice_event_ids: list[int] | None = None,
) -> LearningRecord:
    row = LearningRecord(
        conversation_id=int(conversation_id),
        message_id=message_id,
        feedback_id=feedback_id,
        trigger=str(trigger),
        status=str(status),
        idem_key=idem_key,
        input_payload=_dumps(input_payload),
        rating=rating,
        reason=reason,
        question=question,
        practice_event_ids=(
            _dumps([int(x) for x in practice_event_ids]) if practice_event_ids else None
        ),
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    db.add(row)
    db.flush()
    return row


def get_record(db, record_id: int) -> LearningRecord | None:
    return db.get(LearningRecord, int(record_id))


def get_record_by_idem(db, idem_key: str) -> LearningRecord | None:
    return db.execute(
        select(LearningRecord).where(LearningRecord.idem_key == idem_key)
    ).scalar_one_or_none()


def list_records(
    db,
    *,
    conversation_id: int | None = None,
    message_id: int | None = None,
    message_ids: list[int] | None = None,
    status: str | None = None,
    trigger: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[LearningRecord]:
    stmt = select(LearningRecord)
    if conversation_id is not None:
        stmt = stmt.where(LearningRecord.conversation_id == int(conversation_id))
    if message_id is not None:
        stmt = stmt.where(LearningRecord.message_id == int(message_id))
    if message_ids:
        stmt = stmt.where(LearningRecord.message_id.in_([int(i) for i in message_ids]))
    if status:
        stmt = stmt.where(LearningRecord.status == str(status))
    if trigger:
        stmt = stmt.where(LearningRecord.trigger == str(trigger))
    stmt = stmt.order_by(LearningRecord.id.desc()).limit(max(1, min(500, int(limit or 50)))).offset(max(0, int(offset or 0)))
    return list(db.execute(stmt).scalars().all())


def record_to_dict(row: LearningRecord, actions: list[LearningAction] | None = None) -> dict:
    payload = _loads(row.input_payload, None)
    return {
        "id": int(row.id),
        "record_id": int(row.id),
        "conversation_id": int(row.conversation_id),
        "message_id": row.message_id,
        "feedback_id": row.feedback_id,
        "trigger": row.trigger,
        "status": row.status,
        "rating": row.rating,
        "reason": row.reason,
        "epoch": int(row.epoch or 1),
        "input_payload": payload,
        "question": row.question,
        "answer": row.answer,
        "summary": row.summary,
        "skip_reason": row.skip_reason,
        "attempt_count": int(row.attempt_count or 0),
        "last_error": row.last_error,
        "cooldown_until": row.cooldown_until.isoformat() if row.cooldown_until else None,
        "llm_ms": row.llm_ms,
        "llm_tokens": row.llm_tokens,
        "practice_event_ids": _loads(row.practice_event_ids, []),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "actions": [
            {
                "id": int(a.id),
                "action_type": a.action_type,
                "status": a.status,
                "target_id": a.target_id,
                "reason": a.reason,
                "trigger": a.trigger,
                "error": a.error,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in (actions or [])
        ],
        "applied_count": sum(1 for a in (actions or []) if a.status == "applied"),
    }


def cancel_unfinished_for_message(
    db, message_id: int, *, reason: str | None = None
) -> int:
    """同消息新反馈/rating=0：未完成（pending/running/asked）旧记录置 cancelled。"""
    now = datetime.now()
    result = db.execute(
        update(LearningRecord)
        .where(
            LearningRecord.message_id == int(message_id),
            LearningRecord.status.in_(UNFINISHED_STATUSES),
        )
        .values(status="cancelled", finished_at=now, updated_at=now)
    )
    return int(result.rowcount or 0)


def cancel_unfinished_for_conversation(db, conversation_id: int) -> int:
    now = datetime.now()
    result = db.execute(
        update(LearningRecord)
        .where(
            LearningRecord.conversation_id == int(conversation_id),
            LearningRecord.status.in_(UNFINISHED_STATUSES),
        )
        .values(status="cancelled", finished_at=now, updated_at=now)
    )
    return int(result.rowcount or 0)


def has_unfinished_record(db, conversation_id: int, *, now: datetime | None = None) -> bool:
    """会话是否有未完成学习记录。

    超时仍未回填 message_id 的 tool 记录（run 报错/停止后残留）不再算未完成，
    否则会永久堵死该会话的复盘与手动回顾（直到维护任务清理）。
    """
    now = now or datetime.now()
    cutoff = now - timedelta(hours=UNBOUND_TOOL_RECORD_TTL_HOURS)
    stale_unbound = and_(
        LearningRecord.trigger == "tool",
        LearningRecord.message_id.is_(None),
        LearningRecord.status == "pending",
        LearningRecord.created_at < cutoff,
    )
    row = db.execute(
        select(LearningRecord.id)
        .where(
            LearningRecord.conversation_id == int(conversation_id),
            LearningRecord.status.in_(UNFINISHED_STATUSES),
            ~stale_unbound,
        )
        .limit(1)
    ).scalar()
    return row is not None


def cancel_record_if_unfinished(
    db, record_id: int, *, reason: str | None = None, now: datetime | None = None
) -> bool:
    """把未完成记录（pending/running/asked）条件更新为 cancelled；返回是否更新。"""
    now = now or datetime.now()
    values = {"status": "cancelled", "finished_at": now, "updated_at": now}
    if reason:
        values["last_error"] = str(reason)[:500]
    result = db.execute(
        update(LearningRecord)
        .where(
            LearningRecord.id == int(record_id),
            LearningRecord.status.in_(UNFINISHED_STATUSES),
        )
        .values(**values)
    )
    return int(result.rowcount or 0) == 1


def expire_unbound_tool_records(
    db, *, now: datetime | None = None, ttl_hours: int | None = None
) -> int:
    """超时仍未回填 message_id 的 pending tool 记录 → cancelled（维护任务清理）。"""
    now = now or datetime.now()
    hours = UNBOUND_TOOL_RECORD_TTL_HOURS if ttl_hours is None else int(ttl_hours)
    cutoff = now - timedelta(hours=max(1, hours))
    result = db.execute(
        update(LearningRecord)
        .where(
            LearningRecord.trigger == "tool",
            LearningRecord.status == "pending",
            LearningRecord.message_id.is_(None),
            LearningRecord.created_at < cutoff,
        )
        .values(
            status="cancelled",
            last_error="unbound_tool_record_timeout",
            finished_at=now,
            updated_at=now,
        )
    )
    return int(result.rowcount or 0)


def reset_record_for_epoch(row: LearningRecord, *, trigger: str, rating=None, reason=None, message_id=None, feedback_id=None) -> LearningRecord:
    """同 key 终态记录复用重置（N3）：清空旧结果、epoch+1、回到 pending。"""
    row.status = "pending"
    row.trigger = trigger
    row.rating = rating
    row.reason = reason
    row.message_id = message_id
    row.feedback_id = feedback_id
    row.epoch = int(row.epoch or 1) + 1
    row.attempt_count = 0
    row.last_error = None
    row.cooldown_until = None
    row.summary = None
    row.skip_reason = None
    row.question = None
    row.answer = None
    row.finished_at = None
    row.updated_at = datetime.now()
    return row


def mark_record_running(db, record_id: int) -> bool:
    """条件更新 pending → running；返回是否抢到（并发安全）。"""
    now = datetime.now()
    result = db.execute(
        update(LearningRecord)
        .where(LearningRecord.id == int(record_id), LearningRecord.status == "pending")
        .values(status="running", updated_at=now)
    )
    return int(result.rowcount or 0) == 1


def finish_record_running(
    db,
    record_id: int,
    *,
    status: str,
    summary: str | None = None,
    skip_reason: str | None = None,
    error: str | None = None,
) -> bool:
    """条件更新 running → 终态（被取消/已被改状态时影响 0 行，返回 False）。"""
    now = datetime.now()
    values = {
        "status": status,
        "summary": summary,
        "skip_reason": skip_reason,
        "updated_at": now,
        "finished_at": now,
    }
    if error is not None:
        values["last_error"] = str(error)[:500]
    result = db.execute(
        update(LearningRecord)
        .where(LearningRecord.id == int(record_id), LearningRecord.status == "running")
        .values(**values)
    )
    return int(result.rowcount or 0) == 1


def mark_record_failed(db, record_id: int, error: str, *, cooldown_minutes: int = 10) -> int:
    """条件更新（仅 pending/running → failed）；已被取消/终结时影响 0 行，返回 0。"""
    now = datetime.now()
    row = get_record(db, record_id)
    if row is None or row.status not in ("pending", "running"):
        return 0
    attempts = int((row.attempt_count or 0) or 0) + 1
    result = db.execute(
        update(LearningRecord)
        .where(
            LearningRecord.id == int(record_id),
            LearningRecord.status.in_(("pending", "running")),
        )
        .values(
            status="failed",
            attempt_count=attempts,
            last_error=str(error)[:500],
            cooldown_until=now + timedelta(minutes=cooldown_minutes),
            updated_at=now,
            finished_at=now,
        )
    )
    return attempts if int(result.rowcount or 0) == 1 else 0


def set_record_llm_metrics(
    db, record_id: int, *, llm_ms: int | None = None, llm_tokens: int | None = None
) -> None:
    """P2-13：写入学习调用观测指标（耗时/tokens；None 不覆盖已有值）。"""
    row = db.get(LearningRecord, int(record_id))
    if row is None:
        return
    if llm_ms is not None:
        row.llm_ms = max(0, int(llm_ms))
    if llm_tokens is not None:
        row.llm_tokens = max(0, int(llm_tokens))
    db.flush()


def next_pending_record(db, *, now: datetime | None = None) -> LearningRecord | None:
    """取下一条可处理记录：反馈/追问 > 工具提议 > 手动 > 复盘；工具必须已回填 message_id。"""
    now = now or datetime.now()
    priority = case(_TRIGGER_PRIORITY, value=LearningRecord.trigger, else_=9)
    stmt = (
        select(LearningRecord)
        .where(LearningRecord.status == "pending")
        .where(or_(LearningRecord.cooldown_until.is_(None), LearningRecord.cooldown_until <= now))
        .where(
            or_(
                LearningRecord.trigger != "tool",
                LearningRecord.message_id.is_not(None),
            )
        )
        .order_by(priority.asc(), LearningRecord.id.asc())
        .limit(1)
    )
    return db.execute(stmt).scalar_one_or_none()


def count_review_records(db, *, day_start: datetime | None = None) -> int:
    """今日复盘次数（只统计 trigger='review'；manual 不计上限，P1-11.1）。"""
    now = day_start or datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(
        db.execute(
            select(func.count())
            .select_from(LearningRecord)
            .where(LearningRecord.trigger == "review")
            .where(LearningRecord.created_at >= now)
            .where(LearningRecord.status.notin_(("cancelled", "expired")))
        ).scalar()
        or 0
    )


# ---------------- actions ----------------


def insert_action(
    db,
    *,
    record_id: int | None,
    action_type: str,
    status: str,
    target_id: str | None = None,
    payload_after: dict | None = None,
    before_snapshot: dict | None = None,
    reason: str | None = None,
    trigger: str = "learning",
    conversation_id: int | None = None,
    error: str | None = None,
) -> int:
    now = datetime.now()
    row = LearningAction(
        record_id=record_id,
        trigger=trigger,
        conversation_id=conversation_id,
        action_type=action_type,
        status=status,
        target_id=target_id,
        payload_after=_dumps(payload_after),
        before_snapshot=_dumps(before_snapshot),
        reason=(str(reason)[:500] if reason else None),
        error=(str(error)[:500] if error else None),
        created_at=now,
        applied_at=now if status == "applied" else None,
    )
    db.add(row)
    db.flush()
    return int(row.id)


def update_action(
    db,
    action_id: int,
    *,
    status: str | None = None,
    payload_after: dict | None = None,
    before_snapshot: dict | None = None,
    target_id: str | None = None,
    error: str | None = None,
    reverted_at: datetime | None = None,
    applied_at: datetime | None = None,
) -> LearningAction | None:
    row = db.get(LearningAction, int(action_id))
    if row is None:
        return None
    if status is not None:
        row.status = status
    if payload_after is not None:
        row.payload_after = _dumps(payload_after)
    if before_snapshot is not None:
        row.before_snapshot = _dumps(before_snapshot)
    if target_id is not None:
        row.target_id = target_id
    if error is not None:
        row.error = str(error)[:500]
    if reverted_at is not None:
        row.reverted_at = reverted_at
    if applied_at is not None:
        row.applied_at = applied_at
    db.flush()
    return row


def action_to_dict(row: LearningAction) -> dict:
    return {
        "id": int(row.id),
        "record_id": row.record_id,
        "trigger": row.trigger,
        "conversation_id": row.conversation_id,
        "action_type": row.action_type,
        "status": row.status,
        "target_id": row.target_id,
        "payload_after": _loads(row.payload_after, None),
        "before_snapshot": _loads(row.before_snapshot, None),
        "error": row.error,
        "reason": row.reason,
        "orphaned_at": row.orphaned_at.isoformat() if row.orphaned_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "applied_at": row.applied_at.isoformat() if row.applied_at else None,
        "reverted_at": row.reverted_at.isoformat() if row.reverted_at else None,
    }


def _filter_actions(
    stmt,
    *,
    record_id: int | None = None,
    status: str | None = None,
    trigger: str | None = None,
    action_type: str | None = None,
    conversation_id: int | None = None,
):
    if record_id is not None:
        stmt = stmt.where(LearningAction.record_id == int(record_id))
    if status:
        stmt = stmt.where(LearningAction.status == str(status))
    if trigger:
        stmt = stmt.where(LearningAction.trigger == str(trigger))
    if action_type:
        stmt = stmt.where(LearningAction.action_type == str(action_type))
    if conversation_id is not None:
        stmt = stmt.where(LearningAction.conversation_id == int(conversation_id))
    return stmt


def list_actions(
    db,
    *,
    record_id: int | None = None,
    status: str | None = None,
    trigger: str | None = None,
    action_type: str | None = None,
    conversation_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[LearningAction]:
    stmt = _filter_actions(
        select(LearningAction),
        record_id=record_id,
        status=status,
        trigger=trigger,
        action_type=action_type,
        conversation_id=conversation_id,
    )
    stmt = (
        stmt.order_by(LearningAction.id.asc())
        .limit(max(1, min(500, int(limit or 100))))
        .offset(max(0, int(offset or 0)))
    )
    return list(db.execute(stmt).scalars().all())


def count_actions(
    db,
    *,
    record_id: int | None = None,
    status: str | None = None,
    trigger: str | None = None,
    action_type: str | None = None,
    conversation_id: int | None = None,
) -> int:
    stmt = _filter_actions(
        select(func.count(LearningAction.id)),
        record_id=record_id,
        status=status,
        trigger=trigger,
        action_type=action_type,
        conversation_id=conversation_id,
    )
    return int(db.execute(stmt).scalar() or 0)


# ---------------- conversation state ----------------


def get_or_create_state(db, conversation_id: int) -> ConversationLearningState:
    row = db.get(ConversationLearningState, int(conversation_id))
    if row is None:
        row = ConversationLearningState(
            conversation_id=int(conversation_id),
            last_reviewed_message_id=0,
            failure_count=0,
            updated_at=datetime.now(),
        )
        db.add(row)
        db.flush()
    return row


def update_state(db, conversation_id: int, **fields) -> ConversationLearningState:
    row = get_or_create_state(db, conversation_id)
    for key, value in fields.items():
        if hasattr(row, key):
            setattr(row, key, value)
    row.updated_at = datetime.now()
    db.flush()
    return row


# ---------------- practice events ----------------


def email_practice_to_dict(row: PracticeEvent) -> dict:  # alias below
    return practice_to_dict(row)


def practice_to_dict(row: PracticeEvent) -> dict:
    return {
        "id": int(row.id),
        "conversation_id": row.conversation_id,
        "run_id": row.run_id,
        "ts": row.ts.isoformat() if row.ts else None,
        "task_class": row.task_class or "",
        "scope": row.scope or "global",
        "outcome": row.outcome or "ok",
        "failure_kind": row.failure_kind or "none",
        "signals": _loads(row.signals, {}),
        "injected_ids": _loads(row.injected_ids, []),
        "read_ids": _loads(row.read_ids, []),
        "applied_ids": _loads(row.applied_ids, []),
        "ref_ids": _loads(row.ref_ids, []),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def insert_practice_event(
    db,
    *,
    run_id: int | None,
    conversation_id: int | None,
    outcome: str,
    signals: dict | None = None,
    task_class: str = "",
    scope: str = "global",
    failure_kind: str = "none",
    injected_ids: list[str] | None = None,
    read_ids: list[str] | None = None,
    applied_ids: list[str] | None = None,
    ref_ids: list[str] | None = None,
    ts: datetime | None = None,
) -> tuple[int, bool]:
    """幂等写入一条实践事件；返回 (id, created)。按 run_id 幂等（N9）。"""
    if run_id is not None:
        existing = db.execute(
            select(PracticeEvent).where(PracticeEvent.run_id == int(run_id))
        ).scalar_one_or_none()
        if existing is not None:
            return int(existing.id), False
    now = ts or datetime.now()
    row = PracticeEvent(
        conversation_id=int(conversation_id) if conversation_id is not None else None,
        run_id=int(run_id) if run_id is not None else None,
        ts=now,
        task_class=str(task_class or "")[:64],
        scope=str(scope or "global")[:120],
        outcome=str(outcome or "ok")[:16],
        failure_kind=str(failure_kind or "none")[:16],
        signals=_dumps(signals or {}),
        injected_ids=_dumps([str(x) for x in (injected_ids or [])]),
        read_ids=_dumps([str(x) for x in (read_ids or [])]),
        applied_ids=_dumps([str(x) for x in (applied_ids or [])]),
        ref_ids=_dumps([str(x) for x in (ref_ids or [])]),
        created_at=now,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        existing = db.execute(
            select(PracticeEvent).where(PracticeEvent.run_id == int(run_id))
        ).scalar_one_or_none()
        if existing is not None:
            return int(existing.id), False
        raise
    return int(row.id), True


def practice_event_ids_since(
    db, conversation_id: int, after_message_id: int = 0
) -> list[int]:
    """游标（last_reviewed_message_id）之后的实践事件 id（N10 证据链）。

    主关联：run 对应的助手消息 id > 游标；失败/停止 run 无助手消息时按事件
    时间晚于游标消息时间纳入。
    """
    cid = int(conversation_id)
    cursor = int(after_message_id or 0)
    conds = []
    run_ids = [
        int(r)
        for r in db.execute(
            select(AgentRun.id).where(
                AgentRun.conversation_id == cid,
                AgentRun.message_id > cursor,
            )
        ).scalars()
    ]
    if run_ids:
        conds.append(PracticeEvent.run_id.in_(run_ids))
    null_run_ids = [
        int(r)
        for r in db.execute(
            select(AgentRun.id).where(
                AgentRun.conversation_id == cid,
                AgentRun.message_id.is_(None),
            )
        ).scalars()
    ]
    if null_run_ids:
        if cursor > 0:
            cursor_ts = db.execute(
                select(Message.created_at).where(
                    Message.id == cursor, Message.conversation_id == cid
                )
            ).scalar()
            if cursor_ts is not None:
                conds.append(
                    and_(PracticeEvent.run_id.in_(null_run_ids), PracticeEvent.ts > cursor_ts)
                )
        else:
            conds.append(PracticeEvent.run_id.in_(null_run_ids))
    if not conds:
        return []
    rows = db.execute(
        select(PracticeEvent.id)
        .where(PracticeEvent.conversation_id == cid)
        .where(or_(*conds))
        .order_by(PracticeEvent.id.asc())
    ).scalars()
    return [int(x) for x in rows]


def practice_event_ids_for_run(db, run_id: int | None) -> list[int]:
    if run_id is None:
        return []
    rows = db.execute(
        select(PracticeEvent.id)
        .where(PracticeEvent.run_id == int(run_id))
        .order_by(PracticeEvent.id.asc())
    ).scalars()
    return [int(x) for x in rows]


def get_practice_event(db, event_id: int) -> PracticeEvent | None:
    return db.get(PracticeEvent, int(event_id))


def get_events_by_ids(db, ids: list[int] | list[str]) -> dict[int, dict]:
    clean = []
    for raw in ids or []:
        try:
            clean.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not clean:
        return {}
    rows = db.execute(select(PracticeEvent).where(PracticeEvent.id.in_(clean))).scalars().all()
    return {int(r.id): practice_to_dict(r) for r in rows}


def list_practice_events(
    db,
    *,
    conversation_id: int | None = None,
    since: datetime | None = None,
    limit: int = 500,
) -> list[PracticeEvent]:
    stmt = select(PracticeEvent)
    if conversation_id is not None:
        stmt = stmt.where(PracticeEvent.conversation_id == int(conversation_id))
    if since is not None:
        stmt = stmt.where(PracticeEvent.ts >= since)
    stmt = stmt.order_by(PracticeEvent.id.asc()).limit(max(1, min(5000, int(limit or 500))))
    return list(db.execute(stmt).scalars().all())


def delete_practice_events_for_conversation(db, conversation_id: int) -> int:
    result = db.execute(
        delete(PracticeEvent).where(PracticeEvent.conversation_id == int(conversation_id))
    )
    return int(result.rowcount or 0)


def delete_practice_events_from_message(db, conversation_id: int, boundary_run_ts: datetime | None = None) -> int:
    if boundary_run_ts is None:
        return 0
    result = db.execute(
        delete(PracticeEvent).where(
            PracticeEvent.conversation_id == int(conversation_id),
            PracticeEvent.ts >= boundary_run_ts,
        )
    )
    return int(result.rowcount or 0)

"""学习闭环接口：记录/追问/动作落地与撤销/手动复盘/总览/元评价报告。"""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..cognition.store import (
    CognitionConflict,
    CognitionError,
    CognitionNotFound,
    get_store,
)
from ..config import get_settings
from ..db import get_db
from ..db.models import Conversation, LearningAction, LearningRecord
from ..learning import repository as lrepo
from ..learning import worker as lworker
from ..learning.report import build_learning_report, report_to_text
from ..learning.service import LearningActionError, LearningService

router = APIRouter(tags=["learning"])


class AnswerIn(BaseModel):
    answer: str = Field(..., min_length=1, max_length=2000)


class RetryIn(BaseModel):
    pass


class ApplyIn(BaseModel):
    scope: str | None = Field(default=None, max_length=120)


class BulkActionsIn(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=200)
    scope: str | None = Field(default=None, max_length=120)


def _settings():
    return get_settings()


def _actions_for(db: Session, record_ids: list[int]) -> dict[int, list[LearningAction]]:
    out: dict[int, list[LearningAction]] = {int(rid): [] for rid in record_ids}
    if not record_ids:
        return out
    rows = (
        db.execute(
            select(LearningAction)
            .where(LearningAction.record_id.in_([int(x) for x in record_ids]))
            .order_by(LearningAction.id.asc())
        )
        .scalars()
        .all()
    )
    for row in rows:
        if row.record_id is not None:
            out.setdefault(int(row.record_id), []).append(row)
    return out


def _record_out(db: Session, row: LearningRecord, actions: list[LearningAction] | None = None) -> dict:
    if actions is None:
        actions = _actions_for(db, [int(row.id)]).get(int(row.id), [])
    data = lrepo.record_to_dict(row, actions)
    # 动作摘要：前端状态卡直接展示（不暴露思维链）
    data["actions"] = [
        {
            **a,
            # partial（多文件写失败但留下快照）同样可撤销
            "revertible": a.get("status") in ("applied", "partial"),
        }
        for a in data.get("actions") or []
    ]
    return data


@router.get("/learning/records")
def list_learning_records(
    conversation_id: int | None = Query(default=None),
    message_id: int | None = Query(default=None),
    message_ids: str | None = Query(default=None, description="逗号分隔消息 ID"),
    status: str | None = Query(default=None),
    trigger: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    ids: list[int] = []
    if message_ids:
        for part in str(message_ids).split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
    rows = lrepo.list_records(
        db,
        conversation_id=conversation_id,
        message_id=message_id,
        message_ids=ids or None,
        status=status,
        trigger=trigger,
        limit=limit,
        offset=offset,
    )
    actions_map = _actions_for(db, [int(r.id) for r in rows])
    items = [_record_out(db, row, actions_map.get(int(row.id), [])) for row in rows]
    return {"items": items, "total": len(items), "limit": limit, "offset": offset}


@router.get("/learning/records/{record_id}")
def get_learning_record(record_id: int, db: Session = Depends(get_db)) -> dict:
    row = lrepo.get_record(db, record_id)
    if row is None:
        raise HTTPException(status_code=404, detail="学习记录不存在")
    return _record_out(db, row)


@router.post("/learning/records/{record_id}/answer")
def answer_learning_record(
    record_id: int,
    payload: AnswerIn,
    db: Session = Depends(get_db),
) -> dict:
    settings = _settings()
    try:
        row = lworker.answer_record(db, record_id, payload.answer, settings=settings)
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    db.refresh(row)
    return _record_out(db, row)


@router.post("/learning/records/{record_id}/dismiss")
def dismiss_learning_record(record_id: int, db: Session = Depends(get_db)) -> dict:
    try:
        row = lworker.dismiss_record(db, record_id)
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    db.refresh(row)
    return _record_out(db, row)


@router.post("/learning/records/{record_id}/retry")
def retry_learning_record(record_id: int, db: Session = Depends(get_db)) -> dict:
    try:
        row = lworker.retry_record(db, record_id)
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    db.refresh(row)
    return _record_out(db, row)


def _action_row(db: Session, action_id: int) -> LearningAction:
    row = db.get(LearningAction, int(action_id))
    if row is None:
        raise HTTPException(status_code=404, detail="学习动作不存在")
    return row


def _action_status(db: Session, action_id: int) -> str | None:
    try:
        row = db.get(LearningAction, int(action_id))
        return row.status if row is not None else None
    except Exception:  # noqa: BLE001
        return None


def _clean_action_ids(ids: list[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for raw in ids or []:
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            continue
        if aid in seen:
            continue
        seen.add(aid)
        out.append(aid)
    return out


def _action_list_item(row: LearningAction) -> dict:
    data = lrepo.action_to_dict(row)
    payload = data.get("payload_after") or {}
    if not isinstance(payload, dict):
        payload = {}
    node = payload.get("node") if isinstance(payload.get("node"), dict) else {}
    raw_sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []
    sources = [str(s) for s in raw_sources if str(s)]
    return {
        "id": data["id"],
        "record_id": data["record_id"],
        "trigger": data["trigger"],
        "action_type": data["action_type"],
        "status": data["status"],
        "target_id": data["target_id"],
        "source_digest": sources[0] if sources else None,
        "sources": sources,
        "title": str(node.get("title") or ""),
        "summary": str(node.get("summary") or ""),
        "scope": node.get("scope"),
        "confidence": node.get("confidence"),
        "when_to_use": str(node.get("when_to_use") or ""),
        "reason": data.get("reason"),
        "error": data.get("error"),
        "created_at": data.get("created_at"),
        "applied_at": data.get("applied_at"),
        "reverted_at": data.get("reverted_at"),
    }


@router.get("/learning/actions")
def list_learning_actions(
    status: str | None = Query(default=None),
    trigger: str | None = Query(default=None),
    action_type: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    rows = lrepo.list_actions(
        db,
        status=status,
        trigger=trigger,
        action_type=action_type,
        limit=limit,
        offset=offset,
    )
    total = lrepo.count_actions(
        db, status=status, trigger=trigger, action_type=action_type
    )
    return {
        "items": [_action_list_item(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/learning/actions/bulk-apply")
def bulk_apply_learning_actions(
    payload: BulkActionsIn,
    db: Session = Depends(get_db),
) -> dict:
    """批量应用 proposed 动作（逐条隔离错误；单条失败不中断整批）。"""
    settings = _settings()
    service = LearningService(settings, store=get_store(settings))
    results: list[dict] = []
    applied = failed = 0
    for aid in _clean_action_ids(payload.ids):
        try:
            action = db.get(LearningAction, aid)
            if action is None:
                raise CognitionNotFound("学习动作不存在")
            result = service.apply_proposed_action(
                db, action, scope_override=payload.scope
            )
            db.commit()
            applied += 1
            results.append(
                {
                    "id": aid,
                    "ok": True,
                    "status": result.get("status"),
                    "target_id": result.get("target_id"),
                }
            )
        except Exception as exc:  # noqa: BLE001 - 逐条隔离
            db.rollback()
            failed += 1
            results.append(
                {
                    "id": aid,
                    "ok": False,
                    "status": _action_status(db, aid),
                    "error": str(exc)[:300],
                }
            )
    return {"results": results, "applied": applied, "failed": failed, "total": len(results)}


@router.post("/learning/actions/bulk-reject")
def bulk_reject_learning_actions(
    payload: BulkActionsIn,
    db: Session = Depends(get_db),
) -> dict:
    """批量拒绝 proposed 动作（置 cancelled；逐条隔离错误）。"""
    settings = _settings()
    service = LearningService(settings, store=get_store(settings))
    results: list[dict] = []
    rejected = failed = 0
    for aid in _clean_action_ids(payload.ids):
        try:
            action = db.get(LearningAction, aid)
            if action is None:
                raise CognitionNotFound("学习动作不存在")
            if action.status != "proposed":
                raise CognitionConflict(
                    f"动作状态 {action.status} 不可拒绝（仅 proposed 可拒绝）"
                )
            result = service.revert_action(db, action)
            db.commit()
            rejected += 1
            results.append({"id": aid, "ok": True, "status": result.get("status")})
        except Exception as exc:  # noqa: BLE001 - 逐条隔离
            db.rollback()
            failed += 1
            results.append(
                {
                    "id": aid,
                    "ok": False,
                    "status": _action_status(db, aid),
                    "error": str(exc)[:300],
                }
            )
    return {"results": results, "rejected": rejected, "failed": failed, "total": len(results)}


@router.post("/learning/actions/{action_id}/apply")
def apply_learning_action(
    action_id: int,
    payload: ApplyIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    settings = _settings()
    action = _action_row(db, action_id)
    service = LearningService(settings, store=get_store(settings))
    try:
        result = service.apply_proposed_action(
            db, action, scope_override=(payload.scope if payload is not None else None)
        )
        db.commit()
        return result
    except CognitionConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except CognitionNotFound as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except (CognitionError, LearningActionError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/learning/actions/{action_id}/revert")
def revert_learning_action(action_id: int, db: Session = Depends(get_db)) -> dict:
    settings = _settings()
    action = _action_row(db, action_id)
    service = LearningService(settings, store=get_store(settings))
    try:
        result = service.revert_action(db, action)
        db.commit()
        return result
    except CognitionConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except CognitionNotFound as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except (CognitionError, LearningActionError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/learning/conversations/{conversation_id}/review")
def manual_review(
    conversation_id: int,
    db: Session = Depends(get_db),
) -> dict:
    """手动触发复盘：不受每日上限/空闲阈值/复盘开关影响（仍受总开关与会话互斥）。"""
    settings = _settings()
    conv = db.get(Conversation, int(conversation_id))
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    from ..runtime_config import effective_or

    if not bool(effective_or(settings, "cognition_enabled", True)):
        raise HTTPException(status_code=409, detail="认知库已关闭")
    if not bool(effective_or(settings, "learning_enabled", True)):
        raise HTTPException(status_code=409, detail="学习闭环已关闭")
    if lrepo.has_unfinished_record(db, int(conversation_id)):
        raise HTTPException(status_code=409, detail="该会话已有未完成的学习记录")
    cooldown_min = int(
        effective_or(settings, "learning_manual_cooldown_minutes", 5) or 0
    )
    if cooldown_min > 0:
        now = datetime.now()
        cutoff = now - timedelta(minutes=cooldown_min)
        recent = db.execute(
            select(LearningRecord)
            .where(
                LearningRecord.conversation_id == int(conversation_id),
                LearningRecord.trigger == "manual",
                LearningRecord.created_at >= cutoff,
            )
            .order_by(LearningRecord.created_at.desc())
            .limit(1)
        ).scalars().first()
        if recent is not None:
            elapsed = int((now - recent.created_at).total_seconds())
            remaining = max(1, cooldown_min * 60 - elapsed)
            raise HTTPException(
                status_code=429,
                detail=f"手动复盘冷却中，请 {remaining} 秒后再试",
            )
    state = lrepo.get_or_create_state(db, int(conversation_id))
    cursor = int(state.last_reviewed_message_id or 0)
    newest = lworker._max_visible_message_id(db, int(conversation_id))
    if newest <= cursor:
        db.commit()
        return {"noop": True, "reason": "no_new_messages", "record": None}
    try:
        event_ids = lrepo.practice_event_ids_since(db, int(conversation_id), cursor)
    except Exception:  # noqa: BLE001
        event_ids = []
    row = lrepo.create_record(
        db,
        conversation_id=int(conversation_id),
        trigger="manual",
        status="pending",
        practice_event_ids=event_ids,
    )
    db.commit()
    db.refresh(row)
    lworker.wake_learning_worker()
    return {"noop": False, "record": _record_out(db, row)}


@router.get("/learning/overview")
def learning_overview(db: Session = Depends(get_db)) -> dict:
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    recent = lrepo.list_records(db, limit=10)
    actions_map = _actions_for(db, [int(r.id) for r in recent])
    asked = (
        db.execute(
            select(func.count(LearningRecord.id)).where(LearningRecord.status == "asked")
        ).scalar_one()
    )
    pending = (
        db.execute(
            select(func.count(LearningRecord.id)).where(LearningRecord.status == "pending")
        ).scalar_one()
    )
    running = (
        db.execute(
            select(func.count(LearningRecord.id)).where(LearningRecord.status == "running")
        ).scalar_one()
    )
    proposed = (
        db.execute(
            select(func.count(LearningAction.id)).where(LearningAction.status == "proposed")
        ).scalar_one()
    )
    breaker = lworker.get_circuit_breaker(db)
    return {
        "review_count_today": lrepo.count_review_records(db, day_start=today_start),
        "asked_count": int(asked or 0),
        "pending_count": int(pending or 0),
        "running_count": int(running or 0),
        "proposed_actions": int(proposed or 0),
        "breaker": breaker,
        "worker": {
            "queue_paused": lworker.breaker_paused(db),
            "last_scan_at": None,
        },
        "recent_records": [
            _record_out(db, row, actions_map.get(int(row.id), [])) for row in recent
        ],
    }


@router.get("/learning/report")
def learning_report(
    days: int = Query(default=7, ge=1, le=366),
    format: str = Query(default="json", pattern="^(json|text)$"),
    db: Session = Depends(get_db),
) -> dict | str:
    settings = _settings()
    report = build_learning_report(settings, db, days=days, store=get_store(settings))
    if format == "text":
        return report_to_text(report)
    return report

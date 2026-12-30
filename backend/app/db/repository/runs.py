"""Agent 运行记录数据访问。"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import AgentRun
from ..sanitize import sanitize_sources, sanitize_token_usage, truncate_tool_trace
from .common import _json_dumps, _json_loads

logger = logging.getLogger(__name__)


def create_agent_run(
    db: Session,
    *,
    conversation_id: int | None,
    question: str,
    plan: list | None,
    tool_trace: list | None,
    answer_len: int,
    latency_ms: int,
    status: str,
    error: str | None,
    token_usage: dict | None,
    message_id: int | None = None,
) -> AgentRun:
    run = AgentRun(
        conversation_id=conversation_id,
        question=question[:4000],
        plan=_json_dumps(plan),
        tool_trace=_json_dumps(truncate_tool_trace(tool_trace)),
        answer_len=answer_len,
        latency_ms=latency_ms,
        status=status,
        error=(error or "")[:4000] or None,
        token_usage=_json_dumps(sanitize_token_usage(token_usage)),
        message_id=message_id,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def attach_run_message(db: Session, run_id: int, message_id: int | None) -> None:
    """把一条运行记录绑定到助手消息（每轮用量折叠行 / 质量反馈回放）。"""
    if not run_id or not message_id:
        return
    row = db.get(AgentRun, run_id)
    if row is None:
        return
    row.message_id = int(message_id)
    db.commit()


def _agent_run_row(r: AgentRun) -> dict:
    return {
        "id": r.id,
        "conversation_id": r.conversation_id,
        "message_id": r.message_id,
        "question": r.question,
        "plan": _json_loads(r.plan),
        "tool_trace": _json_loads(r.tool_trace),
        "answer_len": r.answer_len,
        "latency_ms": r.latency_ms,
        "status": r.status,
        "error": r.error,
        "token_usage": _json_loads(r.token_usage),
        "created_at": r.created_at,
    }


def _run_summary(r: dict) -> dict:
    """单轮用量摘要（消息接口 / done 事件共用）：只用展示所需字段。

    created_at 统一转 ISO 字符串：done 事件走 SSE `json.dumps`（无 default），
    直接塞 datetime 会让收尾事件序列化抛 TypeError、前端永远停在「收个尾」。
    """
    usage = r.get("token_usage")
    usage = usage if isinstance(usage, dict) else {}
    created = r.get("created_at")
    if isinstance(created, datetime):
        created = created.isoformat(timespec="seconds")
    return {
        "id": r.get("id"),
        "message_id": r.get("message_id"),
        "status": r.get("status") or "ok",
        "latency_ms": int(r.get("latency_ms") or 0),
        "created_at": created,
        "token_usage": usage,
    }


def run_summary(run: AgentRun | dict | None) -> dict | None:
    """把 AgentRun 行或 dict 归一成前端用量折叠行需要的摘要。"""
    if run is None:
        return None
    if isinstance(run, dict):
        return _run_summary(run)
    return _run_summary(_agent_run_row(run))


def run_summaries_by_message(db: Session, message_ids: list[int]) -> dict[int, dict]:
    """按消息 id 批量取最近一次运行摘要（新模型优先，旧记录无绑定则缺失）。"""
    ids = [int(i) for i in (message_ids or []) if i]
    if not ids:
        return {}
    rows = (
        db.execute(
            select(AgentRun)
            .where(AgentRun.message_id.in_(ids))
            .order_by(AgentRun.id.asc())
        )
        .scalars()
        .all()
    )
    out: dict[int, dict] = {}
    for row in rows:  # 同消息多条时取最新
        if row.message_id is not None:
            out[int(row.message_id)] = _run_summary(_agent_run_row(row))
    return out


def list_agent_runs(
    db: Session,
    limit: int = 50,
    conversation_id: int | None = None,
) -> list[dict]:
    query = select(AgentRun).order_by(AgentRun.id.desc()).limit(limit)
    if conversation_id is not None:
        query = (
            select(AgentRun)
            .where(AgentRun.conversation_id == conversation_id)
            .order_by(AgentRun.id.desc())
            .limit(limit)
        )
    rows = db.execute(query).scalars().all()
    return [_agent_run_row(r) for r in rows]


def get_agent_run(db: Session, run_id: int) -> dict | None:
    row = db.get(AgentRun, run_id)
    return _agent_run_row(row) if row is not None else None

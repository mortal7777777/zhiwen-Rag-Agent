"""会话进程登记接口（/api/session-processes）。

桌面端本地终端通过本组接口注册/追加输出/写入终态/启动对账；模型侧回传与
退出确认都读同一张表。后端 bash_background 直接写表（不经 HTTP）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import session_processes as svc
from ..config import get_settings
from ..db import get_db
from ..db import repository as repo

router = APIRouter(prefix="/session-processes", tags=["session-processes"])

_TERMINAL_STATUSES = set(repo.PROCESS_TERMINAL_STATUSES)
_ALLOWED_NOTIFY = {"none", "pending", "delivered", "dismissed"}


class RegisterIn(BaseModel):
    id: str | None = None
    conv_id: int
    kind: str = "terminal"
    origin: str = "manual"
    command: str = ""
    cwd: str = ""
    pid: int | None = None
    tab_id: str | None = None
    owner_instance: str | None = None


class OutputIn(BaseModel):
    chunk: str = ""
    seq: int | None = None


class FinishIn(BaseModel):
    status: str
    exit_code: int | None = None
    reason: str | None = None
    error: str | None = None
    duration_ms: int | None = None
    notify_status: str | None = None
    meta: dict | None = None


class ReconcileIn(BaseModel):
    instance_id: str = ""
    alive_ids: list[str] = Field(default_factory=list)


class InterruptIn(BaseModel):
    instance_id: str | None = None
    ids: list[str] | None = None
    conv_id: int | None = None
    reason: str = "app_quit"


@router.post("")
def register_process(payload: RegisterIn, db: Session = Depends(get_db)) -> dict:
    """桌面终端启动后登记（同 id 再次登记 = 恢复为 running，用于后端重启/重连）。"""
    settings = get_settings()
    if payload.kind != "terminal":
        raise HTTPException(status_code=400, detail="仅桌面本地终端可通过接口登记")
    origin = payload.origin if payload.origin in ("manual", "assistant") else "manual"
    if repo.get_conversation(db, payload.conv_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    process_id = payload.id or svc.generate_process_id()
    if not svc.valid_process_id(process_id):
        raise HTTPException(status_code=400, detail="进程 id 非法")
    existing = repo.get_process(db, process_id)
    if existing is not None and existing.conv_id != payload.conv_id:
        raise HTTPException(status_code=409, detail="进程 id 已归属其他会话")
    if existing is None or existing.status != "running":
        running = repo.count_running_terminal(
            db, payload.conv_id, exclude_id=process_id
        )
        if running >= svc.TERMINAL_RUNNING_LIMIT:
            raise HTTPException(
                status_code=409,
                detail=f"当前会话已有 {running} 个终端进程在运行（上限 {svc.TERMINAL_RUNNING_LIMIT}）",
            )
    existing_path = existing.log_path if existing is not None else None
    path = svc.process_log_path(settings, payload.conv_id, process_id)
    log_path = existing_path or svc.ensure_log_file(path)
    row = repo.upsert_process(
        db,
        id=process_id,
        conv_id=payload.conv_id,
        kind="terminal",
        origin=origin,
        command=svc.sanitize_command(payload.command),
        cwd=str(payload.cwd or ""),
        pid=payload.pid,
        status="running",
        reason=None,
        error=None,
        log_path=log_path,
        owner_instance=payload.owner_instance or "",
        tab_id=payload.tab_id,
        notify_status="none",
        finished_at=None,
    )
    return repo.process_to_dict(row)


@router.post("/{process_id}/output")
def append_process_output(
    process_id: str,
    payload: OutputIn,
    db: Session = Depends(get_db),
) -> dict:
    row = repo.get_process(db, process_id)
    if row is None:
        raise HTTPException(status_code=404, detail="进程不存在")
    chunk = payload.chunk or ""
    data = chunk.encode("utf-8", errors="replace")
    if len(data) > svc.MAX_OUTPUT_CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="单次输出不能超过 32KB")
    path = row.log_path
    if not path and row.kind == "terminal":
        path = svc.ensure_log_file(
            svc.process_log_path(get_settings(), row.conv_id, row.id)
        )
    result = svc.append_to_log(path, data)
    total = int(row.output_bytes or 0) + int(result.get("written") or 0)
    repo.touch_output(db, process_id, total)
    return {
        "ok": True,
        "output_bytes": total,
        "file_size": result.get("file_size", 0),
        "truncated": bool(result.get("truncated")),
    }


@router.post("/{process_id}/finish")
def finish_process(
    process_id: str,
    payload: FinishIn,
    db: Session = Depends(get_db),
) -> dict:
    row = repo.get_process(db, process_id)
    if row is None:
        raise HTTPException(status_code=404, detail="进程不存在")
    status = str(payload.status or "").strip()
    if status not in _TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="终态非法")
    notify = payload.notify_status
    if notify is not None and notify not in _ALLOWED_NOTIFY:
        notify = None
    if notify is None:
        notify = svc.notify_policy(row.kind, row.origin, status)
    meta = dict(payload.meta or {})
    if payload.duration_ms is not None:
        meta["duration_ms"] = int(payload.duration_ms)
    updated, applied = repo.finish_process(
        db,
        process_id,
        status=status,
        exit_code=payload.exit_code,
        reason=payload.reason,
        error=(payload.error or None),
        notify_status=notify,
        meta=meta or None,
    )
    return {"applied": applied, "item": repo.process_to_dict(updated)}


@router.post("/reconcile")
def reconcile_processes(payload: ReconcileIn, db: Session = Depends(get_db)) -> dict:
    """启动对账：非当前实例/不在存活列表的 terminal running 行 → interrupted。"""
    marked = repo.reconcile_terminal(db, payload.instance_id, payload.alive_ids)
    if marked:
        db.expire_all()
    settings = get_settings()
    return {
        "marked": [
            svc.row_with_tail(repo.get_process(db, row.id) or row, settings)
            for row in marked
        ]
    }


@router.post("/interrupt")
def interrupt_processes(payload: InterruptIn, db: Session = Depends(get_db)) -> dict:
    reason = payload.reason if payload.reason in (
        "app_quit",
        "unexpected_exit",
        "backend_restart",
    ) else "app_quit"
    marked = svc.interrupt_and_kill(
        db,
        instance_id=payload.instance_id or None,
        ids=payload.ids,
        conv_id=payload.conv_id,
        reason=reason,
    )
    if marked:
        db.expire_all()
    settings = get_settings()
    return {
        "marked": [
            svc.row_with_tail(repo.get_process(db, row.id) or row, settings)
            for row in marked
        ]
    }


@router.post("/{process_id}/deliver")
def deliver_process(process_id: str, db: Session = Depends(get_db)) -> dict:
    row = repo.get_process(db, process_id)
    if row is None:
        raise HTTPException(status_code=404, detail="进程不存在")
    if row.notify_status == "pending":
        repo.mark_processes_delivered(db, [process_id])
        db.refresh(row)
    return {"ok": True, "item": svc.row_with_tail(row, get_settings())}


@router.get("")
def list_processes(
    conv_id: int | None = Query(default=None),
    status: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    pending: int = Query(default=0, ge=0, le=1),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict:
    rows = repo.list_processes(
        db,
        conv_id=conv_id,
        status=status,
        pending_only=bool(pending),
        kind=kind,
        limit=limit,
    )
    settings = get_settings()
    items = [svc.row_with_tail(row, settings) for row in rows]
    return {"items": items, "total": len(items)}


@router.get("/running")
def running_processes(db: Session = Depends(get_db)) -> dict:
    rows = repo.list_running_with_titles(db)
    groups: dict[int, dict] = {}
    total = 0
    for row, title in rows:
        group = groups.setdefault(
            row.conv_id,
            {
                "conv_id": row.conv_id,
                "conversation_id": row.conv_id,
                "title": title or "已删除会话",
                "commands": [],
            },
        )
        group["commands"].append(
            {
                "id": row.id,
                "kind": row.kind,
                "origin": row.origin,
                "command": row.command,
                "cwd": row.cwd or "",
                "started_at": row.started_at.isoformat(timespec="seconds")
                if row.started_at
                else None,
            }
        )
        total += 1
    return {"groups": list(groups.values()), "total": total}


@router.post("/{process_id}/dismiss")
def dismiss_process(process_id: str, db: Session = Depends(get_db)) -> dict:
    row = repo.mark_process_dismissed(db, process_id)
    if row is None:
        raise HTTPException(status_code=404, detail="进程不存在")
    return {"ok": True, "item": svc.row_with_tail(row, get_settings())}

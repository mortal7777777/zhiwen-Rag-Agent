"""会话进程登记表数据访问（session_processes）。

纯数据层：不读写日志文件、不拼提示词；那些在 `app/session_processes.py`。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..models import Conversation, SessionProcess
from .common import _json_dumps, _json_loads

TERMINAL_STATUSES = ("exited", "failed", "killed", "timeout", "interrupted")
NOTIFY_STATUSES = ("none", "pending", "delivered", "dismissed")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def process_to_dict(row: SessionProcess) -> dict:
    return {
        "id": row.id,
        "conv_id": row.conv_id,
        "kind": row.kind,
        "origin": row.origin,
        "command": row.command,
        "cwd": row.cwd or "",
        "pid": row.pid,
        "status": row.status,
        "exit_code": row.exit_code,
        "reason": row.reason,
        "error": row.error,
        "log_path": row.log_path,
        "output_bytes": int(row.output_bytes or 0),
        "owner_instance": row.owner_instance,
        "tab_id": row.tab_id,
        "started_at": _iso(row.started_at),
        "updated_at": _iso(row.updated_at),
        "finished_at": _iso(row.finished_at),
        "notify_status": row.notify_status,
        "notified_at": _iso(row.notified_at),
        "meta": _json_loads(row.meta) or {},
    }


def get_process(db: Session, process_id: str) -> SessionProcess | None:
    return db.get(SessionProcess, str(process_id or ""))


def upsert_process(
    db: Session,
    *,
    id: str,
    conv_id: int,
    kind: str = "terminal",
    origin: str = "manual",
    command: str = "",
    cwd: str = "",
    pid: int | None = None,
    status: str = "running",
    exit_code: int | None = None,
    reason: str | None = None,
    error: str | None = None,
    log_path: str | None = None,
    owner_instance: str | None = None,
    tab_id: str | None = None,
    notify_status: str = "none",
    meta: dict | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> SessionProcess:
    """注册（或重新注册仍存活的任务）：同 id 再次 register 时恢复成 running。"""
    now = datetime.now()
    row = db.get(SessionProcess, id)
    if row is None:
        row = SessionProcess(
            id=id,
            conv_id=int(conv_id),
            kind=kind,
            origin=origin,
            command=command,
            cwd=cwd,
            pid=pid,
            status=status,
            exit_code=exit_code,
            reason=reason,
            error=error,
            log_path=log_path,
            output_bytes=0,
            owner_instance=owner_instance,
            tab_id=tab_id,
            started_at=started_at or now,
            updated_at=now,
            finished_at=finished_at,
            notify_status=notify_status,
            meta=_json_dumps(meta) if meta is not None else None,
        )
        db.add(row)
    else:
        row.conv_id = int(conv_id)
        row.kind = kind
        row.origin = origin
        row.command = command
        row.cwd = cwd
        if pid is not None:
            row.pid = pid
        if log_path:
            row.log_path = log_path
        if owner_instance is not None:
            row.owner_instance = owner_instance
        if tab_id is not None:
            row.tab_id = tab_id
        row.status = status
        row.exit_code = exit_code
        row.reason = reason
        row.error = error
        row.finished_at = finished_at
        if started_at is not None:
            row.started_at = started_at
        row.notify_status = notify_status
        if status == "running":
            row.notified_at = None
        if meta is not None:
            row.meta = _json_dumps(meta)
        row.updated_at = now
    db.commit()
    db.refresh(row)
    return row


def touch_output(db: Session, process_id: str, output_bytes: int) -> None:
    row = db.get(SessionProcess, process_id)
    if row is None:
        return
    row.output_bytes = max(int(output_bytes or 0), int(row.output_bytes or 0))
    row.updated_at = datetime.now()
    db.commit()


def finish_process(
    db: Session,
    process_id: str,
    *,
    status: str,
    exit_code: int | None = None,
    reason: str | None = None,
    error: str | None = None,
    notify_status: str | None = None,
    meta: dict | None = None,
) -> tuple[SessionProcess | None, bool]:
    """写入终态：条件更新 WHERE status='running'，首个终态生效（幂等）。

    已终态时不再改状态/原因；若本次带 notify_status='delivered' 且行仍
    pending（例如 bash_output 之后才读到终态），补记 delivered。
    """
    now = datetime.now()
    values: dict = {
        "status": status,
        "exit_code": exit_code,
        "reason": reason,
        "error": error,
        "finished_at": now,
        "updated_at": now,
    }
    if notify_status is not None:
        values["notify_status"] = notify_status
        if notify_status == "delivered":
            values["notified_at"] = now
        elif notify_status == "pending":
            values["notified_at"] = None
    result = db.execute(
        update(SessionProcess)
        .where(SessionProcess.id == str(process_id))
        .where(SessionProcess.status == "running")
        .values(**values)
    )
    applied = (result.rowcount or 0) > 0
    if not applied and notify_status == "delivered":
        db.execute(
            update(SessionProcess)
            .where(SessionProcess.id == str(process_id))
            .where(SessionProcess.status != "running")
            .where(SessionProcess.notify_status == "pending")
            .values(notify_status="delivered", notified_at=now, updated_at=now)
        )
    row = db.get(SessionProcess, str(process_id))
    if row is not None and meta and applied:
        merged = _json_loads(row.meta) or {}
        if isinstance(merged, dict):
            merged.update(meta)
            row.meta = _json_dumps(merged)
    db.commit()
    if row is not None:
        db.refresh(row)
    return row, applied


def mark_delivered(db: Session, process_ids: list[str]) -> int:
    ids = [str(i) for i in (process_ids or []) if i]
    if not ids:
        return 0
    now = datetime.now()
    result = db.execute(
        update(SessionProcess)
        .where(SessionProcess.id.in_(ids))
        .where(SessionProcess.notify_status == "pending")
        .values(notify_status="delivered", notified_at=now, updated_at=now)
    )
    db.commit()
    return int(result.rowcount or 0)


def mark_dismissed(db: Session, process_id: str) -> SessionProcess | None:
    row = db.get(SessionProcess, str(process_id or ""))
    if row is None:
        return None
    if row.notify_status == "pending":
        row.notify_status = "dismissed"
        row.notified_at = datetime.now()
        row.updated_at = datetime.now()
        db.commit()
        db.refresh(row)
    return row


def list_processes(
    db: Session,
    *,
    conv_id: int | None = None,
    status: str | None = None,
    pending_only: bool = False,
    kind: str | None = None,
    limit: int = 100,
) -> list[SessionProcess]:
    stmt = select(SessionProcess)
    if conv_id is not None:
        stmt = stmt.where(SessionProcess.conv_id == int(conv_id))
    if status:
        stmt = stmt.where(SessionProcess.status == status)
    if kind:
        stmt = stmt.where(SessionProcess.kind == kind)
    if pending_only:
        stmt = stmt.where(SessionProcess.notify_status == "pending")
    stmt = stmt.order_by(SessionProcess.started_at.desc(), SessionProcess.id.desc())
    return list(db.execute(stmt.limit(max(1, min(int(limit or 100), 500)))).scalars().all())


def pending_notices(
    db: Session,
    conv_id: int,
    *,
    limit: int = 5,
    since_days: int = 30,
) -> list[SessionProcess]:
    stmt = select(SessionProcess).where(
        SessionProcess.conv_id == int(conv_id),
        SessionProcess.notify_status == "pending",
        SessionProcess.finished_at.is_not(None),
    )
    if since_days and since_days > 0:
        cutoff = datetime.now() - timedelta(days=int(since_days))
        stmt = stmt.where(SessionProcess.finished_at >= cutoff)
    stmt = stmt.order_by(
        SessionProcess.finished_at.desc(), SessionProcess.started_at.desc()
    ).limit(max(1, int(limit or 5)))
    return list(db.execute(stmt).scalars().all())


def count_running_terminal(
    db: Session, conv_id: int, exclude_id: str | None = None
) -> int:
    rows = (
        db.execute(
            select(SessionProcess.id).where(
                SessionProcess.conv_id == int(conv_id),
                SessionProcess.kind == "terminal",
                SessionProcess.status == "running",
            )
        )
        .scalars()
        .all()
    )
    return sum(1 for rid in rows if rid != exclude_id)


def list_running_rows(db: Session) -> list[SessionProcess]:
    stmt = (
        select(SessionProcess)
        .where(SessionProcess.status == "running")
        .order_by(SessionProcess.started_at.desc())
    )
    return list(db.execute(stmt).scalars().all())


def list_running_with_titles(db: Session) -> list[tuple[SessionProcess, str | None]]:
    stmt = (
        select(SessionProcess, Conversation.title)
        .outerjoin(Conversation, Conversation.id == SessionProcess.conv_id)
        .where(SessionProcess.status == "running")
        .order_by(SessionProcess.started_at.desc())
    )
    return [(row[0], row[1]) for row in db.execute(stmt).all()]


def reconcile_terminal(
    db: Session, instance_id: str, alive_ids: list[str]
) -> list[SessionProcess]:
    """把不属于当前实例或已不在存活列表里的 terminal running 行标 interrupted。

    owner_instance == instance_id 且在 alive_ids 中 → 保持 running（同一次
    Electron 启动期间的渲染层重载）；其余一并标记 unexpected_exit。
    """
    alive = {str(i) for i in (alive_ids or []) if i}
    rows = (
        db.execute(
            select(SessionProcess).where(
                SessionProcess.kind == "terminal",
                SessionProcess.status == "running",
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now()
    marked: list[SessionProcess] = []
    for row in rows:
        if row.owner_instance == instance_id and row.id in alive:
            continue
        result = db.execute(
            update(SessionProcess)
            .where(SessionProcess.id == row.id)
            .where(SessionProcess.status == "running")
            .values(
                status="interrupted",
                reason="unexpected_exit",
                finished_at=now,
                updated_at=now,
                notify_status="pending",
            )
        )
        if (result.rowcount or 0) > 0:
            marked.append(row)
    db.commit()
    for row in marked:
        db.refresh(row)
    return marked


def interrupt_running(
    db: Session,
    *,
    instance_id: str | None = None,
    ids: list[str] | None = None,
    reason: str = "app_quit",
) -> list[SessionProcess]:
    """主动退出/打断：把匹配的 running 行置 interrupted（通知 pending）。"""
    id_set = {str(i) for i in (ids or []) if i}
    rows = list_running_rows(db)
    now = datetime.now()
    marked: list[SessionProcess] = []
    for row in rows:
        if instance_id and row.owner_instance and row.owner_instance != instance_id:
            continue
        if id_set and row.id not in id_set:
            continue
        result = db.execute(
            update(SessionProcess)
            .where(SessionProcess.id == row.id)
            .where(SessionProcess.status == "running")
            .values(
                status="interrupted",
                reason=reason,
                finished_at=now,
                updated_at=now,
                notify_status="pending",
            )
        )
        if (result.rowcount or 0) > 0:
            marked.append(row)
    db.commit()
    for row in marked:
        db.refresh(row)
    return marked


def mark_stale_bash_bg(db: Session, reason: str = "backend_restart") -> list[SessionProcess]:
    """后端启动对账：内存 _BG_JOBS 已空，遗留 running 的 bash_bg 行不可能再读。"""
    rows = (
        db.execute(
            select(SessionProcess).where(
                SessionProcess.kind == "bash_bg",
                SessionProcess.status == "running",
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now()
    marked: list[SessionProcess] = []
    for row in rows:
        result = db.execute(
            update(SessionProcess)
            .where(SessionProcess.id == row.id)
            .where(SessionProcess.status == "running")
            .values(
                status="interrupted",
                reason=reason,
                finished_at=now,
                updated_at=now,
                notify_status="pending",
            )
        )
        if (result.rowcount or 0) > 0:
            marked.append(row)
    db.commit()
    for row in marked:
        db.refresh(row)
    return marked


def delete_processes_for_conversation(db: Session, conv_id: int) -> int:
    from sqlalchemy import delete

    result = db.execute(
        delete(SessionProcess).where(SessionProcess.conv_id == int(conv_id))
    )
    db.commit()
    return int(result.rowcount or 0)


def prune_old_rows(
    db: Session,
    *,
    keep_per_conv: int = 50,
    retention_days: int = 30,
    now: datetime | None = None,
) -> int:
    """保留策略：删除超过天数的终态行 + 每会话仅保留最近 keep_per_conv 条终态。

    pending 通知的行不受 keep_per_conv 限制（避免用户没看到就被清掉），
    但超过保留天数（默认 30 天）仍会清理。返回删除行数。
    """
    from sqlalchemy import delete

    now = now or datetime.now()
    removed = 0
    if retention_days and retention_days > 0:
        cutoff = now - timedelta(days=int(retention_days))
        result = db.execute(
            delete(SessionProcess).where(
                SessionProcess.status != "running",
                SessionProcess.finished_at.is_not(None),
                SessionProcess.finished_at < cutoff,
            )
        )
        removed += int(result.rowcount or 0)
    if keep_per_conv and keep_per_conv > 0:
        conv_ids = (
            db.execute(
                select(SessionProcess.conv_id)
                .where(SessionProcess.status != "running")
                .distinct()
            )
            .scalars()
            .all()
        )
        for conv_id in conv_ids:
            rows = (
                db.execute(
                    select(SessionProcess)
                    .where(
                        SessionProcess.conv_id == conv_id,
                        SessionProcess.status != "running",
                    )
                    .order_by(SessionProcess.finished_at.desc(), SessionProcess.id.desc())
                )
                .scalars()
                .all()
            )
            stale = [
                r.id
                for r in rows[int(keep_per_conv):]
                if r.notify_status != "pending"
            ]
            if stale:
                result = db.execute(
                    delete(SessionProcess).where(SessionProcess.id.in_(stale))
                )
                removed += int(result.rowcount or 0)
    db.commit()
    return removed

"""会话交接状态回写（独立短会话）。

挂起 / 恢复入口跨段调用：请求级 Session 可能在后台线程或挂起
期间关闭、或处于失败事务，状态一律用独立 `SessionLocal` 写（与 todos 工具
同一约定，见「并行工具访问 DB 必须用独立短会话」）。非交接子会话
（`handoff_kind != 'task'`）静默跳过，调用方无需先判断。

finalize 收尾不走本函数：请求级会话此时常持有未提交写事务（学习闭环 flush-only
等），SQLite 单写者下独立连接会等满 busy_timeout 后报 database is locked；
finalize 直接用同会话 `repo.set_handoff_status(db, ...)` 提交（见 nodes/finalize.py）。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def mark_handoff_status(
    conv_id: int | None,
    status: str,
    *,
    recap: str | None = None,
    run_id: int | None = None,
) -> bool:
    """把会话（若是交接子会话）的状态写成 status；非交接会话返回 False。"""
    if conv_id is None:
        return False
    try:
        from .db.database import SessionLocal, db_ready

        if not db_ready or SessionLocal is None:
            return False
        from .db import repository as repo

        db = SessionLocal()
        try:
            if repo.get_handoff_child(db, conv_id) is None:
                return False
            return repo.set_handoff_status(
                db, conv_id, status, recap=recap, run_id=run_id
            )
        finally:
            db.close()
    except Exception as exc:
        logger.warning(
            "交接状态回写失败（conv=%s status=%s）：%s", conv_id, status, exc
        )
        return False

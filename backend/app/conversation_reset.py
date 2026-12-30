"""会话上下文附属状态统一清理入口（P2-13）。

rewind（消息级回退）、rollback（时间线回滚）、fork（新分支初始化）与
delete（删除会话）各自维护的派生状态很容易漏项——历史 bug：rewind 只清
滚动摘要与 todos，没清 `trajectory_summary_{conv}`，回退后下一轮仍把
「已删除未来」的过程摘要注入上下文。所有清理集中在此，调用方只选模式：

- ``rewind``  ：条件重置滚动摘要（边界由 ref_id 给出）、清 todos / 轨迹摘要 /
  挂起决策快照 / 工具面基线 / 交接 recap，并把待投递进程通知标记已读；
- ``rollback``：无条件清滚动摘要 / 轨迹摘要 / 挂起快照 / 工具面基线 / 交接
  recap，待投递进程通知标记已读；todos 由回滚重建，不在这里清；
- ``fork``    ：新分支初始化（只清新会话上的残留派生状态，不动源会话）；
- ``delete``  ：会话已删除后的残留清理（app_meta 键 + 进程登记行与日志目录）。

任何单项失败只记日志不抛出——清理是收尾辅助，不能回滚主流程。
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from .db import repository as repo

logger = logging.getLogger(__name__)


def _conv_meta_keys(conv_id: int) -> list[str]:
    from .agent.nodes.tools import _INTERRUPT_SNAPSHOT_META_PREFIX
    from .todos import META_PREFIX as TODOS_PREFIX
    from .trajectory import _meta_key as trajectory_key

    return [
        f"{TODOS_PREFIX}{conv_id}",
        trajectory_key(conv_id),
        f"{_INTERRUPT_SNAPSHOT_META_PREFIX}{conv_id}",
        f"tool_surface:{conv_id}",
    ]


def _dismiss_pending_notices(db: Session, conv_id: int) -> int:
    """把该会话待投递的进程通知标记为已投递（避免回退后注入已删除未来的通知）。"""
    try:
        from .session_processes import deliver_process_notices

        rows = repo.list_pending_process_notices(
            db, conv_id, limit=200, since_days=30
        )
        ids = [getattr(r, "id", None) for r in rows]
        ids = [i for i in ids if i]
        if not ids:
            return 0
        return int(deliver_process_notices(db, ids) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理待投递进程通知失败（conv=%s）：%s", conv_id, exc)
        try:
            db.rollback()
        except Exception:
            pass
        return 0


def reset_conversation_context(
    db: Session | None,
    conversation_id: int | None,
    *,
    mode: str = "rewind",
    settings=None,
    ref_id: int | None = None,
) -> dict:
    """统一清理会话派生上下文状态；返回每项处理结果。"""
    result = {
        "mode": mode,
        "summary_reset": False,
        "todos_cleared": False,
        "trajectory_cleared": False,
        "meta_removed": [],
        "pending_notices_dismissed": 0,
        "handoff_recap_cleared": False,
        "process_data_cleared": False,
    }
    if db is None or not conversation_id:
        return result
    conv_id = int(conversation_id)

    # 1) 滚动摘要
    try:
        if mode == "rewind":
            if ref_id is not None:
                result["summary_reset"] = bool(
                    repo.reset_summary_if_stale(db, conv_id, ref_id)
                )
            else:
                repo.clear_summary(db, conv_id)
                result["summary_reset"] = True
        elif mode in ("rollback", "delete", "fork"):
            repo.clear_summary(db, conv_id)
            result["summary_reset"] = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理滚动摘要失败（conv=%s mode=%s）：%s", conv_id, mode, exc)

    # 2) 轨迹摘要 / todos / 挂起快照 / 工具面基线（app_meta）
    keys = _conv_meta_keys(conv_id)
    if mode == "rollback":
        # 回滚后 todos 由检查点重建，不动 todos 键
        from .todos import META_PREFIX as TODOS_PREFIX

        keys = [k for k in keys if not k.startswith(TODOS_PREFIX)]
    elif mode == "fork":
        # 新分支：只清空摘要边界等，不写空 meta 行
        from .todos import META_PREFIX as TODOS_PREFIX
        from .trajectory import _meta_key as trajectory_key

        keys = [trajectory_key(conv_id)]
    try:
        from .trajectory import clear_trajectory_summary

        if mode in ("rewind", "rollback", "delete"):
            clear_trajectory_summary(db, conv_id)
            result["trajectory_cleared"] = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理轨迹摘要失败（conv=%s mode=%s）：%s", conv_id, mode, exc)
    for key in keys:
        try:
            if repo.delete_meta(db, key):
                result["meta_removed"].append(key)
                if key.startswith("todos_"):
                    result["todos_cleared"] = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理会话元数据失败（conv=%s key=%s）：%s", conv_id, key, exc)
            try:
                db.rollback()
            except Exception:
                pass

    # 3) 进程通知 / 进程登记
    if mode == "delete":
        try:
            from .session_processes import cleanup_conversation_process_data

            cleanup_conversation_process_data(db, settings, conv_id)
            result["process_data_cleared"] = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理会话进程数据失败（conv=%s）：%s", conv_id, exc)
    elif mode in ("rewind", "rollback"):
        result["pending_notices_dismissed"] = _dismiss_pending_notices(db, conv_id)

    # 4) 交接 recap（回退/回滚后旧 recap 与已回退消息矛盾）
    if mode in ("rewind", "rollback"):
        try:
            result["handoff_recap_cleared"] = bool(
                repo.clear_handoff_recap(db, conv_id)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理交接 recap 失败（conv=%s）：%s", conv_id, exc)
            try:
                db.rollback()
            except Exception:
                pass
    return result

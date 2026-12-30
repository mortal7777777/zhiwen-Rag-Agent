"""存储统计与保留策略：磁盘/分类占用 + 按天数清理缓存与历史数据。

- storage_report()：分类占用（data / data_versions / meta / logs / backups /
  OpenSearch / MySQL）+ 磁盘余量 + 当前保留配置；
- apply_retention()：按 retention_*_days 清理 traces、ocr_cache、agent_runs、
  conversations、tool_results（0=关闭；dry_run 只统计不删除）；
- start_retention_loop()：进程内每日执行一次（启动 10 分钟后首跑）。

清理只碰「可再生成/历史」数据：文档、版本归档、备份、OpenSearch 物理索引
不在自动清理范围内（版本归档与备份由用户手工管理）。
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from datetime import datetime, timedelta
from pathlib import Path

from .runtime_config import effective_or

logger = logging.getLogger(__name__)

# 保留项 → (可调键, config 兜底值)。0 表示不自动清理。
RETENTION_TARGETS = {
    "traces": ("retention_traces_days", 30),
    "ocr_cache": ("retention_ocr_cache_days", 30),
    "agent_runs": ("retention_agent_runs_days", 90),
    "conversations": ("retention_conversations_days", 0),
}


def _dir_stats(path: Path) -> tuple[int, int]:
    """递归统计目录字节数与文件数；不可读条目跳过。"""
    total = 0
    files = 0
    if not path.exists():
        return 0, 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += (Path(root) / name).stat().st_size
                files += 1
            except OSError:
                continue
    return total, files


def _file_stats(path: Path) -> tuple[int, int]:
    try:
        return (path.stat().st_size, 1) if path.is_file() else (0, 0)
    except OSError:
        return 0, 0


def disk_usage(settings) -> dict | None:
    """data 所在文件系统的总量/已用/可用（失败时回退 meta 目录）。"""
    for candidate in (Path(settings.data_dir), Path(settings.meta_dir)):
        try:
            usage = shutil.disk_usage(candidate)
        except OSError:
            continue
        percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
        return {
            "path": str(candidate),
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "percent": percent,
        }
    return None


def _opensearch_store_bytes(settings) -> int | None:
    """ZhiWen 自有索引占用（zhiwen* 主分片 store 大小）。"""
    try:
        from .extensions import resolve_opensearch_url
        from .network import make_local_client

        url = resolve_opensearch_url(settings).rstrip("/") + "/_stats/store"
        with make_local_client(timeout=3.0) as client:
            response = client.get(url)
            response.raise_for_status()
            data = response.json()
        total = 0
        for name, item in (data.get("indices") or {}).items():
            if not name.startswith("zhiwen"):
                continue
            store = ((item.get("total") or {}).get("store") or {})
            total += int(store.get("size_in_bytes") or 0)
        return total
    except Exception:  # noqa: BLE001 - 面板允许依赖不可用
        return None


def _mysql_store_bytes() -> int | None:
    """MySQL 当前库 data+index 大小；SQLite/未连接返回 None。"""
    try:
        from sqlalchemy import text

        from .db.database import db_ready, engine

        if not db_ready or engine is None or engine.dialect.name != "mysql":
            return None
        with engine.connect() as conn:
            value = conn.execute(
                text(
                    "SELECT COALESCE(SUM(data_length + index_length), 0) "
                    "FROM information_schema.tables WHERE table_schema = DATABASE()"
                )
            ).scalar()
        return int(value or 0)
    except Exception:  # noqa: BLE001
        return None


def _retention_days(settings, key: str, fallback: int) -> int:
    try:
        return max(0, int(effective_or(settings, key, fallback) or 0))
    except (TypeError, ValueError):
        return fallback


def retention_config(settings) -> dict:
    return {
        name: _retention_days(settings, key, fallback)
        for name, (key, fallback) in RETENTION_TARGETS.items()
    }


def storage_report(settings) -> dict:
    """磁盘与分类占用快照（供「维护」设置页与 doctor 使用）。"""
    from .extensions import resolve_opensearch_url
    from .logging_config import LOG_FILE

    data = Path(settings.data_dir)
    meta = Path(settings.meta_dir)
    categories: list[dict] = []

    def add(key: str, label: str, path: Path, *, include_missing: bool = True) -> tuple[int, int]:
        size, files = _dir_stats(path)
        if not include_missing and not path.exists():
            return size, files
        categories.append(
            {"key": key, "label": label, "path": str(path), "bytes": size, "files": files}
        )
        return size, files

    add("data", "文档数据", data)
    try:
        from .rag.versioning import versions_dir

        add("data_versions", "历史版本归档", versions_dir(settings), include_missing=False)
    except Exception:  # noqa: BLE001 - data_dir 位于盘根等异常场景
        pass
    meta_bytes, _meta_files = add("meta", "元数据（账本/缓存/快照）", meta)
    add("logs", "应用日志", Path(LOG_FILE).parent, include_missing=False)
    add("backups", "本机备份", meta.parent / "backups", include_missing=False)

    categories.append(
        {
            "key": "opensearch",
            "label": "OpenSearch 索引",
            "path": resolve_opensearch_url(settings),
            "bytes": _opensearch_store_bytes(settings),
            "files": None,
        }
    )
    categories.append(
        {
            "key": "mysql",
            "label": "MySQL 数据库",
            "path": "",
            "bytes": _mysql_store_bytes(),
            "files": None,
        }
    )

    traces_bytes, traces_files = _dir_stats(meta / "traces")
    ocr_bytes, ocr_files = _dir_stats(meta / "ocr_cache")
    checkpoints_bytes, checkpoints_files = _file_stats(meta / "checkpoints.sqlite")
    other_bytes = max(meta_bytes - traces_bytes - ocr_bytes - checkpoints_bytes, 0)
    meta_breakdown = [
        {"key": "traces", "label": "运行轨迹", "bytes": traces_bytes, "files": traces_files},
        {"key": "ocr_cache", "label": "OCR 页缓存", "bytes": ocr_bytes, "files": ocr_files},
        {"key": "checkpoints", "label": "原生检查点", "bytes": checkpoints_bytes, "files": checkpoints_files},
        {"key": "meta_other", "label": "索引账本/任务/解析报告", "bytes": other_bytes, "files": None},
    ]

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "disk": disk_usage(settings),
        "categories": categories,
        "meta_breakdown": meta_breakdown,
        "retention": retention_config(settings),
    }


def _newest_mtime(path: Path) -> float:
    """文件取自身 mtime；目录取内部最新文件的 mtime（避免目录新建时间误导）。"""
    try:
        if path.is_file():
            return path.stat().st_mtime
    except OSError:
        return 0.0
    newest = 0.0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                newest = max(newest, (Path(root) / name).stat().st_mtime)
            except OSError:
                continue
    return newest


def _purge_entries(directory: Path, cutoff_ts: float, *, depth: int, dry_run: bool) -> dict:
    """删除 mtime 早于 cutoff 的条目（depth=1 直接子项；depth=2 子目录内条目）。"""
    removed_files = 0
    removed_bytes = 0
    if not directory.is_dir():
        return {"files": 0, "bytes": 0}
    try:
        level1 = list(directory.iterdir())
    except OSError:
        return {"files": 0, "bytes": 0}
    entries: list[Path] = []
    if depth <= 1:
        entries = level1
    else:
        for parent in level1:
            if not parent.is_dir():
                continue
            try:
                entries.extend(list(parent.iterdir()))
            except OSError:
                continue
    for entry in entries:
        try:
            if _newest_mtime(entry) >= cutoff_ts:
                continue
            if entry.is_dir():
                size, files = _dir_stats(entry)
                if not dry_run:
                    shutil.rmtree(entry)
            else:
                size, files = entry.stat().st_size, 1
                if not dry_run:
                    entry.unlink()
            removed_files += files
            removed_bytes += size
        except OSError as exc:
            logger.warning("清理 %s 失败：%s", entry, exc)
    return {"files": removed_files, "bytes": removed_bytes}


def _count_rows(db, model, condition) -> int:
    from sqlalchemy import func, select

    return int(db.execute(select(func.count()).select_from(model).where(condition)).scalar() or 0)


def _apply_db_retention(settings, db, *, dry_run: bool, now: datetime, result: dict) -> None:
    from sqlalchemy import delete, select

    from .db.models import AgentRun, Conversation, Message

    days = _retention_days(settings, *RETENTION_TARGETS["agent_runs"])
    if days > 0:
        cutoff = now - timedelta(days=days)
        rows = _count_rows(db, AgentRun, AgentRun.created_at < cutoff)
        if not dry_run and rows:
            db.execute(delete(AgentRun).where(AgentRun.created_at < cutoff))
        result["agent_runs"] = {"days": days, "rows": rows}

    days = _retention_days(settings, *RETENTION_TARGETS["conversations"])
    if days > 0:
        cutoff = now - timedelta(days=days)
        ids = [
            row[0]
            for row in db.execute(
                select(Conversation.id).where(Conversation.updated_at < cutoff)
            ).all()
        ]
        if ids and not dry_run:
            try:
                from .learning.cleanup import cleanup_conversation_learning

                for cid in ids:
                    cleanup_conversation_learning(db, int(cid))
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"conversations_learning: {exc}")
            db.execute(delete(Message).where(Message.conversation_id.in_(ids)))
            db.execute(delete(AgentRun).where(AgentRun.conversation_id.in_(ids)))
            db.execute(delete(Conversation).where(Conversation.id.in_(ids)))
        result["conversations"] = {"days": days, "rows": len(ids)}

    if not dry_run:
        db.commit()

    # 学习闭环维护：到期 stale/dormant、asked 过期、保留策略清理（records/actions/practice_events）
    try:
        from .cognition.store import get_store
        from .learning.cleanup import apply_learning_maintenance

        result["learning"] = apply_learning_maintenance(
            settings, get_store(settings), db, now=now, dry_run=dry_run
        )
        if not dry_run:
            db.commit()
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"learning: {exc}")
        result["learning"] = {"skipped": str(exc)[:200]}
        if not dry_run:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass

    # 会话进程登记（桌面终端 / 后台任务）：默认保留 30 天、每会话最近 50 条终态，
    # 并清理不再被登记引用的日志文件（会话删除/过期后的残留）。
    if not dry_run:
        try:
            from .session_processes import apply_process_retention

            result["session_processes"] = apply_process_retention(
                db, settings, retention_days=30, keep_per_conv=50
            )
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"session_processes: {exc}")
            result["session_processes"] = {"rows": 0, "files": 0}


def apply_retention(
    settings,
    db=None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """执行（或预览）保留策略；返回各类删除计数。"""
    now = now or datetime.now()
    result: dict = {
        "dry_run": dry_run,
        "executed_at": now.isoformat(timespec="seconds"),
        "db_connected": db is not None,
        "errors": [],
    }
    meta = Path(settings.meta_dir)

    for name, subdir, depth in (
        ("traces", "traces", 1),
        ("ocr_cache", "ocr_cache", 2),
    ):
        key, fallback = RETENTION_TARGETS[name]
        days = _retention_days(settings, key, fallback)
        if days <= 0:
            result[name] = {"days": 0, "files": 0, "bytes": 0}
            continue
        cutoff_ts = (now - timedelta(days=days)).timestamp()
        try:
            stats = _purge_entries(meta / subdir, cutoff_ts, depth=depth, dry_run=dry_run)
            result[name] = {"days": days, **stats}
        except Exception as exc:  # noqa: BLE001 - 单类失败不影响其他
            result["errors"].append(f"{name}: {exc}")
            result[name] = {"days": days, "files": 0, "bytes": 0}

    # 大工具输出落盘文件（data_dir/tool_results/<conv>/<call_id>.txt|json）：
    # 沿用运行轨迹保留天数（retention_traces_days），0=不自动清理。
    tool_days = _retention_days(settings, *RETENTION_TARGETS["traces"])
    if tool_days <= 0:
        result["tool_results"] = {"days": 0, "files": 0, "bytes": 0}
    else:
        cutoff_ts = (now - timedelta(days=tool_days)).timestamp()
        try:
            stats = _purge_entries(
                Path(settings.data_dir) / "tool_results",
                cutoff_ts,
                depth=2,
                dry_run=dry_run,
            )
            result["tool_results"] = {"days": tool_days, **stats}
        except Exception as exc:  # noqa: BLE001 - 单类失败不影响其他
            result["errors"].append(f"tool_results: {exc}")
            result["tool_results"] = {"days": tool_days, "files": 0, "bytes": 0}

    # 权限审计 JSONL 与工作区 pre-image 快照：沿用运行轨迹保留天数（0=不清理）
    if tool_days <= 0:
        result["audit"] = {"days": 0, "files": 0, "bytes": 0}
        result["workspace_backup"] = {"days": 0, "files": 0, "bytes": 0}
    else:
        try:
            from .permission.audit import purge_audit
            from .permission.snapshot import purge_workspace_backups

            result["audit"] = purge_audit(
                settings, tool_days, now=now, dry_run=dry_run
            )
            result["workspace_backup"] = purge_workspace_backups(
                settings, tool_days, now=now, dry_run=dry_run
            )
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"permission_artifacts: {exc}")

    if db is not None:
        try:
            _apply_db_retention(settings, db, dry_run=dry_run, now=now, result=result)
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"db: {exc}")
            if not dry_run:
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
    else:
        result["agent_runs"] = {"days": 0, "rows": 0, "skipped": "数据库未连接"}
        result["conversations"] = {"days": 0, "rows": 0, "skipped": "数据库未连接"}

    return result


def start_retention_loop(
    settings,
    stop_event: threading.Event,
    *,
    first_delay_s: float = 600.0,
    interval_s: float = 86400.0,
) -> threading.Thread:
    """后台每日执行保留策略（首跑延迟 10 分钟，避免与启动预热抢 IO）。"""

    def _run() -> None:
        if stop_event.wait(first_delay_s):
            return
        while not stop_event.is_set():
            db = None
            try:
                from .db import db_ready
                from .db.database import SessionLocal

                if db_ready and SessionLocal is not None:
                    db = SessionLocal()
                result = apply_retention(settings, db=db)
                logger.info(
                    "保留策略执行完成：traces=%s ocr_cache=%s agent_runs=%s conversations=%s errors=%s",
                    result.get("traces"),
                    result.get("ocr_cache"),
                    result.get("agent_runs"),
                    result.get("conversations"),
                    result.get("errors"),
                )
            except Exception as exc:  # noqa: BLE001 - 后台任务失败不阻断服务
                logger.warning("保留策略执行失败：%s", exc)
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:  # noqa: BLE001
                        pass
            if stop_event.wait(interval_s):
                return

    thread = threading.Thread(target=_run, name="retention-cleanup", daemon=True)
    thread.start()
    return thread

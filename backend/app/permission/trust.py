"""工作区信任状态（权限模型 v2 · Phase 0 §5.1 / C5）。

- 存储：app_meta 键 `workspace_trust`（JSON：{normcase_real_path: {path, trusted_at}}），
  位于工作区外（DB），agent 的工具无法读写；
- 未信任工作区：只允许只读/检索；写文件与命令需要用户显式点击「信任此工作区」；
- 进程内缓存一份；DB 不可用（未初始化/测试环境）时视为全部未信任（安全默认）；
  测试或设置页写入通过 `trust_workspace(None, settings, path)` 只更新进程内状态。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

from ..db import repository as repo

logger = logging.getLogger(__name__)

META_KEY = "workspace_trust"

_lock = threading.Lock()
# None = 尚未从 DB 加载；{} = 已加载且为空
_cache: dict[str, dict] | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("workspace_trust 解析失败：%s", exc)
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            out[str(key)] = value
    return out


def _load_from_db() -> dict:
    try:
        from ..db.database import SessionLocal, db_ready

        if not db_ready or SessionLocal is None:
            return {}
        session = SessionLocal()
        try:
            raw = repo.get_meta(session, META_KEY)
        finally:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        return _parse(raw)
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取工作区信任状态失败：%s", exc)
        return {}


def _snapshot() -> dict:
    global _cache
    with _lock:
        if _cache is None:
            _cache = _load_from_db()
        return dict(_cache)


def reset_trust_cache() -> None:
    """清空进程内缓存（测试/重新加载用）。"""
    global _cache
    with _lock:
        _cache = None


def workspace_key(path) -> str:
    from .paths import canonical_path

    return canonical_path(path)


def is_default_workspace(settings, workspace) -> bool:
    """是否为默认工作区（data_dir/agent_workspace，工具隔离目录，无需用户信任）。"""
    if settings is None or workspace is None or not str(workspace).strip():
        return False
    try:
        from .paths import canonical_path, default_workspace

        return canonical_path(workspace) == canonical_path(default_workspace(settings))
    except Exception:  # noqa: BLE001
        return False


def is_workspace_trusted(settings, workspace) -> bool:
    """该工作区是否已被用户信任（真实路径匹配）；日常档不要求信任。"""
    if workspace is None or not str(workspace).strip():
        return False
    from .profile import strict_mode_enabled

    if not strict_mode_enabled(settings):
        return True
    try:
        key = workspace_key(workspace)
    except Exception:  # noqa: BLE001
        return False
    return key in _snapshot()


def list_trusted_workspaces() -> list[dict]:
    """已信任工作区列表（按路径排序）。"""
    items = []
    for key, entry in _snapshot().items():
        items.append(
            {
                "key": key,
                "path": str(entry.get("path") or key),
                "trusted_at": str(entry.get("trusted_at") or ""),
            }
        )
    items.sort(key=lambda item: item["path"].lower())
    return items


def trust_workspace(db, settings, workspace) -> dict:
    """信任一个工作区（写 app_meta + 更新缓存）。目录不存在/非法根抛 ValueError。"""
    global _cache
    from .paths import forbidden_workspace_root_reason, real_path, unsafe_path_shape

    raw = str(workspace or "").strip().strip('"')
    if not raw:
        raise ValueError("缺少工作区路径")
    shape = unsafe_path_shape(raw)
    if shape:
        raise ValueError(shape)
    reason = forbidden_workspace_root_reason(raw)
    if reason:
        raise ValueError(reason)
    p = real_path(raw)
    if not p.is_dir():
        raise ValueError(f"工作区目录不存在：{raw}")
    key = workspace_key(p)
    entry = {"path": str(p), "trusted_at": _now_iso()}
    with _lock:
        current = dict(_cache) if _cache is not None else _load_from_db()
        current[key] = entry
        if db is not None:
            repo.set_meta(db, META_KEY, json.dumps(current, ensure_ascii=False))
        _cache = current
    return {"key": key, **entry}


def untrust_workspace(db, workspace) -> bool:
    """撤销工作区信任；返回是否原本存在。"""
    global _cache
    raw = str(workspace or "").strip().strip('"')
    if not raw:
        return False
    try:
        key = workspace_key(raw)
    except Exception:  # noqa: BLE001
        return False
    with _lock:
        current = dict(_cache) if _cache is not None else _load_from_db()
        existed = current.pop(key, None) is not None
        if existed and db is not None:
            repo.set_meta(db, META_KEY, json.dumps(current, ensure_ascii=False))
        if existed:
            _cache = current
    return existed

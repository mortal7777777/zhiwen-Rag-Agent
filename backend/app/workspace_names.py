"""工作区正式名称（用户可改；默认取文件夹名）。

存储：app_meta 键 ``workspace_names``（JSON：{规范路径键: {name, path, updated_at}}）。
- 工作区身份仍是会话的 ``project_dir`` 路径；名称只是显示/搜索用的正式标签；
- 留空名称 = 清除自定义，恢复文件夹 basename；
- 会话搜索（标题 / 工作区 / 正文）同时匹配自定义名称与默认目录名。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from .db.models import AppMeta, Conversation
from .permission.paths import canonical_path, real_path

logger = logging.getLogger(__name__)

META_KEY = "workspace_names"
MAX_NAME_LEN = 80
DEFAULT_WORKSPACE_NAME = "默认工作区"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def default_workspace_name(path: str | None) -> str:
    """默认正式名称：路径最后一段文件夹名；空路径 = 默认工作区。"""
    raw = str(path or "").strip()
    if not raw:
        return DEFAULT_WORKSPACE_NAME
    trimmed = raw.rstrip("\\/")
    index = max(trimmed.rfind("\\"), trimmed.rfind("/"))
    base = trimmed[index + 1 :] if index >= 0 else trimmed
    return base or raw


def _safe_key(path: str) -> str:
    try:
        return canonical_path(path)
    except Exception:  # noqa: BLE001 - 路径不可解析时退化为文本键
        return str(path or "").strip().replace("\\", "/").lower()


def normalize_workspace_name(name: str | None) -> str:
    """规范化显示名称：折叠空白、去首尾、限制长度；空串表示恢复默认。"""
    text = " ".join(str(name or "").split()).strip()
    if len(text) > MAX_NAME_LEN:
        text = text[:MAX_NAME_LEN].strip()
    return text


def load_names_map(db) -> dict[str, dict]:
    """读取自定义名称表（{规范键: {name, path, updated_at}}）；DB 异常时返回空表。"""
    if db is None:
        return {}
    try:
        row = db.get(AppMeta, META_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取工作区名称失败：%s", exc)
        return {}
    if row is None or not row.value:
        return {}
    try:
        data = json.loads(row.value)
    except Exception:  # noqa: BLE001
        logger.warning("workspace_names 解析失败，已忽略")
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for key, value in data.items():
        if isinstance(value, dict) and str(value.get("name") or "").strip():
            out[str(key)] = {
                "name": normalize_workspace_name(value.get("name")),
                "path": str(value.get("path") or ""),
                "updated_at": str(value.get("updated_at") or ""),
            }
    return out


def _save_names_map(db, mapping: dict[str, dict]) -> None:
    row = db.get(AppMeta, META_KEY)
    payload = json.dumps(mapping, ensure_ascii=False)
    if row is None:
        db.add(AppMeta(key=META_KEY, value=payload))
    else:
        row.value = payload
    db.commit()


def resolved_workspace_name(path: str | None, names_map: dict[str, dict] | None) -> str:
    """按自定义名称表解析显示名；无自定义时用文件夹名。"""
    raw = str(path or "").strip()
    if not raw:
        return DEFAULT_WORKSPACE_NAME
    mapping = names_map or {}
    entry = mapping.get(_safe_key(raw))
    if entry and entry.get("name"):
        return str(entry["name"])
    return default_workspace_name(raw)


def save_workspace_name(db, path: str, name: str | None) -> dict:
    """设置/清除工作区正式名称。返回 {path, name, default_name, custom, key}。"""
    raw = str(path or "").strip().strip('"')
    if not raw:
        raise ValueError("缺少工作区路径")
    if "\x00" in raw or "\r" in raw or "\n" in raw:
        raise ValueError("工作区路径包含非法字符")
    try:
        key = canonical_path(raw)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"工作区路径无效：{exc}") from exc
    shown_path = str(real_path(raw))
    clean = normalize_workspace_name(name)
    mapping = load_names_map(db)
    if clean:
        mapping[key] = {
            "name": clean,
            "path": shown_path,
            "updated_at": _now_iso(),
        }
    else:
        mapping.pop(key, None)
    _save_names_map(db, mapping)
    return {
        "key": key,
        "path": shown_path,
        "name": clean or default_workspace_name(shown_path),
        "default_name": default_workspace_name(shown_path),
        "custom": bool(clean),
    }


def workspace_entries(db, settings=None) -> list[dict]:
    """已知工作区列表（会话 project_dir + 已信任 + 全局工作区 + 已保存名称）。

    同一规范路径合并为一项，path 优先取会话里的原始写法，便于前端直接匹配会话数据。
    """
    mapping = load_names_map(db)
    counts: dict[str, int] = {}
    canonical_paths: dict[str, str] = {}
    order: list[str] = []

    def remember(raw_path: str | None, *, count: int = 0, prefer: bool = False) -> None:
        raw = str(raw_path or "").strip()
        if not raw:
            return
        key = _safe_key(raw)
        if key not in canonical_paths or prefer:
            canonical_paths[key] = raw
        if key not in order:
            order.append(key)
        if count:
            counts[key] = counts.get(key, 0) + int(count)

    # 会话中的工作区（优先作为显示路径，计数用于排序参考）
    try:
        from sqlalchemy import func, select

        rows = db.execute(
            select(Conversation.project_dir, func.count(Conversation.id))
            .where(Conversation.project_dir.is_not(None))
            .group_by(Conversation.project_dir)
        ).all()
        for path, count in rows:
            remember(path, count=int(count or 0), prefer=True)
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取会话工作区失败：%s", exc)

    try:
        from .permission.trust import list_trusted_workspaces

        for item in list_trusted_workspaces():
            remember(item.get("path"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取已信任工作区失败：%s", exc)

    if settings is not None:
        try:
            from .runtime_config import effective

            configured = str(effective(settings, "tool_workspace") or "").strip()
            remember(configured)
        except Exception:  # noqa: BLE001
            pass

    for key, entry in mapping.items():
        remember(entry.get("path") or key)

    items: list[dict] = []
    try:
        from .permission.paths import canonical_path as _canon, default_workspace

        default_key = (
            _canon(default_workspace(settings)) if settings is not None else ""
        )
    except Exception:  # noqa: BLE001
        default_key = ""

    def _trusted(key: str, path: str) -> bool:
        try:
            if settings is None:
                return False
            from .permission.trust import is_workspace_trusted

            return bool(is_workspace_trusted(settings, path))
        except Exception:  # noqa: BLE001
            return False

    for key in order:
        path = canonical_paths[key]
        custom_entry = mapping.get(key)
        name = str(custom_entry.get("name")) if custom_entry else default_workspace_name(path)
        items.append(
            {
                "key": key,
                "path": path,
                "name": name,
                "default_name": default_workspace_name(path),
                "custom": bool(custom_entry),
                "conversation_count": counts.get(key, 0),
                "trusted": _trusted(key, path),
                "is_default": bool(default_key and key == default_key),
            }
        )
    items.sort(key=lambda item: (str(item["name"]).lower(), str(item["path"]).lower()))
    return items

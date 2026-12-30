"""会话导出：纯函数（JSON 载荷 / Markdown），API 层只负责取数与下载响应头。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

_ROLE_LABELS = {"user": "用户", "assistant": "助手", "tool": "工具", "system": "系统"}


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat(timespec="seconds")
    return str(value)


def _parse_json(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001 - 历史脏数据按原始字符串处理
        return raw


def conversation_payload(conv, messages: list[dict], *, include_tool: bool = False) -> dict:
    """单会话导出载荷；默认过滤 tool/system 行（含工具轨迹时保留）。"""
    out_messages: list[dict] = []
    for msg in messages:
        role = str(msg.get("role") or "")
        if not include_tool and role in ("tool", "system"):
            continue
        item = {
            "id": msg.get("id"),
            "role": role,
            "content": msg.get("content") or "",
            "created_at": _iso(msg.get("created_at")),
            "sources": _parse_json(msg.get("sources")),
        }
        if include_tool:
            item["tool_trace"] = _parse_json(msg.get("tool_trace"))
        out_messages.append(item)
    return {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "include_tool": bool(include_tool),
        "conversation": {
            "id": getattr(conv, "id", None) if not isinstance(conv, dict) else conv.get("id"),
            "title": getattr(conv, "title", None) if not isinstance(conv, dict) else conv.get("title"),
            "project_dir": getattr(conv, "project_dir", None)
            if not isinstance(conv, dict)
            else conv.get("project_dir"),
            "created_at": _iso(
                getattr(conv, "created_at", None) if not isinstance(conv, dict) else conv.get("created_at")
            ),
            "updated_at": _iso(
                getattr(conv, "updated_at", None) if not isinstance(conv, dict) else conv.get("updated_at")
            ),
        },
        "messages": out_messages,
    }


def _sources_line(sources: Any) -> str:
    if not isinstance(sources, list):
        return ""
    parts = []
    for item in sources:
        if not isinstance(item, dict):
            continue
        source = item.get("source") or item.get("relative_path") or ""
        page = item.get("page")
        label = f"{source}（第 {page} 页）" if page else str(source)
        if label and label not in parts:
            parts.append(label)
    return "来源：" + "、".join(parts) if parts else ""


def conversation_markdown(payload: dict) -> str:
    conv = payload.get("conversation") or {}
    lines = [
        f"# {conv.get('title') or '未命名会话'}",
        "",
        f"- 会话 ID：{conv.get('id')}",
        f"- 创建：{conv.get('created_at') or '-'}",
        f"- 更新：{conv.get('updated_at') or '-'}",
        f"- 导出：{payload.get('exported_at') or '-'}",
        "",
        "---",
        "",
    ]
    for msg in payload.get("messages") or []:
        role = _ROLE_LABELS.get(str(msg.get("role")), str(msg.get("role")))
        stamp = msg.get("created_at") or ""
        lines.append(f"## {role}{(' · ' + stamp) if stamp else ''}")
        lines.append("")
        lines.append(str(msg.get("content") or ""))
        sources = _sources_line(msg.get("sources"))
        if sources:
            lines.append("")
            lines.append(f"> {sources}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"

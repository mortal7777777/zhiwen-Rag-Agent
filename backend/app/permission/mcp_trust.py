"""MCP 信任清单与只读工具分类（权限模型 v2 · Phase 0 §5.5 / C6）。

- 默认全部 MCP 工具 ask；首次调用某 MCP 服务器时弹一次「信任该服务器的只读工具」配置卡；
- 用户确认后把该服务器的**只读**工具写入 app_meta 键 `mcp_trust`
  （JSON：{server_id: {server_name, tools: [原始工具名], granted_at, granted_by}}）；
- 交互/写类（click/type/upload/evaluate/run_code/表单提交等）永远不在信任候选里，
  无论何种模式都必须人工确认；
- 分类**不依赖** MCP annotations（来自第三方服务器，不可信），按服务器 + 工具名静态判定：
  Playwright / Context7 用显式只读白名单，其它第三方服务器只接受名称以只读动词开头的
  保守候选；未知/含糊工具一律按交互类处理；
- 拒绝信任时写入 declined 标记（tools=[]），避免每次调用都重复弹同一张配置卡；
- 进程内缓存一份；DB 不可用（测试环境）时仅更新缓存；可经 API/设置页撤销。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timezone

from ..db import repository as repo

logger = logging.getLogger(__name__)

META_KEY = "mcp_trust"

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
        logger.warning("mcp_trust 解析失败：%s", exc)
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
        logger.debug("读取 MCP 信任状态失败：%s", exc)
        return {}


def _snapshot() -> dict:
    global _cache
    with _lock:
        if _cache is None:
            _cache = _load_from_db()
        return {k: dict(v) for k, v in _cache.items()}


def reset_mcp_trust_cache() -> None:
    """清空进程内缓存（测试/重新加载用）。"""
    global _cache
    with _lock:
        _cache = None


# ---------------- 只读工具分类（不信任 annotations） ----------------

# Playwright MCP：只读候选（导航/快照/控制台/网络/等待）。
# 其余（click/type/fill_form/select_option/file_upload/press_key/drag/hover/
# evaluate/run_code*/handle_dialog/tabs/close/install/take_screenshot 等）永远 ask。
_PLAYWRIGHT_READONLY_TOOLS = frozenset(
    {
        "browser_navigate",
        "browser_navigate_back",
        "browser_snapshot",
        "browser_console_messages",
        "browser_network_requests",
        "browser_wait_for",
    }
)

# Context7 文档检索：只读。
_CONTEXT7_READONLY_TOOLS = frozenset(
    {
        "resolve-library-id",
        "get-library-docs",
    }
)

# 通用第三方服务器的危险/交互/写类 token：出现任意一个即永不进入信任候选
_FORBIDDEN_TOOL_TOKENS = frozenset(
    {
        "click",
        "type",
        "upload",
        "evaluate",
        "eval",
        "run",
        "exec",
        "execute",
        "code",
        "fill",
        "submit",
        "drag",
        "drop",
        "select",
        "press",
        "key",
        "keyboard",
        "dialog",
        "install",
        "uninstall",
        "delete",
        "remove",
        "write",
        "create",
        "update",
        "edit",
        "modify",
        "patch",
        "put",
        "post",
        "send",
        "add",
        "set",
        "open",
        "close",
        "start",
        "stop",
        "restart",
        "kill",
        "move",
        "rename",
        "copy",
        "save",
        "download",
        "screenshot",
        "hover",
        "resize",
        "tabs",
        "navigate",  # 仅 Playwright 显式白名单里的 browser_navigate 例外
    }
)

# 通用第三方服务器的只读动词（工具名首个 token）
_READONLY_TOOL_VERBS = frozenset(
    {
        "get",
        "list",
        "read",
        "search",
        "query",
        "resolve",
        "find",
        "fetch",
        "describe",
        "show",
        "view",
        "snapshot",
        "status",
        "info",
        "lookup",
        "retrieve",
        "browse",
        "inspect",
        "docs",
        "documentation",
    }
)

_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TOKEN_RE = re.compile(r"[^a-z0-9]+")


def _normalize_tokens(tool_name: str) -> list[str]:
    text = _CAMEL_RE.sub("_", str(tool_name or "").strip())
    return [tok for tok in _TOKEN_RE.split(text.lower()) if tok]


def mcp_tool_readonly_eligible(
    server_id: str, server_name: str, tool_name: str
) -> bool:
    """该 MCP 工具是否属于「可纳入只读信任」的候选（不依赖 annotations）。"""
    name = str(tool_name or "").strip()
    if not name:
        return False
    lower = name.lower()
    combined = f"{server_id or ''} {server_name or ''}".lower()
    if "playwright" in combined:
        return lower in _PLAYWRIGHT_READONLY_TOOLS
    if "context7" in combined:
        return lower in _CONTEXT7_READONLY_TOOLS
    tokens = _normalize_tokens(name)
    if not tokens:
        return False
    if any(tok in _FORBIDDEN_TOOL_TOKENS for tok in tokens):
        return False
    return tokens[0] in _READONLY_TOOL_VERBS


# ---------------- 信任清单读写 ----------------


def get_mcp_trust_entry(server_id: str) -> dict | None:
    sid = str(server_id or "").strip()
    if not sid:
        return None
    entry = _snapshot().get(sid)
    return dict(entry) if entry else None


def is_mcp_tool_trusted(
    server_id: str, tool_name: str, server_name: str = ""
) -> bool:
    """该服务器的该只读工具是否已获用户信任（交互/写类永不返回 True）。"""
    sid = str(server_id or "").strip()
    tool = str(tool_name or "").strip()
    if not sid or not tool:
        return False
    entry = _snapshot().get(sid)
    if not entry or entry.get("declined"):
        return False
    tools = entry.get("tools") or []
    if tool not in tools:
        return False
    return mcp_tool_readonly_eligible(
        sid, server_name or str(entry.get("server_name") or ""), tool
    )


def mcp_trust_snapshot() -> dict[str, dict]:
    """当前 MCP 信任清单的不可变拷贝（权限策略快照用）。"""
    return {k: dict(v) for k, v in _snapshot().items()}


def list_mcp_trust() -> list[dict]:
    """信任清单（设置页/API 展示用，按服务器 ID 排序）。"""
    items = []
    for sid, entry in _snapshot().items():
        items.append(
            {
                "server_id": sid,
                "server_name": str(entry.get("server_name") or sid),
                "tools": [str(t) for t in (entry.get("tools") or [])],
                "granted_at": str(entry.get("granted_at") or ""),
                "granted_by": str(entry.get("granted_by") or ""),
                "declined": bool(entry.get("declined")),
            }
        )
    items.sort(key=lambda item: item["server_id"].lower())
    return items


def trust_mcp_server_tools(
    db,
    server_id: str,
    tools: list[str],
    server_name: str = "",
    granted_by: str = "user",
) -> dict:
    """信任某服务器的只读工具（只保存只读候选；交互/写类被过滤掉）。"""
    global _cache
    sid = str(server_id or "").strip()
    if not sid:
        raise ValueError("缺少 MCP 服务器 ID")
    sname = str(server_name or "").strip() or sid
    cleaned: list[str] = []
    for raw in tools or []:
        tool = str(raw or "").strip()
        if not tool or tool in cleaned:
            continue
        if mcp_tool_readonly_eligible(sid, sname, tool):
            cleaned.append(tool)
    if not cleaned:
        raise ValueError("没有可信任的只读工具（交互/写类工具永远需要人工确认）")
    entry = {
        "server_name": sname,
        "tools": cleaned,
        "granted_at": _now_iso(),
        "granted_by": str(granted_by or "user"),
    }
    with _lock:
        current = dict(_cache) if _cache is not None else _load_from_db()
        current[sid] = entry
        if db is not None:
            repo.set_meta(db, META_KEY, json.dumps(current, ensure_ascii=False))
        _cache = current
    return {"server_id": sid, **entry}


def decline_mcp_trust(db, server_id: str, server_name: str = "") -> bool:
    """记录用户拒绝信任该服务器（避免每次调用重复弹配置卡）；已有条目不动。"""
    global _cache
    sid = str(server_id or "").strip()
    if not sid:
        return False
    with _lock:
        current = dict(_cache) if _cache is not None else _load_from_db()
        existing = current.get(sid)
        if existing and not existing.get("declined"):
            return False
        if existing and existing.get("declined"):
            return True
        current[sid] = {
            "server_name": str(server_name or "").strip() or sid,
            "tools": [],
            "granted_at": _now_iso(),
            "granted_by": "user",
            "declined": True,
        }
        if db is not None:
            repo.set_meta(db, META_KEY, json.dumps(current, ensure_ascii=False))
        _cache = current
    return True


def revoke_mcp_trust(db, server_id: str) -> bool:
    """撤销某服务器的 MCP 信任（同时清除 declined 标记，下次调用可重新配置）。"""
    global _cache
    sid = str(server_id or "").strip()
    if not sid:
        return False
    with _lock:
        current = dict(_cache) if _cache is not None else _load_from_db()
        existed = current.pop(sid, None) is not None
        if existed:
            if db is not None:
                repo.set_meta(db, META_KEY, json.dumps(current, ensure_ascii=False))
            _cache = current
    return existed

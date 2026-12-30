"""MCP 服务器接入：工具加载、状态查询、手动连接。

从 LangGraphAgentService 拆出（2026-10-09）：只做移动，未改逻辑。"""

from __future__ import annotations

import json
import logging
import threading
from sqlalchemy.orm import Session
from ...db import repository as repo
from ...runtime_config import effective, effective_or
from ...tool_output import DEFAULT_MCP_OUTPUT_CHARS


logger = logging.getLogger(__name__)

# 服务实例被多个请求线程共用：并发首请求可能同时看到 _mcp is None，
# 各建一个 MCPManager（旧实例的服务器子进程无人回收）。
_MCP_INIT_LOCK = threading.Lock()


class McpMixin:
    def _mcp_cache_dir(self):
        """MCP 工具 schema 缓存目录（连接失败时靠它保持工具定义字节稳定）。"""
        return self.settings.data_dir / "mcp_schema"

    def _mcp_output_limit(self) -> int:
        """MCP 单次输出字符上限（设置页可调，默认 2500）。"""
        try:
            value = int(
                effective(self.settings, "mcp_output_max_chars")
                or DEFAULT_MCP_OUTPUT_CHARS
            )
        except (TypeError, ValueError):
            value = DEFAULT_MCP_OUTPUT_CHARS
        return max(1, min(value, 20000))

    def mcp_tools(self, db: Session | None) -> list:
        """加载启用中的 MCP 服务器工具（连接失败自动降级跳过）。"""
        if not effective_or(self.settings, "mcp_enabled", True):
            return []
        if self._mcp is None:
            with _MCP_INIT_LOCK:
                if self._mcp is None:
                    from ...mcp_manager import MCPManager

                    self._mcp = MCPManager(cache_dir=self._mcp_cache_dir())
        servers = self._load_mcp_servers(db)
        if not servers:
            return []
        try:
            return self._mcp.configure(servers, output_limit=self._mcp_output_limit())
        except Exception as exc:
            logger.warning("MCP 工具配置失败：%s", exc)
            return []

    def mcp_status(self) -> dict:
        """MCP 服务器运行状态（设置页用；不触发连接）。"""
        if self._mcp is None:
            return {}
        try:
            return self._mcp.status()
        except Exception:
            return {}

    def mcp_hints(self, db: Session | None) -> str:
        """已启用 MCP 服务器的「模型提示」：注入 D 块尾部，不作为用户可见文案。

        MCP 工具描述由服务器提供、无法原地补充；部署方在这里写调用约定
        （如 Playwright 的 ref 失效/点击不等待网络空闲），模型每轮都能看到。
        """
        if db is None or not effective_or(self.settings, "mcp_enabled", True):
            return ""
        parts: list[str] = []
        for server in self._load_mcp_servers(db):
            hint = str(server.get("hint") or "").strip()
            if not hint or not server.get("enabled", True):
                continue
            name = str(server.get("name") or server.get("id") or "MCP").strip()
            parts.append(f"[MCP: {name}]\n{hint}")
        return "\n\n".join(parts)

    def connect_mcp_servers(self, db: Session | None, ids: list[str] | None = None) -> dict:
        """立即创建/连接 MCP 会话（面板「启动」按钮、保存配置后调用）。

        连接在后台线程进行、不阻塞请求；调用方随后轮询 mcp_status() 看结果。
        """
        if not effective_or(self.settings, "mcp_enabled", True):
            return {"ok": False, "error": "MCP 功能总开关未启用", "status": {}}
        if db is None:
            return {"ok": False, "error": "数据库不可用", "status": {}}
        if self._mcp is None:
            with _MCP_INIT_LOCK:
                if self._mcp is None:
                    from ...mcp_manager import MCPManager

                    self._mcp = MCPManager(cache_dir=self._mcp_cache_dir())
        servers = self._load_mcp_servers(db)
        try:
            self._mcp.configure(servers, output_limit=self._mcp_output_limit())
            started = self._mcp.warm(ids)
        except Exception as exc:
            logger.warning("MCP 手动连接失败：%s", exc)
            return {"ok": False, "error": str(exc), "status": {}}
        return {"ok": True, "started": started, "status": self._mcp.status()}

    def shutdown(self) -> None:
        """进程退出前关闭 MCP 会话：stdio 子进程不会随父进程自动回收。"""
        mcp = getattr(self, "_mcp", None)
        if mcp is None:
            return
        try:
            mcp.shutdown()
        except Exception as exc:  # noqa: BLE001 - 退出清理失败不阻断关闭
            logger.warning("关闭 MCP 会话失败：%s", exc)

    @staticmethod
    def _load_mcp_servers(db: Session | None) -> list[dict]:
        if db is None:
            return []
        try:
            raw = repo.get_meta(db, "mcp_servers")
            if raw:
                data = json.loads(raw)
                if isinstance(data, list):
                    # credential_store_mode=os 时 DB 里存的是 __os_secret__ 引用，
                    # 连接 MCP 前透明解回明文（明文仅驻留进程内）。
                    from ... import secret_store

                    return secret_store.decode_mcp_servers(db, data)
        except Exception:
            pass
        return []

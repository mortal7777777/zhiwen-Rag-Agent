"""能力分类与权限模式规范化（权限模型 v2 · Phase 1 §3.4 / §2.2）。

权限引擎按「工具 + 参数目标」归类能力（capability），模式与规则再按能力判定：
- ``read`` / ``net_read``：只读/检索类（任意模式自动放行，硬边界保护路径除外）；
- ``write``：工作区文件写/改/删（路径决定边界，auto 在可信工作区自动放行）；
- ``exec``：命令执行（host 下按 T0/T1/T2/T3 分级，docker 下 auto 放宽）；
- ``data_write``：知识库/技能草稿写入（带版本/审计，auto 放行，readonly 拒绝）；
- ``control``：派生后台子会话等控制操作（manual/plan/readonly 拦截）；
- ``user_tool``：用户自写工具（日常档 auto 放行；严格档/manual 默认 ask）；
- ``mcp_read`` / ``mcp_untrusted`` / ``mcp_interactive``：MCP 分级；
- ``flow``：计划/提问/todo/派发等流程控制（任意模式允许）；
- ``unknown``：未登记的工具（fail-closed：任何模式按 ask 处理，readonly/plan 拒绝）。
  新增工具必须显式登记到某一类，`tests/test_permission_engine.py` 有覆盖测试守门。

模式取值：``manual`` / ``auto`` / ``readonly`` / ``bypass``；旧值兼容映射：
``ask→manual``、``acceptedits→auto``、``allow→bypass``（读取与保存层都先规范化）。
"""

from __future__ import annotations

import os
from typing import Any

CAP_READ = "read"
CAP_NET_READ = "net_read"
CAP_WRITE = "write"
CAP_EXEC = "exec"
CAP_DATA_WRITE = "data_write"
CAP_CONTROL = "control"
CAP_USER_TOOL = "user_tool"
CAP_FLOW = "flow"
CAP_MCP_READ = "mcp_read"
CAP_MCP_UNTRUSTED = "mcp_untrusted"
CAP_MCP_INTERACTIVE = "mcp_interactive"
CAP_UNKNOWN = "unknown"

MODE_MANUAL = "manual"
MODE_AUTO = "auto"
MODE_READONLY = "readonly"
MODE_BYPASS = "bypass"

PERMISSION_MODES = (MODE_MANUAL, MODE_AUTO, MODE_READONLY, MODE_BYPASS)
MODE_ALIASES = {
    "ask": MODE_MANUAL,
    "acceptedits": MODE_AUTO,
    "allow": MODE_BYPASS,
    MODE_MANUAL: MODE_MANUAL,
    MODE_AUTO: MODE_AUTO,
    MODE_READONLY: MODE_READONLY,
    MODE_BYPASS: MODE_BYPASS,
}

# 只读类能力：readonly / plan_only 都放行（MCP 只读由 mcp_read 单独表示）
READONLY_CAPABILITIES = frozenset({CAP_READ, CAP_NET_READ, CAP_FLOW})
PLAN_ALLOWED_CAPABILITIES = frozenset(
    {CAP_READ, CAP_NET_READ, CAP_FLOW, CAP_MCP_READ}
)

READ_TOOLS = frozenset(
    {
        "read_file",
        "list_dir",
        "grep_search",
        "knowledge_base_search",
        "kb_catalog",
        "memory_read",
        "skill_view",
        "bash_output",
    }
)
NET_READ_TOOLS = frozenset({"web_search", "web_fetch", "image_to_text"})
WRITE_FILE_TOOLS = frozenset({"write_file", "edit_file", "delete_file"})
EXEC_TOOLS = frozenset({"bash", "bash_background", "command_tool"})
DATA_WRITE_TOOLS = frozenset({"add_document", "write_skill"})
FLOW_TOOLS = frozenset(
    {
        "enter_plan_mode",
        "exit_plan_mode",
        "ask_user_question",
        "todo_update",
        "dispatch_subtasks",
        "subagent",
        "bash_kill",
        "save_memory",
    }
)
FILE_TOOL_READ_OPS = frozenset({"read", "list", "search", "stat", "info"})
FILE_TOOL_WRITE_OPS = frozenset(
    {"write", "append", "edit", "delete", "move", "mkdir"}
)


def normalize_permission_mode(raw: Any, *, default: str = MODE_MANUAL) -> str:
    """把新旧模式值规范化为四模式之一；未知/空值回落 default（安全默认 manual）。"""
    text = str(raw or "").strip().lower()
    if text in MODE_ALIASES:
        return MODE_ALIASES[text]
    return MODE_MANUAL if default not in PERMISSION_MODES else default


def effective_permission_mode(settings) -> str:
    """读取生效模式并规范化（DB 覆盖 > settings 属性 > manual 安全默认）。"""
    from ..runtime_config import effective_or

    raw = effective_or(settings, "tool_permission_mode", MODE_MANUAL)
    return normalize_permission_mode(raw, default=MODE_MANUAL)


def execution_env(settings, runtime_override: str | None = None) -> str:
    """执行环境：host（默认，本机子进程）或 docker（可选命令沙箱）。"""
    from ..runtime_config import effective

    raw = runtime_override
    if not raw:
        raw = effective(settings, "command_sandbox")
    value = str(raw or "subprocess").strip().lower()
    return "docker" if value == "docker" else "host"


def is_user_tool(name: str) -> bool:
    try:
        from ..user_tool_loader import is_user_tool_sensitive

        return is_user_tool_sensitive(name) is not None
    except Exception:  # noqa: BLE001
        return False


def classify_tool(
    name: str,
    args: dict | None = None,
    *,
    mcp: dict | None = None,
) -> str:
    """按工具名 + 参数目标归类能力（MCP 的信任判定由调用方传入 mcp 状态）。"""
    tool = str(name or "")
    args = args or {}
    if tool.startswith("mcp_"):
        if mcp is not None:
            if mcp.get("trusted"):
                return CAP_MCP_READ
            if mcp.get("eligible"):
                return CAP_MCP_UNTRUSTED
            return CAP_MCP_INTERACTIVE
        return CAP_MCP_UNTRUSTED
    if tool in WRITE_FILE_TOOLS:
        return CAP_WRITE
    if tool == "file_tool":
        op = str(args.get("operation") or "").strip().lower()
        if op in FILE_TOOL_READ_OPS:
            return CAP_READ
        return CAP_WRITE
    if tool in EXEC_TOOLS:
        return CAP_EXEC
    if tool in DATA_WRITE_TOOLS:
        return CAP_DATA_WRITE
    if tool == "handoff_task":
        action = str(args.get("action") or "").strip().lower()
        return CAP_READ if action in ("status", "collect") else CAP_CONTROL
    if tool in FLOW_TOOLS:
        return CAP_FLOW
    if tool in READ_TOOLS:
        return CAP_READ
    if tool in NET_READ_TOOLS:
        return CAP_NET_READ
    if is_user_tool(tool):
        return CAP_USER_TOOL
    # fail-closed：未登记的工具不得默认归为只读（否则 readonly/plan_only 会静默放行）
    return CAP_UNKNOWN


def is_control_tool_name(name: str) -> bool:
    """规则管理里禁止对控制面/用户工具建 allow 规则（§3.8）。"""
    tool = str(name or "").strip()
    if not tool:
        return False
    if tool in DATA_WRITE_TOOLS or tool == "write_skill":
        return False
    cap = classify_tool(tool)
    if cap in (CAP_CONTROL, CAP_USER_TOOL, CAP_MCP_INTERACTIVE, CAP_MCP_UNTRUSTED):
        return True
    low = tool.lower()
    return low in {
        "settings",
        "prompts",
        "hooks",
        "mcp",
        "extensions",
        "memories",
        "skills",
        "control",
    }


def posix_t0_available(settings) -> bool:
    """T0/T1 严格只读命令判定只在 Git Bash / POSIX 后端启用（B6）。"""
    if os.name != "nt":
        return True
    try:
        from ..tools_extra.common import detect_bash_backend

        backend = str((detect_bash_backend(settings) or {}).get("backend") or "")
    except Exception:  # noqa: BLE001
        return False
    return backend == "gitbash"

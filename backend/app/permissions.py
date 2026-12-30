"""人工确认（HITL）：敏感工具判定 + 审批卡展示数据 + 会话级命令白名单。

2026-09-29 改造：审批执行改走 LangGraph 原生 interrupt 挂起（tools 节点收决定、
POST /agent/resume 续跑），本模块不再持有待审批请求，只剩两件事：
- 判定与展示：is_sensitive_tool / describe_tool_call / display_args / build_diff_lines；
- 会话级"不再询问"命令白名单（进程内单例，随会话生命周期）。

权限模型 v2（Phase 1）：判定入口统一在 `app/permission/engine.py`（PermissionEngine），
本模块保留旧常量/函数名（审批卡展示、CLI 与测试兼容）。模式取值：
- manual   ：敏感操作逐项确认（旧 ask 映射）；
- auto     ：默认；已信任工作区读写/删除、严格只读命令与已记住规则自动执行（旧 acceptedits 映射）；
- readonly ：硬只读（C2）——只允许只读/检索/流程类，写/命令/数据写入直接拒绝；
- bypass   ：跳过普通敏感操作确认（旧 allow 映射）；host 下首次切换需强警告（C4），
             高危命令（T3）与控制面/密钥路径仍不可绕过。

审批卡「记住」为作用域规则（本会话 / 本工作区，默认 30 天），不再提供全局永久允许；
旧命令白名单 `command_allowlist` 兼容读取并可按规则模型迁移。
"""

from __future__ import annotations

import difflib
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# 需要人工确认的工具名（写/改/删/命令）；读类工具不在此列，自动执行
SENSITIVE_TOOLS = {
    "write_file",
    "edit_file",
    "delete_file",
    "bash",
    "bash_background",
    "command_tool",
    "add_document",
    "write_skill",
}

# acceptEdits 模式自动批准的文件工具（只覆盖工作区内的写/改/删；
# high_risk_file_operation 命中的路径仍在 tools 节点强制确认）
FILE_EDIT_TOOLS = {"write_file", "edit_file", "delete_file"}

# 命令类工具：沙箱免确认与命令白名单只对它们生效
COMMAND_TOOLS = {"bash", "command_tool", "bash_background"}

# 旧版 file_tool 中需要确认的操作（兼容保留）
SENSITIVE_FILE_OPS = {"write", "append", "edit", "delete", "move", "mkdir"}

# readonly 模式自动放行的只读/检索类工具（其余工具——写文件/命令/联网/
# 子代理/MCP/技能写入等——一律仍需人工确认；白名单与「记住」不生效）
READONLY_SAFE_TOOLS = {
    "knowledge_base_search",
    "kb_catalog",
    "read_file",
    "list_dir",
    "grep_search",
    "skill_view",
    "memory_read",
    "todo_update",
    "enter_plan_mode",
    "exit_plan_mode",
    "ask_user_question",
}


def is_readonly_safe_tool(name: str, args: dict | None = None) -> bool:
    """readonly 权限档下是否可自动批准（只读/检索/流程控制类工具）。"""
    if name in READONLY_SAFE_TOOLS:
        return True
    if name == "file_tool":
        op = str((args or {}).get("operation") or "").strip().lower()
        # 只有明确的只读操作放行；未知/空操作按敏感处理
        return op in {"read", "list", "search", "stat", "info"}
    return False


def _preview(text: Any, limit: int = 200) -> str:
    s = str(text or "").replace("\r\n", "\n")
    if len(s) <= limit:
        return s
    return s[:limit] + f"…（共 {len(s)} 字符）"


def _clip(text: Any, limit: int = 40) -> str:
    """单行摘要：折叠空白并按需截断（状态条/进度提示用，不能换行）。"""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def build_diff_lines(old: str, new: str, max_lines: int = 80) -> list[dict]:
    """生成 edit_file 审批用的行级 diff（op: "-" 删除 / "+" 新增），超限截断。

    只对比 old_string 与 new_string 本身，不需要读文件内容；
    供 CLI 弹窗与 Web 审批卡渲染同一份数据（红删绿增）。
    """
    old_lines = old.splitlines()
    new_lines = new.splitlines()
    out: list[dict] = []
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            out.extend({"op": "-", "text": line} for line in old_lines[i1:i2])
        if tag in ("replace", "insert"):
            out.extend({"op": "+", "text": line} for line in new_lines[j1:j2])
        if len(out) >= max_lines:
            return out[:max_lines] + [{"op": "…", "text": "（diff 过长已截断）"}]
    return out


def is_sensitive_tool(name: str, args: dict | None = None) -> bool:
    """判断该工具调用是否属于敏感操作（需要人工确认）。"""
    if name in SENSITIVE_TOOLS:
        return True
    # C6：MCP 工具默认全部 ask（只读白名单由 mcp_trust 决定，交互/写类永远 ask）
    if str(name or "").startswith("mcp_"):
        return True
    # 用户自写工具（user_tools 目录）：按模块声明的 SENSITIVE 标记判断；
    # 未声明标记的工具在加载器里已默认按敏感处理
    try:
        from .user_tool_loader import is_user_tool_sensitive

        user_sensitive = is_user_tool_sensitive(name)
        if user_sensitive is not None:
            return user_sensitive
    except Exception:
        pass
    if name == "file_tool":
        op = str((args or {}).get("operation") or "").strip().lower()
        if op in SENSITIVE_FILE_OPS:
            return True
    return False


def display_args(name: str, args: dict | None = None) -> dict:
    """把工具参数转成适合展示的形态（大段内容只留预览，避免刷屏）。"""
    args = args or {}
    if name in ("bash", "command_tool", "bash_background"):
        return {
            "command": str(args.get("command") or ""),
            "cwd": str(args.get("cwd") or ""),
        }
    if name == "write_file":
        return {
            "path": str(args.get("path") or ""),
            "content_preview": _preview(args.get("content")),
        }
    if name == "edit_file":
        old_text = str(args.get("old_string") or "")
        new_text = str(args.get("new_string") or "")
        return {
            "path": str(args.get("path") or ""),
            # 预览放宽到 800 字符：整块替换的兜底展示仍可读
            "old_string": _preview(old_text, 800),
            "new_string": _preview(new_text, 800),
            "replace_all": bool(args.get("replace_all", False)),
            # 行级 diff（红删绿增）：CLI/Web 审批界面的首选渲染数据
            "diff_lines": build_diff_lines(old_text, new_text),
        }
    if name == "delete_file":
        return {"path": str(args.get("path") or "")}
    if name == "write_skill":
        return {
            "name": str(args.get("name") or ""),
            "category": str(args.get("category") or "other"),
            "description": str(args.get("description") or ""),
            "content_preview": _preview(args.get("content"), 800),
        }
    if name == "add_document":
        return {
            "filename": str(args.get("filename") or ""),
            "content_preview": _preview(args.get("content")),
            "source_note": str(args.get("source_note") or ""),
        }
    if name == "file_tool":
        return {
            "operation": str(args.get("operation") or ""),
            "path": str(args.get("path") or ""),
            "content_preview": _preview(args.get("content")),
        }
    return {str(k): _preview(v, 120) for k, v in args.items()}


# 常见命令前缀 → 一句话说明（审批卡"总结描述"；命令原文在内容区/参数区展示）
_BASH_HINTS = {
    "head": "查看文件开头", "tail": "查看文件末尾", "cat": "查看文件内容",
    "ls": "列出目录内容", "dir": "列出目录内容", "grep": "搜索文本",
    "find": "查找文件", "python": "执行 Python 代码", "python3": "执行 Python 代码",
    "py": "执行 Python 代码", "cd": "切换目录", "mkdir": "创建目录",
    "cp": "复制文件", "mv": "移动或重命名文件", "rm": "删除文件",
    "echo": "输出文本", "curl": "发起网络请求", "ping": "测试网络连通性",
    "git": "执行 git 操作", "pip": "安装或管理 Python 包",
    "powershell": "执行 PowerShell 命令", "pwd": "查看当前目录",
    "df": "查看磁盘空间", "du": "查看目录占用", "ps": "查看进程",
    "systemctl": "管理系统服务", "nohup": "后台运行程序", "tar": "打包或解压文件",
    "zip": "压缩文件", "unzip": "解压文件", "tree": "查看目录树",
}


def describe_tool_call(name: str, args: dict | None = None) -> str:
    """生成一句话操作描述，用于审批卡片、状态栏与子代理进度提示。"""
    args = args or {}
    path = str(args.get("path") or "")
    if name in ("bash", "command_tool", "bash_background"):
        command = str(args.get("command") or "")
        first = command.strip().split()[0].lower() if command.strip() else ""
        hint = _BASH_HINTS.get(first, "执行命令")
        prefix = "后台" if name == "bash_background" else ""
        return f"{prefix}{hint}（{first or '?'}）"
    if name == "write_file":
        return f"写入文件 {path}（{len(str(args.get('content') or ''))} 字符）"
    if name == "edit_file":
        return f"编辑文件 {path}：替换 {len(str(args.get('old_string') or ''))} 字符"
    if name == "delete_file":
        return f"删除文件 {path}"
    if name == "write_skill":
        return f"创建技能 {str(args.get('name') or '')}（{str(args.get('category') or 'other')}）"
    if name == "add_document":
        return f"向知识库添加文档 {str(args.get('filename') or '')}"
    if name == "file_tool":
        op = str(args.get("operation") or "")
        return f"{op} {path}"
    # ---- 只读/查询类：状态条要说清"正在查什么"，而不是工具名 + 参数原文 ----
    if name.startswith("mcp_"):
        # MCP 工具名本身可读（前端映射为 "MCP · xxx"），参数原文只会刷屏
        return ""
    query = str(args.get("query") or "")
    if name == "knowledge_base_search":
        return f"检索知识库「{_clip(query, 40)}」" if query else "检索知识库"
    if name == "web_search":
        return f"联网搜索「{_clip(query, 40)}」" if query else "联网搜索"
    if name == "kb_catalog":
        keyword = str(args.get("keyword") or "")
        return f"浏览知识库目录「{_clip(keyword, 30)}」" if keyword else "浏览知识库目录"
    if name == "read_file":
        return f"读取文件 {path}"
    if name == "list_dir":
        return f"列出目录 {path or '.'}"
    if name == "grep_search":
        pattern = str(args.get("pattern") or "")
        scope = f"（{path}）" if path else ""
        return f"搜索内容「{_clip(pattern, 30)}」{scope}"
    if name == "skill_view":
        skill = str(args.get("name") or "")
        section = str(args.get("section") or "")
        return f"查看技能 {skill}" + (f" · {_clip(section, 20)}" if section else "")
    if name == "memory_read":
        return f"读取长期记忆「{_clip(query, 30)}」" if query else "读取长期记忆"
    if name == "subagent":
        label = _clip(args.get("task"), 50)
        return f"子任务：{label}" if label else "子任务"
    if name == "dispatch_subtasks":
        return f"派发子任务：{_clip(args.get('task'), 50)}"
    if name == "ask_user_question":
        questions = args.get("questions")
        count = len(questions) if isinstance(questions, list) else 0
        return f"向你提问（{count} 题）" if count else "向你提问"
    if name == "todo_update":
        op = str(args.get("operation") or "list").strip().lower()
        base = {
            "list": "查看任务清单",
            "add": "新增任务",
            "complete": "勾选任务",
            "remove": "删除任务",
            "delete": "删除任务",
            "set": "修订任务清单",
        }.get(op, "更新任务清单")
        text = _clip(args.get("text"), 30)
        return f"{base}：{text}" if text and op in ("add", "complete") else base
    if name == "enter_plan_mode":
        return "进入计划模式（只读探索）"
    if name == "exit_plan_mode":
        steps = args.get("steps")
        return (
            f"提交执行计划（{len(steps)} 步）"
            if isinstance(steps, list) and steps
            else "提交执行计划"
        )
    if name == "handoff_task":
        action = str(args.get("action") or "").strip().lower()
        base = {
            "start": "发起会话交接",
            "status": "查看交接状态",
            "collect": "收取交接结果",
        }.get(action, "会话交接")
        title = _clip(args.get("title"), 30)
        return f"{base}：{title}" if title else base
    if name == "image_to_text":
        return "识别图片内容"
    return f"{name}({str(args)[:80]})"


def permission_summary(settings) -> dict:
    """当前权限模式/执行环境/规则概况（输入区 chip tooltip 与 /permissions 展示用）。"""
    from .command_risk import builtin_readonly_command_count
    from .permission.capabilities import execution_env, normalize_permission_mode
    from .permission.rules import legacy_allowlist_rules, list_rules
    from .runtime_config import effective_or

    raw_mode = effective_or(settings, "tool_permission_mode", "manual")
    mode = normalize_permission_mode(raw_mode)
    allowlist = str(effective_or(settings, "command_allowlist", "") or "")
    prefixes = [p.strip() for p in allowlist.split(",") if p.strip()]
    sandbox_auto_allow = bool(effective_or(settings, "sandbox_auto_allow", False))
    sandbox_mode = str(effective_or(settings, "command_sandbox", "subprocess") or "")
    env = execution_env(settings)
    try:
        workspace = getattr(settings, "tool_workspace", "") or ""
        rules = list_rules(settings, workspace=workspace or None)
        rules_count = len(rules)
    except Exception:  # noqa: BLE001 - 展示数据失败不影响设置读取
        rules_count = 0
    try:
        legacy_rules = legacy_allowlist_rules(settings)
    except Exception:  # noqa: BLE001
        legacy_rules = []
    return {
        "mode": mode,
        "execution_env": env,
        "allowlist_count": len(prefixes),
        "builtin_readonly_commands": builtin_readonly_command_count(),
        "readonly_safe_tools": len(READONLY_SAFE_TOOLS),
        "sensitive_tools": len(SENSITIVE_TOOLS),
        "file_edit_tools": len(FILE_EDIT_TOOLS),
        "rules_count": rules_count,
        "legacy_allowlist_rules": len(legacy_rules),
        "sandbox_auto_allow": bool(
            sandbox_auto_allow and sandbox_mode == "docker"
        ),
        # C4：host + bypass 需要前端强警告（等价本机用户权限）
        "bypass_host_warning": bool(mode == "bypass" and env == "host"),
    }


@dataclass
class PermissionManager:
    """会话级"不再询问"命令白名单（原生挂起改造后仅此职责）。"""

    _session_allowed: dict[int, set[str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def is_session_allowed(self, conversation_id: int | None, command: str) -> bool:
        if not conversation_id:
            return False
        with self._lock:
            return command.strip() in self._session_allowed.get(conversation_id, set())

    def mark_session_allowed(self, conversation_id: int | None, command: str) -> None:
        if not conversation_id or not command.strip():
            return
        from .command_risk import high_risk_command

        if high_risk_command(command):
            # 高危命令不进入会话白名单：每次都必须重新确认
            logger.warning("忽略高危命令的会话记忆请求：%s", command.strip()[:120])
            return
        with self._lock:
            self._session_allowed.setdefault(conversation_id, set()).add(command.strip())


_manager = PermissionManager()


def get_permission_manager() -> PermissionManager:
    """进程内单例：单用户本地应用，无需多租户隔离。"""
    return _manager

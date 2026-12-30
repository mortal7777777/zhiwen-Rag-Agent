"""权限引擎（权限模型 v2 · Phase 1 §3）：单一决策入口。

固定流水线（§3.2）：
1. 预处理/能力分类（``capabilities.classify_tool``）
2. 硬边界（控制面/密钥路径硬拒绝；T3 高危命令/项目记忆/源码/Git 钩子 → 必须人工确认）
3. PreToolUse hook veto（由调用方在提问前执行，结果经 ``hook_denied`` 传入；
   否决先于硬边界的人工确认，不弹批准后仍会被 hook 拒的卡）
4. 计划模式（``plan_only``：按 capability 白名单拦截）
5. 规则匹配（deny > ask > allow；跨作用域 deny 压过 allow）
6. 模式判定（manual / auto / readonly / bypass；环境 host/docker）
7. 权限分类器（auto 模式；日常档下接管原本要 ask 的日常拦截，见下）

分类器（``classifier.py``，默认开启）在 auto 模式下的判定位置（对齐 Claude Code auto）：
- 日常档 + 分类器可用时：受保护路径确认（``protected_confirm``）、对外副作用、
  系统目录/用户级持久化落点、未信任只读 MCP、其余 host 命令（T2）交给分类器；
  宽泛 allow 规则在该组合下失效（窄规则仍生效）；
- 严格档只保留 T2 host 命令交给分类器（日常档特权不启用）；
- 分类器永远排在硬边界 deny、hook veto、plan_only/readonly、deny/ask 规则、
  T3 高危命令、未知工具、严格档未信任工作区、MCP 交互类之后，不能推翻它们；
- 无结论/超时/不可用按 ask 处理（不静默放行）。

输出 ``Decision``（outcome / capability / reason_code / policy_source / risk /
rememberable）。策略快照 ``permission_policy_snapshot`` 由 prepare 节点随 state 持久化，
挂起恢复 / 子代理 / 交接子会话沿用同一快照；硬边界每次按实时工作区与保护分类重算
（收紧优先：挂起期间目标越界/进控制面即拒绝）。
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import rules as rules_mod
from .rules import external_side_effect_reason
from .capabilities import (
    CAP_CONTROL,
    CAP_DATA_WRITE,
    CAP_EXEC,
    CAP_FLOW,
    CAP_MCP_INTERACTIVE,
    CAP_MCP_READ,
    CAP_MCP_UNTRUSTED,
    CAP_NET_READ,
    CAP_READ,
    CAP_USER_TOOL,
    CAP_WRITE,
    EXEC_TOOLS,
    MODE_AUTO,
    MODE_BYPASS,
    MODE_MANUAL,
    MODE_READONLY,
    PLAN_ALLOWED_CAPABILITIES,
    READONLY_CAPABILITIES,
    WRITE_FILE_TOOLS,
    classify_tool,
    effective_permission_mode,
    execution_env,
    normalize_permission_mode,
    posix_t0_available,
)
from .classifier import (
    AUTO_PAUSED_HINT,
    get_classifier,
    is_auto_paused,
    record_classifier_result,
)

logger = logging.getLogger(__name__)

READONLY_DENY_HINT = "当前为只读模式，请切到 manual/auto 后再操作"
PLAN_ONLY_DENY_HINT = (
    "当前为计划模式（只读）：不允许写文件/编辑/删除/执行命令（含派发执行类子会话）。"
    "请用只读手段把现状摸清，然后用 exit_plan_mode 提交结构化计划，"
    "等待用户确认后再执行。"
)
PLAN_ONLY_MCP_HINT = (
    "当前为计划模式（只读）：不允许 MCP 交互/写类工具"
    "（未受信任的只读工具需先退出计划模式确认并配置只读信任）。"
    "请用只读手段把现状摸清，然后用 exit_plan_mode 提交结构化计划，"
    "等待用户确认后再执行。"
)
MANUAL_HANDOFF_HINT = (
    "当前为手动确认模式（manual）：不允许发起会话交接（会派生后台子会话）；"
    "请切到 auto 后再试。"
)

@dataclass
class Decision:
    outcome: str  # allow | ask | deny
    capability: str
    reason_code: str
    policy_source: str
    reason: str = ""
    risk: str = "normal"
    rememberable: bool = False
    classifier_needed: bool = False

    def as_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "capability": self.capability,
            "reason_code": self.reason_code,
            "policy_source": self.policy_source,
            "reason": self.reason,
            "risk": self.risk,
            "rememberable": self.rememberable,
        }


@dataclass
class PolicyContext:
    tool: str
    args: dict = field(default_factory=dict)
    settings: Any = None
    workspace: Path | None = None
    snapshot: dict = field(default_factory=dict)
    plan_only: bool = False
    hook_denied: str = ""
    mcp: dict | None = None
    conversation_id: int | None = None
    question: str = ""
    classifier: Any = None
    # 分类器语境（最近用户消息 + AGENTS.md 节选，均为不可信数据；由 tools 节点构建）
    context: str = ""


# 当前执行线程正在生效的策略快照（handoff_task 派生子会话时继承父快照用）
_CURRENT_SNAPSHOT: contextvars.ContextVar = contextvars.ContextVar(
    "zhiwen_permission_snapshot", default=None
)


def set_current_snapshot(snapshot: dict | None):
    return _CURRENT_SNAPSHOT.set(snapshot)


def reset_current_snapshot(token) -> None:
    try:
        _CURRENT_SNAPSHOT.reset(token)
    except Exception:  # noqa: BLE001
        pass


def get_current_snapshot() -> dict | None:
    snap = _CURRENT_SNAPSHOT.get()
    return dict(snap) if isinstance(snap, dict) else None


# 当前执行线程里已获授权（经审批卡批准或引擎放行）的这次工具调用。
# 工具内部再次做防御性判定时（如 bash_background 启动前自检）据此区分
# 「用户已确认的 ask」与「未经审批的直接调用」，不重复弹卡、不放行 deny。
_CURRENT_CALL: contextvars.ContextVar = contextvars.ContextVar(
    "zhiwen_permission_authorized_call", default=None
)


def set_current_authorized_call(info: dict | None):
    return _CURRENT_CALL.set(info)


def reset_current_authorized_call(token) -> None:
    try:
        _CURRENT_CALL.reset(token)
    except Exception:  # noqa: BLE001
        pass


def is_call_authorized(tool: str, args: dict | None = None) -> bool:
    """当前线程是否正在执行与 (tool, command/cwd) 匹配的已授权调用。"""
    current = _CURRENT_CALL.get()
    if not isinstance(current, dict):
        return False
    if str(current.get("tool") or "") != str(tool or ""):
        return False
    cur_args = current.get("args") if isinstance(current.get("args"), dict) else {}
    args = args if isinstance(args, dict) else {}
    for key in ("command", "cwd", "path"):
        if key in args or key in cur_args:
            if str(cur_args.get(key) or "") != str(args.get(key) or ""):
                return False
    return True


def has_authorized_call_context() -> bool:
    """当前线程是否处于经策略引擎放行/审批后的工具调用上下文（工具内部防御性判定用）。"""
    current = _CURRENT_CALL.get()
    return isinstance(current, dict) and bool(current.get("tool"))


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _workspace_str(workspace) -> str:
    if workspace is None:
        return ""
    from .paths import canonical_path

    try:
        return canonical_path(workspace)
    except Exception:  # noqa: BLE001
        return str(workspace)


def build_policy_snapshot(
    settings,
    *,
    workspace=None,
    workspace_trusted: bool | None = None,
    conversation_id: int | None = None,
    execution_env_override: str | None = None,
    plan_only: bool = False,
) -> dict:
    """构建随 state/checkpoint 持久化的策略快照（挂起恢复/子代理/交接不漂移）。"""
    from .mcp_trust import mcp_trust_snapshot
    from .trust import is_workspace_trusted

    env = execution_env(settings, execution_env_override)
    mode = effective_permission_mode(settings)
    trusted = (
        bool(workspace_trusted)
        if workspace_trusted is not None
        else bool(is_workspace_trusted(settings, workspace))
    )
    from .profile import strict_mode_enabled

    return {
        "version": 2,
        "mode": mode,
        "execution_env": env,
        "strict_mode": strict_mode_enabled(settings),
        "workspace": str(workspace) if workspace is not None else "",
        "workspace_key": _workspace_str(workspace),
        "workspace_trusted": trusted,
        "plan_only": bool(plan_only),
        "rules": rules_mod.snapshot_rules(settings, workspace, conversation_id),
        "mcp_trust": mcp_trust_snapshot(),
        "sandbox_auto_allow": bool(
            execution_env(settings, execution_env_override) == "docker"
            and _bool_setting(settings, "sandbox_auto_allow", False)
        ),
        # Docker 沙箱网络：none（默认，--network=none）/ proxy（协作式出网代理）。
        # 仅 network=none 时允许 auto+docker / sandbox_auto_allow 的免确认放行。
        "sandbox_network": _sandbox_network_setting(settings),
        "created_at": _now_iso(),
    }


def _sandbox_network_setting(settings) -> str:
    from ..runtime_config import effective_or

    try:
        value = str(effective_or(settings, "sandbox_network", "none") or "none").strip().lower()
    except Exception:  # noqa: BLE001
        return "none"
    return value if value in ("none", "proxy") else "none"


def _bool_setting(settings, key: str, fallback: bool = False) -> bool:
    from ..runtime_config import effective_or

    try:
        return bool(effective_or(settings, key, fallback))
    except Exception:  # noqa: BLE001
        return fallback


def _snapshot_mode(snapshot: dict, settings) -> str:
    raw = snapshot.get("mode") if isinstance(snapshot, dict) else None
    if raw:
        return normalize_permission_mode(raw)
    return effective_permission_mode(settings)


def _system_dir_label(path) -> str:
    """Windows 系统目录标记（用于审批卡风险提示；不改变是否可批准）。"""
    if os.name != "nt":
        return ""
    try:
        target = os.path.normcase(os.path.realpath(str(path)))
    except Exception:  # noqa: BLE001
        return ""
    roots = [
        ("Windows 系统目录", os.environ.get("SystemRoot") or r"C:\Windows"),
        ("Program Files", os.environ.get("ProgramFiles") or r"C:\Program Files"),
        (
            "Program Files (x86)",
            os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
        ),
        ("ProgramData", os.environ.get("ProgramData") or r"C:\ProgramData"),
    ]
    for label, raw_root in roots:
        try:
            root = os.path.normcase(os.path.realpath(str(raw_root)))
        except Exception:  # noqa: BLE001
            continue
        if target == root or target.startswith(root.rstrip("\\/") + os.sep):
            return label
    return ""


def _persistence_label(path) -> str:
    """用户级持久化/自启动落点标记（审批卡风险提示用；不改变是否可批准）。

    写进这些位置会在下次登录/开 shell 时自动执行或被加载，是提示注入改写的
    低成本持久化面；日常档下（工作区外普通路径免确认）仍要求一次人工确认。
    """
    try:
        target = os.path.normcase(os.path.realpath(str(path)))
    except Exception:  # noqa: BLE001
        return ""
    home = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    for rel, label in (
        (".bashrc", "shell 启动配置文件"),
        (".bash_profile", "shell 启动配置文件"),
        (".bash_login", "shell 启动配置文件"),
        (".profile", "shell 启动配置文件"),
        (".zshrc", "shell 启动配置文件"),
        (".zprofile", "shell 启动配置文件"),
        (".zshenv", "shell 启动配置文件"),
        (".config/fish/config.fish", "shell 启动配置文件"),
    ):
        rc = os.path.normcase(os.path.realpath(os.path.join(home, rel)))
        if target == rc:
            return label
    try:
        appdata = os.environ.get("APPDATA")
        if appdata:
            startup = os.path.normcase(
                os.path.realpath(
                    os.path.join(
                        appdata,
                        "Microsoft",
                        "Windows",
                        "Start Menu",
                        "Programs",
                        "Startup",
                    )
                )
            )
            if target.startswith(startup.rstrip("\\/") + os.sep):
                return "Windows 启动文件夹"
        docs = os.path.join(home, "Documents")
        for sub in ("PowerShell", "WindowsPowerShell"):
            prof = os.path.normcase(os.path.realpath(os.path.join(docs, sub)))
            if target.startswith(prof.rstrip("\\/") + os.sep):
                return "PowerShell 配置文件"
        if os.name != "nt":
            autostart = os.path.normcase(
                os.path.realpath(os.path.join(home, ".config", "autostart"))
            )
            if target.startswith(autostart.rstrip("\\/") + os.sep):
                return "自启动目录"
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _resolve_target(workspace, raw_path: str):
    """解析工具目标路径 → (真实 Path | None, 危险形态原因 | None)。"""
    from .paths import real_path, unsafe_path_shape

    raw = str(raw_path or "").strip()
    if not raw:
        return None, None
    shape = unsafe_path_shape(raw)
    if shape:
        return None, shape
    p = Path(raw).expanduser()
    if not p.is_absolute():
        if workspace is None:
            return None, None
        p = Path(workspace) / p
    try:
        return real_path(p), None
    except Exception:  # noqa: BLE001
        return None, None


def _write_path(tool: str, args: dict) -> str:
    if tool in WRITE_FILE_TOOLS:
        return str(args.get("path") or "")
    if tool == "file_tool":
        op = str(args.get("operation") or "").strip().lower()
        if op in ("write", "append", "edit", "delete", "move", "mkdir"):
            return str(args.get("path") or "")
    return ""


def _read_path(tool: str, args: dict) -> str:
    if tool in ("read_file", "grep_search"):
        return str(args.get("path") or "")
    if tool == "list_dir":
        return str(args.get("path") or ".")
    if tool == "file_tool":
        op = str(args.get("operation") or "").strip().lower()
        if op in ("read", "list", "search", "stat", "info"):
            return str(args.get("path") or "")
    return ""


def _outside_write_target(ctx: PolicyContext) -> Path | None:
    """写类工具目标是否落在工作区外（日常档据此要求人工确认；严格档工具层拒绝）。"""
    if ctx.tool not in WRITE_FILE_TOOLS and ctx.tool != "file_tool":
        return None
    raw = _write_path(ctx.tool, ctx.args or {})
    if not raw or ctx.workspace is None:
        return None
    target, shape = _resolve_target(ctx.workspace, raw)
    if shape or target is None:
        return None
    try:
        from .paths import canonical_path

        ws_key = canonical_path(ctx.workspace)
        target_key = canonical_path(target)
    except Exception:  # noqa: BLE001
        return None
    if target_key == ws_key or target_key.startswith(ws_key.rstrip("\\/") + os.sep):
        return None
    return target


def _high_risk_file_reason(protection) -> str:
    if protection.kind == "memory":
        return "修改项目记忆文件（AGENTS.md）需人工确认"
    if protection.kind == "git_control":
        return f"{protection.reason}（可植入任意命令）"
    return protection.reason


def build_remember_matcher(tool: str, args: dict, workspace=None, settings=None) -> dict | None:
    """审批卡「记住」时构造规则 matcher（命令/工作区内普通文件写；不可记住返回 None）。"""
    args = args or {}
    if tool in EXEC_TOOLS:
        command = str(args.get("command") or "")
        if not command or rules_mod.command_remember_reason(command) is not None:
            return None
        struct = rules_mod.normalize_command(command)
        if not struct:
            return None
        return {
            "tool": tool,
            "matcher": {
                "kind": "command",
                "program": struct["program"],
                "args_prefix": struct["args"],
            },
        }
    if tool in WRITE_FILE_TOOLS:
        raw = str(args.get("path") or "")
        rel = rules_mod.resolve_write_rel(workspace, raw)
        if rel is None:
            return None
        target, shape = _resolve_target(workspace, raw)
        if shape or target is None:
            return None
        if settings is not None:
            from .paths import classify_path

            try:
                if classify_path(settings, target).protected:
                    return None
            except Exception:  # noqa: BLE001
                return None
        return {
            "tool": tool,
            "matcher": {"kind": "path", "path": rel, "recursive": False, "tool": tool},
        }
    return None


class PermissionEngine:
    """单一决策入口：evaluate() 返回 Decision（纯计算、无副作用）。"""

    def __init__(self, settings, snapshot: dict | None = None, classifier=None):
        self.settings = settings
        self.snapshot = snapshot or {}
        self.classifier = classifier if classifier is not None else get_classifier(settings)

    # ---- 硬边界（step 2）----

    def _hard_boundary(self, ctx: PolicyContext, cap: str) -> Decision | None:
        from ..command_risk import high_risk_command
        from .paths import classify_path

        tool = ctx.tool
        args = ctx.args or {}
        if cap == CAP_WRITE:
            raw = _write_path(tool, args)
            if not raw:
                return None
            target, shape = _resolve_target(ctx.workspace, raw)
            if shape:
                return Decision(
                    "deny",
                    cap,
                    "unsafe_path",
                    "hard_boundary",
                    f"拒绝修改受保护路径（{shape}）：该位置属于控制面/密钥，"
                    "智能体不可修改，请在设置页或管理端操作。",
                    risk="high",
                )
            if target is None:
                return None
            try:
                protection = classify_path(ctx.settings, target)
            except Exception as exc:  # noqa: BLE001 - 判定失败按拒绝处理（fail-closed）
                return Decision(
                    "deny",
                    cap,
                    "protection_check_failed",
                    "hard_boundary",
                    f"无法判定目标路径是否受保护，已拒绝：{exc}",
                    risk="high",
                )
            if protection.write_hard_blocked:
                return Decision(
                    "deny",
                    cap,
                    "protected_path",
                    "hard_boundary",
                    f"拒绝修改受保护路径（{protection.reason}）：该位置属于控制面/密钥，"
                    "智能体不可修改，请在设置页或管理端操作。",
                    risk="high",
                )
            if protection.write_requires_confirm:
                if protection.kind == "memory" and self._daily_workspace_memory(
                    ctx, target
                ):
                    # 日常档：工作区内的 AGENTS.md 视为普通项目文件（对齐 Claude Code
                    # auto 对 CLAUDE.md 的处理）；严格档/工作区外/知问源码树仍要求确认
                    return self._strict_workspace_boundary(ctx, cap, target, tool)
                return Decision(
                    "ask",
                    cap,
                    "protected_confirm",
                    "high_risk",
                    _high_risk_file_reason(protection),
                    risk="high",
                    rememberable=False,
                )
            return self._strict_workspace_boundary(ctx, cap, target, tool)
        if cap == CAP_READ:
            raw = _read_path(tool, args)
            if not raw:
                return None
            target, shape = _resolve_target(ctx.workspace, raw)
            if shape:
                return Decision(
                    "deny",
                    cap,
                    "unsafe_path",
                    "hard_boundary",
                    f"拒绝读取受保护路径（{shape}）",
                    risk="high",
                )
            if target is None:
                return None
            try:
                protection = classify_path(ctx.settings, target)
            except Exception as exc:  # noqa: BLE001 - 判定失败按拒绝处理（fail-closed）
                return Decision(
                    "deny",
                    cap,
                    "protection_check_failed",
                    "hard_boundary",
                    f"无法判定目标路径是否受保护，已拒绝：{exc}",
                    risk="high",
                )
            if protection.read_blocked:
                return Decision(
                    "deny",
                    cap,
                    "protected_read",
                    "hard_boundary",
                    f"拒绝读取受保护路径（{protection.reason}）：该文件属于控制面/密钥，"
                    "不可由工具读取。",
                    risk="high",
                )
            return self._strict_workspace_boundary(ctx, cap, target, tool)
        if cap == CAP_EXEC:
            command = str(args.get("command") or "")
            if command:
                risk = high_risk_command(command)
                if risk:
                    return Decision(
                        "ask",
                        cap,
                        "high_risk_command",
                        "high_risk",
                        f"高危命令：{risk}",
                        risk="high",
                        rememberable=False,
                    )
        return None

    # ---- 严格档工作区边界（引擎层硬边界；工具层 _safe_path 另有防线）----

    def _daily_workspace_memory(self, ctx: PolicyContext, target) -> bool:
        """日常档：工作区内的 AGENTS.md 按普通项目文件处理（不强制确认）。

        与 Claude Code auto 对 CLAUDE.md 的处理一致（工作区内文件编辑直接放行）。
        以下情况仍要求确认：严格档、工作区外、知问自身源码树（harness root）内。
        """
        if ctx.workspace is None or target is None:
            return False
        from .paths import canonical_path, harness_root

        try:
            from .profile import daily_mode_enabled

            if not daily_mode_enabled(ctx.settings):
                return False
            ws_key = canonical_path(ctx.workspace)
            target_key = canonical_path(target)
            if not (
                target_key == ws_key
                or target_key.startswith(ws_key.rstrip("\\/") + os.sep)
            ):
                return False
            root = harness_root()
            if root is not None:
                root_key = canonical_path(root)
                if target_key == root_key or target_key.startswith(
                    root_key.rstrip("\\/") + os.sep
                ):
                    return False
            return True
        except Exception:  # noqa: BLE001 - 判定失败按需确认处理（fail-closed）
            return False

    def _strict_workspace_boundary(
        self, ctx: PolicyContext, cap: str, target, tool: str
    ) -> Decision | None:
        """严格档：文件读写路径必须落在工作区内（越界直接 deny，不可被规则/模式放行）。

        日常档不启用（工作区外普通路径照常放行，见 evaluate 的 system_directory 判定）。
        例外：``read_file`` 读取 ``data_dir/tool_results`` 的只读 carve-out
        （落盘的大工具输出，见 fs.py ``_resolve_read_path``）。
        """
        if ctx.workspace is None or target is None:
            return None
        from .paths import canonical_path

        try:
            from .profile import strict_mode_enabled

            if not strict_mode_enabled(ctx.settings):
                return None
        except Exception:  # noqa: BLE001 - 读不到档位按严格处理（fail-closed）
            pass
        try:
            ws_key = canonical_path(ctx.workspace)
            target_key = canonical_path(target)
        except Exception:  # noqa: BLE001
            return None
        if target_key == ws_key or target_key.startswith(
            ws_key.rstrip("\\/") + os.sep
        ):
            return None
        if cap == CAP_READ and tool == "read_file":
            try:
                data_dir = getattr(ctx.settings, "data_dir", None)
                if data_dir:
                    from pathlib import Path

                    from .paths import TOOL_RESULTS_DIRNAME

                    root = canonical_path(Path(data_dir) / TOOL_RESULTS_DIRNAME)
                    if target_key == root or target_key.startswith(
                        root.rstrip("\\/") + os.sep
                    ):
                        return None
            except Exception:  # noqa: BLE001
                pass
        return Decision(
            "deny",
            cap,
            "outside_workspace",
            "hard_boundary",
            f"严格档下只能访问工作区内的路径（工作区：{ctx.workspace}）；"
            "请使用工作区内的相对路径",
            risk="high",
        )

    # ---- MCP 分支 ----

    def _decide_mcp(self, ctx: PolicyContext, cap: str, mode: str) -> Decision:
        mcp = ctx.mcp or {}
        tool_name = str(mcp.get("tool") or ctx.tool)
        if cap == CAP_MCP_READ or mcp.get("trusted"):
            return Decision("allow", CAP_MCP_READ, "mcp_trust", "mcp_trust")
        if mode == MODE_READONLY:
            return Decision(
                "deny",
                cap,
                "readonly_denied",
                "readonly_mode",
                f"{READONLY_DENY_HINT}（MCP 工具 {tool_name} 未在只读信任清单中）",
            )
        if cap == CAP_MCP_INTERACTIVE or not mcp.get("eligible"):
            reason = f"MCP 交互/执行类工具（{tool_name}）有副作用，任何时候都需要人工确认"
            return Decision(
                "ask",
                CAP_MCP_INTERACTIVE,
                "mcp_interactive",
                "mcp_interactive",
                reason,
                risk="high",
                rememberable=False,
            )
        ask = Decision(
            "ask",
            CAP_MCP_UNTRUSTED,
            "mcp_untrusted",
            "mcp_untrusted",
            "",
            risk="normal",
            rememberable=False,
        )
        if self._daily_auto_classifier(ctx, mode):
            server = str(mcp.get("server_name") or mcp.get("server_id") or "")
            return self._classifier_gate(
                ctx,
                CAP_MCP_UNTRUSTED,
                ctx.workspace,
                mode,
                trigger=f"mcp_untrusted:{server}/{tool_name}",
                ask=ask,
            )
        return ask

    # ---- 主入口 ----

    def precheck(self, ctx: PolicyContext) -> Decision | None:
        """只跑硬边界（用于决定是否跳过 PreToolUse hook：硬拒绝不跑 hook）。"""
        cap = classify_tool(ctx.tool, ctx.args, mcp=ctx.mcp)
        return self._hard_boundary(ctx, cap)

    def evaluate(self, ctx: PolicyContext) -> Decision:
        mode = _snapshot_mode(self.snapshot, self.settings)
        # 分类器阻断回退（Phase 3 §3.5）：按会话连续 3 次 / 累计 20 次未放行后，
        # 该会话暂停 auto 回退 manual（不全局锁死其它会话；切回 auto 时重置）
        paused_auto = False
        if mode == MODE_AUTO and ctx.conversation_id is not None:
            if is_auto_paused(ctx.conversation_id):
                mode = MODE_MANUAL
                paused_auto = True
        cap = classify_tool(ctx.tool, ctx.args, mcp=ctx.mcp)
        workspace = ctx.workspace
        trusted = bool(self.snapshot.get("workspace_trusted", False))
        if trusted:
            try:
                from .trust import is_workspace_trusted

                trusted = bool(is_workspace_trusted(self.settings, workspace))
            except Exception:  # noqa: BLE001
                trusted = True
        ctx.snapshot.setdefault("workspace_trusted", trusted)
        command = str((ctx.args or {}).get("command") or "")

        # 2. 硬边界
        boundary = self._hard_boundary(ctx, cap)
        if boundary is not None:
            if boundary.outcome == "deny":
                return boundary
            if ctx.hook_denied:
                # PreToolUse hook 否决先于高危边界的人工确认：不弹一张批准后
                # 仍会被 hook 拦下的审批卡（veto 在提问前）
                return Decision(
                    "deny",
                    cap,
                    "hook_denied",
                    "hook",
                    str(ctx.hook_denied),
                    risk=boundary.risk,
                )
            # 高危确认底线：plan_only / readonly 下改为直接拒绝（收紧）
            if ctx.plan_only and cap not in PLAN_ALLOWED_CAPABILITIES:
                return Decision(
                    "deny",
                    cap,
                    "plan_only",
                    "plan_only",
                    PLAN_ONLY_MCP_HINT if cap.startswith("mcp_") else PLAN_ONLY_DENY_HINT,
                    risk=boundary.risk,
                )
            if mode == MODE_READONLY:
                return Decision(
                    "deny",
                    cap,
                    "readonly_denied",
                    "readonly_mode",
                    f"{READONLY_DENY_HINT}（{ctx.tool} 在只读模式下直接拒绝）",
                    risk=boundary.risk,
                )
            if boundary.reason_code == "protected_confirm" and self._daily_auto_classifier(
                ctx, mode
            ):
                # 日常档 auto：受保护路径写确认交给分类器（对齐 Claude Code：protected paths
                # 在 auto 下交分类器决定）；T3 高危命令（high_risk_command）不接管
                return self._classifier_gate(
                    ctx,
                    cap,
                    workspace,
                    mode,
                    trigger=f"protected_confirm:{boundary.reason}",
                    ask=boundary,
                )
            return boundary

        # 3. PreToolUse hook（调用方前置运行，veto 在提问前）
        if ctx.hook_denied:
            return Decision(
                "deny", cap, "hook_denied", "hook", str(ctx.hook_denied)
            )

        # 4. 计划模式：按 capability 白名单拦截
        if ctx.plan_only and cap not in PLAN_ALLOWED_CAPABILITIES:
            return Decision(
                "deny",
                cap,
                "plan_only",
                "plan_only",
                PLAN_ONLY_MCP_HINT if cap.startswith("mcp_") else PLAN_ONLY_DENY_HINT,
            )

        # 5. 规则匹配（deny > ask > allow）
        rule_list = self.snapshot.get("rules") or []
        matched = rules_mod.matched_rules(rule_list, ctx.tool, ctx.args, workspace)
        deny_rule = next((r for r in matched if r.get("effect") == "deny"), None)
        if deny_rule is not None:
            return Decision(
                "deny",
                cap,
                "rule_deny",
                "deny_rule",
                _rule_reason(deny_rule, "命中拒绝规则"),
            )
        # 6. 只读模式硬拒绝（C2）：在 ask/allow 规则之前生效——readonly 下写/命令
        # 不弹审批卡，规则也不能把它变成可批准项（deny 规则仍优先于只读放行）
        if mode == MODE_READONLY:
            if cap in (CAP_MCP_READ, CAP_MCP_UNTRUSTED, CAP_MCP_INTERACTIVE):
                return self._decide_mcp(ctx, cap, mode)
            if cap in READONLY_CAPABILITIES:
                return Decision("allow", cap, "readonly_safe", "mode")
            return Decision(
                "deny",
                cap,
                "readonly_denied",
                "readonly_mode",
                f"{READONLY_DENY_HINT}（{ctx.tool} 在只读模式下直接拒绝）",
            )
        ask_rule = next((r for r in matched if r.get("effect") == "ask"), None)
        if ask_rule is not None:
            return Decision(
                "ask",
                cap,
                "rule_ask",
                "ask_rule",
                _rule_reason(ask_rule, "命中询问规则"),
                rememberable=False,
            )
        allow_rule = next((r for r in matched if r.get("effect") == "allow"), None)
        if (
            allow_rule is not None
            and self._daily_auto_classifier(ctx, mode)
            and rules_mod.is_broad_allow_rule(allow_rule)
        ):
            # 宽泛 allow 规则在 auto + 分类器下失效（对齐 Claude Code：进入 auto 时丢弃
            # 宽泛 allow，如整工具放行/程序级无参数规则/整工作区通配；窄规则仍生效）
            allow_rule = None

        # 6. 模式判定
        if cap in (CAP_MCP_READ, CAP_MCP_UNTRUSTED, CAP_MCP_INTERACTIVE):
            return self._decide_mcp(ctx, cap, mode)

        # C5：未信任工作区只读——写文件与命令需显式确认（readonly 已在上面拒绝）
        if not trusted and cap in (CAP_WRITE, CAP_EXEC, CAP_DATA_WRITE):
            return Decision(
                "ask",
                cap,
                "untrusted_workspace",
                "untrusted_workspace",
                "",
                rememberable=False,
            )

        if mode == MODE_BYPASS:
            return Decision("allow", cap, "bypass", "mode")

        # 对外副作用（§4.2）：manual/auto 下必须人工确认，allow 规则不可覆盖，
        # 也不可「记住」（bypass 已在上面放行；readonly 已拒绝）
        if cap == CAP_EXEC and command:
            ext = external_side_effect_reason(command)
            if ext:
                ask = Decision(
                    "ask",
                    cap,
                    "external_side_effect",
                    "external_side_effect",
                    f"对外副作用（{ext}）：需要人工确认",
                    risk="high",
                    rememberable=False,
                )
                if self._daily_auto_classifier(ctx, mode):
                    return self._classifier_gate(
                        ctx,
                        cap,
                        workspace,
                        mode,
                        trigger=f"external_side_effect:{ext}",
                        ask=ask,
                    )
                return ask

        # 日常档：普通工作区外文件与工作区内一样直接放行（复刻 Claude Code 体验）；
        # 仅写入 Windows 系统目录 / 用户级持久化落点（shell rc、启动文件夹等）时
        # 弹一次高风险确认（受保护路径已在上方硬边界拦截）。
        # 先于通用 allow 规则判定：宽泛规则（如 tool=write_file）不得盖掉高风险确认。
        if cap == CAP_WRITE:
            from .profile import strict_mode_enabled

            if not strict_mode_enabled(ctx.settings):
                outside = _outside_write_target(ctx)
                if outside is not None:
                    sys_label = _system_dir_label(outside)
                    if sys_label:
                        ask = Decision(
                            "ask",
                            cap,
                            "system_directory",
                            "system_directory",
                            f"即将修改系统目录文件：{outside}（仅本次批准，不自动记住）",
                            risk="high",
                            rememberable=False,
                        )
                        if self._daily_auto_classifier(ctx, mode):
                            return self._classifier_gate(
                                ctx,
                                cap,
                                workspace,
                                mode,
                                trigger=f"system_directory:{sys_label}",
                                ask=ask,
                            )
                        return ask
                    persist_label = _persistence_label(outside)
                    if persist_label:
                        ask = Decision(
                            "ask",
                            cap,
                            "system_directory",
                            "system_directory",
                            f"即将修改用户级持久化位置（{persist_label}）：{outside}"
                            "（仅本次批准，不自动记住）",
                            risk="high",
                            rememberable=False,
                        )
                        if self._daily_auto_classifier(ctx, mode):
                            return self._classifier_gate(
                                ctx,
                                cap,
                                workspace,
                                mode,
                                trigger=f"persistence:{persist_label}",
                                ask=ask,
                            )
                        return ask

        if allow_rule is not None and cap not in (CAP_MCP_READ, CAP_MCP_UNTRUSTED, CAP_MCP_INTERACTIVE):
            return Decision(
                "allow",
                cap,
                "rule_allow",
                str(allow_rule.get("source") or "allow_rule"),
            )

        # 计划确认权限包（Phase 2 / Q6）：作用域 = 本次计划执行段（过期/换工作区失效）；
        # 只覆盖写/命令/数据写入；前面的硬边界、deny/ask 规则、readonly/plan_only、
        # 高危命令、对外副作用与未信任工作区检查都已提前 return，权限包不可绕过它们。
        if cap in (CAP_WRITE, CAP_EXEC, CAP_DATA_WRITE):
            from .plan_bundle import active_bundle_rules

            bundle_rules = active_bundle_rules(
                self.snapshot.get("plan_bundle"), workspace
            )
            if bundle_rules:
                bundle_matched = rules_mod.matched_rules(
                    bundle_rules, ctx.tool, ctx.args, workspace
                )
                if any(r.get("effect") == "allow" for r in bundle_matched):
                    return Decision(
                        "allow",
                        cap,
                        "plan_bundle",
                        "plan_bundle",
                        "命中本次计划权限包",
                    )

        env = str(self.snapshot.get("execution_env") or execution_env(self.settings))
        if mode == MODE_AUTO:
            if cap in (CAP_READ, CAP_NET_READ, CAP_FLOW, CAP_WRITE, CAP_DATA_WRITE, CAP_CONTROL):
                return Decision("allow", cap, "auto_safe", "mode")
            if cap == CAP_USER_TOOL:
                from .profile import daily_mode_enabled

                if daily_mode_enabled(ctx.settings):
                    # 日常档：用户自写工具（用户自己放进 user_tools/ 的代码，该目录
                    # 属控制面、agent 文件工具写不进去）直接放行；严格档保持逐项确认
                    return Decision("allow", cap, "user_tool_daily", "mode")
                return Decision("ask", cap, "user_tool", "mode", rememberable=False)
            if cap == CAP_EXEC:
                if env == "docker" and str(self.snapshot.get("sandbox_network") or "none") == "none":
                    return Decision("allow", cap, "docker_auto", "mode")
                if command and self._t0_ok(command, workspace):
                    return Decision("allow", cap, "t0_readonly", "mode")
                if command and self._t1_ok(command):
                    # 日常档 T1 预置：已知开发命令（pytest / npm test 等）直接放行，
                    # 复刻 Claude Code 的少打扰体验；严格档仍走「首次 ask 并记住」
                    return Decision("allow", cap, "t1_dev_command", "mode")
                ask = Decision(
                    "ask",
                    cap,
                    "t2_ask",
                    "mode",
                    "",
                    rememberable=self._rememberable(ctx, cap, command),
                )
                if not self._classifier_enabled():
                    return ask
                return self._classifier_gate(
                    ctx,
                    cap,
                    workspace,
                    mode,
                    trigger="t2_command",
                    ask=ask,
                )
            return Decision(
                "ask",
                cap,
                "mode_ask",
                "mode",
                rememberable=self._rememberable(ctx, cap, command),
            )

        # manual
        if cap in (CAP_READ, CAP_NET_READ, CAP_FLOW):
            return Decision("allow", cap, "manual_safe", "mode")
        if cap == CAP_CONTROL:
            return Decision("deny", cap, "manual_handoff", "mode", MANUAL_HANDOFF_HINT)
        if cap == CAP_USER_TOOL:
            return Decision(
                "ask",
                cap,
                "user_tool",
                "mode",
                AUTO_PAUSED_HINT if paused_auto else "",
                rememberable=False,
            )
        if cap == CAP_EXEC:
            if command:
                if (
                    self.snapshot.get("sandbox_auto_allow")
                    and str(self.snapshot.get("sandbox_network") or "none") == "none"
                ):
                    return Decision("allow", cap, "sandbox", "sandbox")
                if self._t0_ok(command, workspace):
                    return Decision("allow", cap, "t0_readonly", "mode")
            return Decision(
                "ask",
                cap,
                "manual_ask",
                "mode",
                AUTO_PAUSED_HINT if paused_auto else "",
                rememberable=self._rememberable(ctx, cap, command),
            )
        # write / data_write
        return Decision(
            "ask",
            cap,
            "manual_ask",
            "mode",
            AUTO_PAUSED_HINT if paused_auto else "",
            rememberable=self._rememberable(ctx, cap, command),
        )

    # ---- 辅助 ----

    def _t0_ok(self, command: str, workspace) -> bool:
        if not command:
            return False
        if not posix_t0_available(self.settings):
            return False
        from ..command_risk import safe_readonly_command

        try:
            from .profile import daily_mode_enabled

            return (
                safe_readonly_command(
                    command,
                    workspace=workspace,
                    settings=self.settings,
                    allow_outside=daily_mode_enabled(self.settings),
                )
                is None
            )
        except Exception:  # noqa: BLE001
            return False

    def _t1_ok(self, command: str) -> bool:
        """日常档 T1 预置：已知开发命令（pytest / python -m pytest / npm test 等）自动放行。

        仅日常档 + auto 生效（调用点在 auto 分支）；严格档保持设计稿 §4.3 的
        「首次 ask，命中规则才 allow」语义。命令结构先过 ``command_rule_usable``
        （单条、无复合/重定向/变量/解释器内联/高危），再确认属于已知开发命令表。
        """
        if not command:
            return False
        if not posix_t0_available(self.settings):
            return False
        try:
            from .profile import daily_mode_enabled

            if not daily_mode_enabled(self.settings):
                return False
            if not rules_mod.is_safe_dev_command(command):
                return False
            return rules_mod.command_rule_usable(command) is None
        except Exception:  # noqa: BLE001
            return False

    def _rememberable(self, ctx: PolicyContext, cap: str, command: str) -> bool:
        if not bool(self.snapshot.get("workspace_trusted", False)):
            return False
        if cap == CAP_EXEC and command:
            return rules_mod.command_remember_reason(command) is None
        if cap == CAP_WRITE:
            return (
                build_remember_matcher(
                    ctx.tool, ctx.args, ctx.workspace, self.settings
                )
                is not None
            )
        return False

    def _classifier_enabled(self) -> bool:
        """分类器已启用且当前可用（LLMClassifier 需有可解析的供应商配置）。"""
        cls = self.classifier
        if cls is None or not bool(getattr(cls, "enabled", False)):
            return False
        avail = getattr(cls, "available", None)
        if callable(avail):
            try:
                return bool(avail())
            except Exception:  # noqa: BLE001
                return False
        return True

    def _daily_auto_classifier(self, ctx: PolicyContext, mode: str) -> bool:
        """日常档 auto + 分类器可用：原本要 ask 的日常拦截交给分类器。"""
        if mode != MODE_AUTO or not self._classifier_enabled():
            return False
        try:
            from .profile import daily_mode_enabled

            return daily_mode_enabled(ctx.settings)
        except Exception:  # noqa: BLE001
            return False

    def _classifier_gate(
        self,
        ctx: PolicyContext,
        cap: str,
        workspace,
        mode: str,
        *,
        trigger: str,
        ask: Decision,
    ) -> Decision:
        """把原本会 ask 的决策交给分类器并记录会话阻断计数。

        - allow → allow / classifier_allow；deny → deny / classifier_deny；
        - ask 或无结论（None）→ 保留原 ask（附分类器建议原因与暂停提示）。
        """
        verdict = self._run_classifier(ctx, cap, workspace, mode, trigger=trigger)
        paused_now = record_classifier_result(
            ctx.conversation_id,
            verdict.outcome if verdict is not None else "ask",
        )
        if verdict is not None and verdict.outcome == "allow":
            return Decision(
                "allow", cap, "classifier_allow", "classifier", verdict.reason
            )
        if verdict is not None and verdict.outcome == "deny":
            reason = verdict.reason or ""
            if paused_now:
                reason = f"{reason}；{AUTO_PAUSED_HINT}" if reason else AUTO_PAUSED_HINT
            return Decision("deny", cap, "classifier_deny", "classifier", reason)
        reasons: list[str] = []
        if ask.reason:
            reasons.append(ask.reason)
        if verdict is not None and verdict.reason:
            reasons.append(f"分类器建议确认：{verdict.reason}")
        if paused_now:
            reasons.append(AUTO_PAUSED_HINT)
        return Decision(
            "ask",
            cap,
            ask.reason_code,
            ask.policy_source,
            "；".join(reasons),
            risk=ask.risk,
            rememberable=ask.rememberable,
            classifier_needed=True,
        )

    def _run_classifier(
        self,
        ctx: PolicyContext,
        cap: str,
        workspace,
        mode: str = "auto",
        *,
        trigger: str = "",
    ):
        if self.classifier is None:
            return None
        try:
            # 防提示注入：只传工具名/命令/能力/问题摘要/语境摘要，不传网页正文或工具输出
            return self.classifier.classify(
                tool=ctx.tool,
                args=ctx.args,
                capability=cap,
                question=str(ctx.question or "")[:400],
                workspace=_workspace_str(workspace),
                mode=str(mode or "auto"),
                trigger=str(trigger or ""),
                context=str(ctx.context or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 分类器异常按无结论（ask）处理
            logger.debug("权限分类器调用失败：%s", exc)
            return None


def _rule_reason(rule: dict, prefix: str) -> str:
    rid = str(rule.get("id") or "")
    scope = str(rule.get("scope") or "user")
    created = str(rule.get("created_by") or "")
    return f"{prefix}（{scope}{'/' + created if created else ''}，id={rid}）"


# ---------------- 便捷函数（供 tools 节点 / 子代理 / 测试调用） ----------------


def evaluate(
    settings,
    tool: str,
    args: dict | None = None,
    *,
    snapshot: dict | None = None,
    workspace=None,
    plan_only: bool = False,
    hook_denied: str = "",
    mcp: dict | None = None,
    conversation_id: int | None = None,
    question: str = "",
    classifier=None,
    context: str = "",
) -> Decision:
    """一次性判定（未传 snapshot 时按当前设置/工作区构建快照）。"""
    if workspace is None and snapshot:
        ws = str(snapshot.get("workspace") or "")
        workspace = ws or None
    if snapshot is None:
        snapshot = build_policy_snapshot(
            settings,
            workspace=workspace,
            conversation_id=conversation_id,
            plan_only=plan_only,
        )
    engine = PermissionEngine(settings, snapshot, classifier=classifier)
    return engine.evaluate(
        PolicyContext(
            tool=tool,
            args=dict(args or {}),
            settings=settings,
            workspace=workspace,
            snapshot=snapshot,
            plan_only=plan_only,
            hook_denied=hook_denied,
            mcp=mcp,
            conversation_id=conversation_id,
            question=question,
            classifier=classifier,
            context=context,
        )
    )


def tighten_rules(snapshot_rules: list[dict], settings, workspace, conversation_id) -> list[dict]:
    """恢复段收紧优先：把实时新增的 deny 规则并入快照规则（不引入新 allow）。"""
    try:
        live = rules_mod.snapshot_rules(settings, workspace, conversation_id)
    except Exception:  # noqa: BLE001
        return snapshot_rules
    existing_ids = {str(r.get("id") or "") for r in snapshot_rules}
    extra = [
        r
        for r in live
        if r.get("effect") == "deny" and str(r.get("id") or "") not in existing_ids
    ]
    return [*snapshot_rules, *extra] if extra else snapshot_rules

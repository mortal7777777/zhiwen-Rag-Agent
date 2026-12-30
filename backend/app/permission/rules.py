"""规则模型（权限模型 v2 · Phase 1 §3.8）：作用域化 allow/ask/deny 规则。

- 存储：``app_meta`` 键 ``permission_rules``（JSON，带 ``schema_version``），位于工作区外，
  不进 ``EDITABLE_KEYS`` / 设置表单；
- 三种作用域：``user``（全局用户规则）/ ``workspace``（规范化工作区路径，默认 30 天过期）/
  ``session``（会话内存储，进程内内存，随会话生命周期；不落库）；
- 优先级由引擎保证：``hard_boundary`` > 任意作用域 ``deny`` > 任意作用域 ``ask`` >
  ``allow``；同一层级内更具体作用域优先（session > workspace > user）；
- matcher 保存**规范化结构**而非原文前缀：
  - command：``{"kind": "command", "program": "pytest", "args_prefix": []}``；
  - path：``{"kind": "path", "path": "notes/a.md", "recursive": false}``（限工作区内）；
  - tool：``{"kind": "tool", "tool": "write_skill"}``；
  - mcp：``{"kind": "mcp", "server_id": "...", "tool": "..."}``；
- 禁止对控制面/用户工具建 allow 规则、禁止通配符/解释器规则（T1 安全开发命令除外，
  见 ``is_safe_dev_command``）；
- 旧 ``command_allowlist`` 仍兼容读取：``legacy_allowlist_rules`` 按 ``allowlist_eligible``
  过滤（复合/解释器/高危/宽泛条目跳过并记录原因），由引擎与规则一起生效；
  ``migrate_legacy_allowlist`` 可显式转为持久用户规则。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import threading
import uuid
from datetime import datetime, timedelta, timezone

from ..db import repository as repo
from .capabilities import (
    CAP_EXEC,
    CAP_FLOW,
    CAP_NET_READ,
    CAP_READ,
    CAP_WRITE,
    EXEC_TOOLS,
    WRITE_FILE_TOOLS,
    is_control_tool_name,
)

logger = logging.getLogger(__name__)

META_KEY = "permission_rules"
SCHEMA_VERSION = 1
WORKSPACE_RULE_TTL_DAYS = 30

_lock = threading.Lock()
# None = 尚未从 DB 加载
_cache: list[dict] | None = None
# 会话作用域规则（进程内）：{conversation_id(str): [rule, ...]}
_session_rules: dict[str, list[dict]] = {}

_SCOPE_PRIORITY = {"session": 3, "workspace": 2, "user": 1}
_EFFECTS = ("deny", "ask", "allow")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse_ts(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def _is_expired(rule: dict, now: datetime | None = None) -> bool:
    expires = _parse_ts(rule.get("expires_at"))
    if expires is None:
        return False
    now = now or datetime.now(timezone.utc).astimezone()
    return expires <= now


def _parse_store(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("permission_rules 解析失败：%s", exc)
        return []
    if isinstance(data, dict):
        rules = data.get("rules")
    elif isinstance(data, list):
        rules = data
    else:
        rules = None
    if not isinstance(rules, list):
        return []
    return [dict(item) for item in rules if isinstance(item, dict)]


def _load_from_db() -> list[dict]:
    try:
        from ..db.database import SessionLocal, db_ready

        if not db_ready or SessionLocal is None:
            return []
        session = SessionLocal()
        try:
            raw = repo.get_meta(session, META_KEY)
        finally:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        return _parse_store(raw)
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取权限规则失败：%s", exc)
        return []


def _persistent() -> list[dict]:
    global _cache
    with _lock:
        if _cache is None:
            _cache = _load_from_db()
        return [dict(r) for r in _cache]


def _save_persistent(db, rules: list[dict]) -> None:
    global _cache
    with _lock:
        _cache = [dict(r) for r in rules]
        if db is not None:
            payload = {"schema_version": SCHEMA_VERSION, "rules": list(rules)}
            repo.set_meta(db, META_KEY, json.dumps(payload, ensure_ascii=False))


def reset_rules_cache() -> None:
    """清空进程内缓存（测试/重新加载用）。"""
    global _cache
    with _lock:
        _cache = None
        _session_rules.clear()


# ---------------- 命令结构规范化 ----------------


def _basename(program: str) -> str:
    base = str(program or "").strip().strip("\"'").replace("\\", "/").rsplit("/", 1)[-1]
    base = base.lower()
    return re.sub(r"\.(?:exe|cmd|bat|com)$", "", base)


def normalize_command(command: str) -> dict | None:
    """把命令行解析为规范化结构：``{program, args}``（空白/引号差异归一）。"""
    raw = str(command or "").strip()
    if not raw or "\n" in raw or "\r" in raw:
        return None
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    return {"program": _basename(tokens[0]), "args": [str(t) for t in tokens[1:]]}


# 对外副作用命令（§4.2：manual/auto 下必须人工确认，不可记住；bypass 放行）
_EXTERNAL_SIDE_EFFECTS = (
    ("git", ("push",), "git push 推送远端"),
    ("gh", ("pr", "create"), "创建 PR"),
    ("gh", ("pr", "merge"), "合并 PR"),
    ("gh", ("pr", "comment"), "PR 评论"),
    ("gh", ("issue", "create"), "创建 Issue"),
    ("gh", ("release", "create"), "发布 Release"),
    ("npm", ("publish",), "发布 npm 包"),
    ("pnpm", ("publish",), "发布 npm 包"),
    ("yarn", ("publish",), "发布 npm 包"),
    ("twine", ("upload",), "上传 PyPI 包"),
    ("docker", ("push",), "推送镜像"),
)


def external_side_effect_reason(command: str) -> str | None:
    """对外副作用命令（push/PR/发布/推送镜像等）：manual/auto 必须人工确认。"""
    struct = normalize_command(command)
    if not struct:
        return None
    prog = struct["program"]
    args = struct["args"]
    for want_prog, prefix, label in _EXTERNAL_SIDE_EFFECTS:
        if (
            prog == want_prog
            and len(args) >= len(prefix)
            and tuple(args[: len(prefix)]) == prefix
        ):
            return label
    return None


_DEV_SCRIPTS = frozenset({"test", "build", "lint"})
_DEV_PROGRAM_ONLY = frozenset({"pytest", "ruff", "tsc"})


def is_safe_dev_command(command: str) -> bool:
    """§4.3 T1 已知开发命令（明确列出的形态，可被记住；解释器内联代码永不进规则）。"""
    struct = normalize_command(command)
    if not struct:
        return False
    prog = struct["program"]
    args = struct["args"]
    if prog == "pytest":
        return True
    if prog in ("python", "python3", "py"):
        return len(args) >= 2 and args[0] == "-m" and args[1] == "pytest"
    if prog in ("npm", "pnpm", "yarn"):
        if args and args[0] == "test":
            return True
        if args and args[0] in _DEV_SCRIPTS:
            return True
        if len(args) >= 2 and args[0] in ("run", "run-script") and args[1] in _DEV_SCRIPTS:
            return True
        return False
    if prog == "ruff":
        if args and args[0] not in ("check",) and not args[0].startswith("-"):
            return False
        return not any(
            a == "--fix"
            or a.startswith("--fix=")
            or a.startswith("--fix-only")
            or a == "--unsafe-fixes"
            for a in args
        )
    if prog == "tsc":
        return "--noEmit" in args
    return False


def _is_broad_program_rule(program: str, args_prefix: list[str]) -> bool:
    if args_prefix:
        return False
    return program not in _DEV_PROGRAM_ONLY


def command_remember_reason(command: str) -> str | None:
    """该命令能否被审批卡「记住」（None=可以；否则给出原因）。"""
    from ..command_risk import allowlist_eligible

    ext = external_side_effect_reason(command)
    if ext:
        return f"对外副作用（{ext}）"
    reason = allowlist_eligible(command)
    if reason is None:
        return None
    if reason == "解释器命令" and is_safe_dev_command(command):
        return None
    return reason


def command_rule_usable(command: str) -> str | None:
    """已匹配规则时对命令再做结构安全检查（None=可以自动放行）。"""
    from ..command_risk import (
        _compound_reason,
        allowlist_prefix_can_override,
        high_risk_command,
    )
    from .command_policy import strict_readonly_command

    raw = str(command or "")
    if "\n" in raw or "\r" in raw:
        return "命令包含多行"
    if not raw.strip():
        return "命令为空"
    if "`" in raw or "$" in raw or "~" in raw:
        return "命令含命令替换/变量/主目录展开"
    risk = high_risk_command(raw)
    if risk:
        return f"高危命令（{risk}）"
    compound = _compound_reason(raw)
    if compound:
        return compound
    reason = strict_readonly_command(raw)
    if reason is not None and not allowlist_prefix_can_override(reason):
        return reason
    from ..command_risk import is_interpreter_command

    if is_interpreter_command(raw) and not is_safe_dev_command(raw):
        return "解释器命令"
    return None


# ---------------- 作用域/规范化匹配 ----------------


def session_scope_key(conversation_id) -> str:
    try:
        return f"conv:{int(conversation_id)}"
    except (TypeError, ValueError):
        return ""


def _canonical_workspace(workspace) -> str:
    if workspace is None or not str(workspace).strip():
        return ""
    from .paths import canonical_path

    try:
        return canonical_path(workspace)
    except Exception:  # noqa: BLE001
        return ""


def resolve_write_rel(workspace, raw_path: str) -> str | None:
    """把写工具的相对/绝对路径解析为工作区内规范相对路径（POSIX、小写键）。"""
    if workspace is None or not str(raw_path or "").strip():
        return None
    from pathlib import Path

    from .paths import canonical_path, real_path, unsafe_path_shape

    raw = str(raw_path).strip()
    if unsafe_path_shape(raw):
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path(workspace) / p
    try:
        target = real_path(p)
    except Exception:  # noqa: BLE001
        return None
    ws = real_path(workspace)
    ws_key = canonical_path(ws)
    target_key = canonical_path(target)
    if target_key != ws_key and not target_key.startswith(
        ws_key.rstrip("\\/") + os.sep
    ):
        return None
    try:
        rel = os.path.relpath(str(target), str(ws)).replace("\\", "/")
    except ValueError:
        return None
    return rel.lower() if os.name == "nt" else rel


_TOOL_RULE_ALLOW_CAPABILITIES = frozenset({CAP_READ, CAP_NET_READ, CAP_FLOW})


def _tool_rule_allow_safe(tool_name: str) -> bool:
    """tool 型 allow 规则只允许用于「本来就是自动放行」的能力（只读/联网只读/流程）。

    tool 型匹配器不看参数，对 exec/write/data_write/user_tool/未知工具建 allow
    等价于 ``Bash(*)``/``Write(**)`` 之类的宽泛规则（设计稿 §3.8 明令禁止）。
    """
    from .capabilities import classify_tool

    return classify_tool(str(tool_name or "")) in _TOOL_RULE_ALLOW_CAPABILITIES


def is_broad_allow_rule(rule: dict) -> bool:
    """宽泛 allow 规则（对齐 Claude Code：进入 auto 时丢弃宽泛 allow，窄规则保留）。

    - tool 型：不看参数，等价于整工具放行（Bash(*) / Write(**)）；
    - command 型：程序级无参数规则（pytest/ruff/tsc 等已知开发命令除外）；
    - path 型：整个工作区通配（"." + recursive）；
    - mcp 型：服务器级（未限定工具名）。
    """
    if not isinstance(rule, dict) or rule.get("effect") != "allow":
        return False
    matcher = rule.get("matcher") or {}
    kind = str(matcher.get("kind") or "")
    if kind == "tool":
        return True
    if kind == "command":
        program = str(matcher.get("program") or "").strip().lower()
        args_prefix = [str(a) for a in (matcher.get("args_prefix") or [])]
        if not program or program == "*":
            return True
        return _is_broad_program_rule(program, args_prefix) and program not in _DEV_PROGRAM_ONLY
    if kind == "path":
        path = str(matcher.get("path") or "").replace("\\", "/").strip().lower()
        return bool(matcher.get("recursive")) and path in (".", "./", "", "*", "**")
    if kind == "mcp":
        return not str(matcher.get("tool") or "").strip()
    return False


def _match_command_matcher(matcher: dict, command: str) -> bool:
    struct = normalize_command(command)
    if not struct:
        return False
    program = str(matcher.get("program") or "").strip().lower()
    if not program or program == "*":
        return False
    if struct["program"] != program:
        return False
    prefix = [str(a) for a in (matcher.get("args_prefix") or [])]
    args = struct["args"]
    if len(args) < len(prefix):
        return False
    return args[: len(prefix)] == prefix


def _match_path_matcher(matcher: dict, tool: str, args: dict, workspace) -> bool:
    if workspace is None:
        return False
    if tool not in WRITE_FILE_TOOLS and tool != "file_tool":
        return False
    if tool == "file_tool":
        op = str(args.get("operation") or "").strip().lower()
        if op not in ("write", "append", "edit", "delete", "move", "mkdir"):
            return False
    rule_tool = str(matcher.get("tool") or "").strip()
    if rule_tool and rule_tool != tool:
        return False
    rel = resolve_write_rel(workspace, str(args.get("path") or ""))
    if rel is None:
        return False
    target = str(matcher.get("path") or "").replace("\\", "/").strip().lower() if os.name == "nt" else str(matcher.get("path") or "").replace("\\", "/").strip()
    if not target:
        return False
    if target in (".", "./") and matcher.get("recursive"):
        # 计划权限包："." + recursive = 整个工作区（仍受硬边界/保护路径约束）
        return True
    if rel == target:
        return True
    if matcher.get("recursive"):
        base = target.rstrip("/") + "/"
        return rel.startswith(base)
    return False


def rule_matches(rule: dict, tool: str, args: dict | None, workspace) -> bool:
    """规则是否匹配本次工具调用（含命令结构安全校验）。"""
    if not isinstance(rule, dict):
        return False
    matcher = rule.get("matcher") or {}
    kind = str(matcher.get("kind") or "")
    args = args or {}
    if kind == "command":
        if tool not in EXEC_TOOLS:
            return False
        # 规则的 tool 字段限定同类执行工具（bash 记住的规则不作用于 bash_background）
        rule_tool = str(rule.get("tool") or "").strip()
        if rule_tool in EXEC_TOOLS and rule_tool != tool:
            return False
        command = str(args.get("command") or "")
        if not _match_command_matcher(matcher, command):
            return False
        if rule.get("effect") == "allow":
            return command_rule_usable(command) is None
        return True
    if kind == "path":
        return _match_path_matcher(matcher, tool, args, workspace)
    if kind == "tool":
        wanted = str(matcher.get("tool") or "").strip()
        if not (wanted and wanted == tool):
            return False
        # 旧库里已有的宽泛 tool 型 allow 规则（如 tool=bash）一律失效，
        # 与 _normalize_matcher 的创建校验同口径
        if rule.get("effect") == "allow" and not _tool_rule_allow_safe(wanted):
            return False
        return True
    if kind == "mcp":
        if not str(tool or "").startswith("mcp_"):
            return False
        try:
            from ..mcp_manager import mcp_tool_info

            info = mcp_tool_info(tool) or {}
        except Exception:  # noqa: BLE001
            info = {}
        sid = str(info.get("server_id") or "")
        tname = str(info.get("tool") or tool)
        want_sid = str(matcher.get("server_id") or "")
        want_tool = str(matcher.get("tool") or "")
        if want_sid and sid != want_sid:
            return False
        return not want_tool or tname == want_tool
    return False


def _scope_active(rule: dict, workspace_key: str, conversation_id) -> bool:
    scope = str(rule.get("scope") or "user")
    if scope == "user":
        return True
    if scope == "workspace":
        return bool(workspace_key) and str(rule.get("scope_key") or "") == workspace_key
    if scope == "session":
        key = session_scope_key(conversation_id)
        return bool(key) and str(rule.get("scope_key") or "") == key
    return False


def _effective_sort_key(rule: dict) -> tuple:
    scope = str(rule.get("scope") or "user")
    return (
        _EFFECTS.index(rule.get("effect")) if rule.get("effect") in _EFFECTS else 9,
        -_SCOPE_PRIORITY.get(scope, 0),
        str(rule.get("created_at") or ""),
    )


# ---------------- 旧 command_allowlist 兼容/迁移 ----------------


def legacy_allowlist_rules(settings) -> list[dict]:
    """把旧 ``command_allowlist`` 按规则结构读出来（只读兼容；不写库）。"""
    from ..runtime_config import effective_or

    raw = str(effective_or(settings, "command_allowlist", "") or "")
    entries = [p.strip() for p in raw.split(",") if p.strip()]
    rules: list[dict] = []
    seen: set[tuple] = set()
    for entry in entries:
        struct = normalize_command(entry)
        if not struct or command_rule_usable(entry) is not None:
            continue
        if _is_broad_program_rule(struct["program"], struct["args"]):
            continue
        key = (struct["program"], tuple(struct["args"]))
        if key in seen:
            continue
        seen.add(key)
        rules.append(
            {
                "id": f"legacy:{struct['program']}:{' '.join(struct['args'])}",
                "effect": "allow",
                "tool": "bash",
                "matcher": {
                    "kind": "command",
                    "program": struct["program"],
                    "args_prefix": struct["args"],
                },
                "scope": "user",
                "scope_key": "",
                "created_by": "legacy_allowlist",
                "created_at": "",
                "expires_at": None,
                "source": "command_allowlist",
            }
        )
    return rules


def preview_legacy_allowlist(settings) -> dict:
    """旧白名单迁移预览：可转换 / 跳过（含原因）。"""
    from ..runtime_config import effective_or

    raw = str(effective_or(settings, "command_allowlist", "") or "")
    entries = [p.strip() for p in raw.split(",") if p.strip()]
    convertible: list[dict] = []
    skipped: list[dict] = []
    for entry in entries:
        reason = command_rule_usable(entry)
        struct = normalize_command(entry)
        if reason is None and struct and _is_broad_program_rule(
            struct["program"], struct["args"]
        ):
            reason = "过于宽泛（无参数的程序级规则）"
        if reason is not None or struct is None:
            skipped.append({"command": entry, "reason": reason or "命令无法解析"})
            continue
        convertible.append(
            {
                "command": entry,
                "program": struct["program"],
                "args_prefix": struct["args"],
            }
        )
    return {"total": len(entries), "convertible": convertible, "skipped": skipped}


def migrate_legacy_allowlist(db, settings, workspace=None) -> dict:
    """把旧 command_allowlist 的合法条目转成持久用户规则（幂等；旧键保留兼容读取）。"""
    preview = preview_legacy_allowlist(settings)
    existing = _persistent()
    existing_keys = set()
    for rule in existing:
        m = rule.get("matcher") or {}
        if m.get("kind") == "command":
            existing_keys.add((m.get("program"), tuple(m.get("args_prefix") or [])))
    added: list[dict] = []
    for item in preview["convertible"]:
        key = (item["program"], tuple(item["args_prefix"]))
        if key in existing_keys:
            continue
        rule = {
            "id": new_rule_id(),
            "effect": "allow",
            "tool": "bash",
            "matcher": {
                "kind": "command",
                "program": item["program"],
                "args_prefix": list(item["args_prefix"]),
            },
            "scope": "user",
            "scope_key": "",
            "created_by": "legacy_migration",
            "created_at": _now_iso(),
            "expires_at": None,
            "source": "allow_rule",
        }
        added.append(rule)
        existing_keys.add(key)
    if added:
        _save_persistent(db, [*existing, *added])
    return {
        "added": added,
        "skipped": preview["skipped"],
        "total": preview["total"],
    }


# ---------------- 规则 CRUD ----------------


def new_rule_id() -> str:
    return "r_" + uuid.uuid4().hex[:12]


def _normalize_matcher(
    *,
    effect: str,
    tool: str,
    matcher: dict | None,
    workspace=None,
    settings=None,
) -> dict:
    matcher = dict(matcher or {})
    kind = str(matcher.get("kind") or "").strip().lower()
    if not kind:
        if matcher.get("command") or matcher.get("program"):
            kind = "command"
        elif matcher.get("path"):
            kind = "path"
        elif matcher.get("server_id"):
            kind = "mcp"
        elif matcher.get("tool"):
            kind = "tool"
    if kind == "command":
        if matcher.get("command") or matcher.get("program"):
            command = str(matcher.get("command") or "").strip()
            if command:
                struct = normalize_command(command)
                if not struct:
                    raise ValueError("命令无法解析")
                program, args_prefix = struct["program"], struct["args"]
            else:
                program = str(matcher.get("program") or "").strip().lower()
                args_prefix = [str(a) for a in (matcher.get("args_prefix") or [])]
            if not program or program == "*":
                raise ValueError("禁止通配符或空程序名规则")
            if effect == "allow":
                if _is_broad_program_rule(program, args_prefix):
                    raise ValueError("禁止程序级宽泛 allow 规则（至少带参数，或使用已知开发命令）")
                sample = " ".join([program, *args_prefix])
                if program in _INTERPRETERS and program not in ("npm", "pnpm", "yarn"):
                    if not is_safe_dev_command(sample):
                        raise ValueError("解释器命令不能建立 allow 规则（python -m pytest 等已知开发命令除外）")
                if program in ("npm", "pnpm", "yarn") and args_prefix and (
                    args_prefix[0] not in _DEV_SCRIPTS
                    and not (
                        args_prefix[0] in ("run", "run-script")
                        and len(args_prefix) > 1
                        and args_prefix[1] in _DEV_SCRIPTS
                    )
                ):
                    raise ValueError("仅允许 npm/pnpm/yarn 的 test/build/lint 脚本规则")
                if command_rule_usable(sample) is not None and not (
                    is_safe_dev_command(sample)
                ):
                    raise ValueError("命令结构不安全，不能建立 allow 规则")
            tool = str(tool or "bash")
            return {
                "kind": "command",
                "program": program,
                "args_prefix": args_prefix,
                "tool": tool,
            }
        raise ValueError("缺少命令规则内容")
    if kind == "path":
        if workspace is None:
            raise ValueError("路径规则需要工作区上下文")
        rel = resolve_write_rel(workspace, str(matcher.get("path") or ""))
        if rel is None:
            raise ValueError("路径规则必须位于工作区内")
        rule_tool = str(matcher.get("tool") or tool or "write_file").strip()
        if rule_tool and rule_tool not in WRITE_FILE_TOOLS and rule_tool != "file_tool":
            raise ValueError("路径规则只适用于文件写入工具")
        if effect == "allow" and settings is not None:
            from pathlib import Path

            from .paths import classify_path, real_path

            target = real_path(Path(workspace) / rel)
            prot = classify_path(settings, target)
            if prot.protected:
                raise ValueError(f"禁止对受保护路径建立 allow 规则（{prot.reason}）")
        return {
            "kind": "path",
            "path": rel,
            "recursive": bool(matcher.get("recursive", False)),
            "tool": rule_tool,
        }
    if kind == "tool":
        wanted = str(matcher.get("tool") or tool or "").strip()
        if not wanted or wanted == "*":
            raise ValueError("缺少工具名或使用通配符")
        if effect == "allow":
            if is_control_tool_name(wanted):
                raise ValueError("禁止对控制面/用户工具建立 allow 规则")
            if not _tool_rule_allow_safe(wanted):
                # tool 型匹配器不看参数：对 bash/write_file 这类工具建 allow
                # 等价于 Bash(*)/Write(**)，绕过了命令/路径规则的宽泛度校验
                raise ValueError(
                    "禁止对写文件/命令/数据写入/未知类工具建立工具级 allow 规则"
                    "（请使用带参数或路径的规则；要全放行请切到 bypass 模式）"
                )
        return {"kind": "tool", "tool": wanted}
    if kind == "mcp":
        sid = str(matcher.get("server_id") or "").strip()
        tname = str(matcher.get("tool") or "").strip()
        if not sid:
            raise ValueError("MCP 规则缺少服务器 ID")
        if effect == "allow":
            from .mcp_trust import mcp_tool_readonly_eligible

            if not tname or not mcp_tool_readonly_eligible(
                sid, str(matcher.get("server_name") or sid), tname
            ):
                raise ValueError("MCP allow 规则只能用于只读候选工具")
        return {"kind": "mcp", "server_id": sid, "tool": tname}
    raise ValueError(f"不支持的规则类型：{kind}")


_INTERPRETERS = frozenset(
    {
        "python",
        "python3",
        "py",
        "bash",
        "sh",
        "zsh",
        "cmd",
        "powershell",
        "pwsh",
        "node",
        "perl",
        "ruby",
        "php",
        "lua",
    }
)


def add_rule(
    db,
    *,
    effect: str,
    matcher: dict | None = None,
    tool: str = "",
    scope: str = "user",
    scope_key: str = "",
    settings=None,
    workspace=None,
    conversation_id=None,
    created_by: str = "user",
    ttl_days: int | None = None,
    expires_at: str | None = None,
    source: str | None = None,
    created_at: str | None = None,
) -> dict:
    """新增一条规则（校验 + 落库/写会话内存）。"""
    effect = str(effect or "").strip().lower()
    if effect not in _EFFECTS:
        raise ValueError("effect 必须是 allow/ask/deny")
    scope = str(scope or "user").strip().lower()
    if scope not in _SCOPE_PRIORITY:
        raise ValueError("scope 必须是 user/workspace/session")
    normalized = _normalize_matcher(
        effect=effect, tool=tool, matcher=matcher, workspace=workspace, settings=settings
    )
    if scope == "workspace":
        key = str(scope_key or "").strip() or _canonical_workspace(workspace)
        if not key:
            raise ValueError("workspace 作用域需要工作区路径")
        scope_key = key
    elif scope == "session":
        key = str(scope_key or "").strip() or session_scope_key(conversation_id)
        if not key:
            raise ValueError("session 作用域需要会话 ID")
        scope_key = key
    else:
        scope_key = ""
    now = _now_iso()
    if expires_at is None:
        if scope == "workspace":
            days = WORKSPACE_RULE_TTL_DAYS if ttl_days is None else int(ttl_days)
            if days > 0:
                expires_at = (
                    datetime.now(timezone.utc).astimezone() + timedelta(days=days)
                ).isoformat(timespec="seconds")
        elif ttl_days is not None and int(ttl_days) > 0:
            expires_at = (
                datetime.now(timezone.utc).astimezone() + timedelta(days=int(ttl_days))
            ).isoformat(timespec="seconds")
    rule = {
        "id": new_rule_id(),
        "effect": effect,
        "tool": str(tool or normalized.get("tool") or ""),
        "matcher": normalized,
        "scope": scope,
        "scope_key": scope_key,
        "created_by": str(created_by or "user"),
        "created_at": created_at or now,
        "expires_at": expires_at,
    }
    if source:
        rule["source"] = str(source)
    elif created_by == "user_remember":
        rule["source"] = "session_allow" if scope == "session" else "mode_remember"
    else:
        rule["source"] = "allow_rule"
    if scope == "session":
        with _lock:
            _session_rules.setdefault(scope_key, []).append(dict(rule))
        return dict(rule)
    rules = _persistent()
    rules.append(rule)
    _save_persistent(db, rules)
    return dict(rule)


def remove_rule(db, rule_id: str, conversation_id=None) -> dict | None:
    """删除规则（持久化优先，其次会话内存）。返回被删除的规则或 None。"""
    rid = str(rule_id or "").strip()
    if not rid:
        return None
    rules = _persistent()
    removed = None
    remaining = []
    for rule in rules:
        if removed is None and str(rule.get("id") or "") == rid:
            removed = rule
            continue
        remaining.append(rule)
    if removed is not None:
        _save_persistent(db, remaining)
        return removed
    key = session_scope_key(conversation_id) if conversation_id is not None else ""
    with _lock:
        keys = [key] if key else list(_session_rules.keys())
        for skey in keys:
            items = _session_rules.get(skey) or []
            kept = []
            for rule in items:
                if removed is None and str(rule.get("id") or "") == rid:
                    removed = rule
                    continue
                kept.append(rule)
            if removed is not None:
                if kept:
                    _session_rules[skey] = kept
                else:
                    _session_rules.pop(skey, None)
                break
    return removed


def clear_rules(db, scope: str | None = None, conversation_id=None) -> int:
    """清空规则（scope=None 全部持久化 + 会话；也可只清 workspace/session/user）。"""
    removed = 0
    rules = _persistent()
    if scope in (None, "user", "workspace"):
        kept = []
        for rule in rules:
            rscope = str(rule.get("scope") or "user")
            if scope is None or rscope == scope:
                removed += 1
            else:
                kept.append(rule)
        if removed:
            _save_persistent(db, kept)
    if scope in (None, "session"):
        with _lock:
            key = session_scope_key(conversation_id) if conversation_id is not None else ""
            if key:
                removed += len(_session_rules.pop(key, []))
            elif scope == "session":
                removed += sum(len(v) for v in _session_rules.values())
                _session_rules.clear()
    return removed


def list_rules(
    settings=None,
    workspace=None,
    conversation_id=None,
    *,
    include_expired: bool = False,
) -> list[dict]:
    """列出全部规则（持久化 + 当前会话），带 expired 标记与作用域。"""
    now = datetime.now(timezone.utc).astimezone()
    out: list[dict] = []
    for rule in _persistent():
        item = dict(rule)
        expired = _is_expired(item, now)
        if expired and not include_expired:
            continue
        item["expired"] = expired
        out.append(item)
    key = session_scope_key(conversation_id) if conversation_id is not None else ""
    with _lock:
        session_items = (
            list(_session_rules.get(key) or [])
            if key
            else [r for items in _session_rules.values() for r in items]
        )
    for rule in session_items:
        item = dict(rule)
        item["expired"] = _is_expired(item, now)
        if item["expired"] and not include_expired:
            continue
        out.append(item)
    out.sort(key=lambda r: (str(r.get("scope") or ""), str(r.get("created_at") or ""), str(r.get("id") or "")))
    return out


def snapshot_rules(settings, workspace=None, conversation_id=None) -> list[dict]:
    """引擎使用的规则快照：当前工作区可见的未过期规则 + 旧白名单兼容规则。"""
    now = datetime.now(timezone.utc).astimezone()
    ws_key = _canonical_workspace(workspace)
    out: list[dict] = []
    for rule in _persistent():
        if _is_expired(rule, now):
            continue
        if _scope_active(rule, ws_key, conversation_id):
            out.append(dict(rule))
    key = session_scope_key(conversation_id) if conversation_id is not None else ""
    if key:
        with _lock:
            for rule in _session_rules.get(key) or []:
                if not _is_expired(rule, now):
                    out.append(dict(rule))
    # 旧白名单兼容：与持久规则去重后追加
    seen = set()
    for rule in out:
        m = rule.get("matcher") or {}
        if m.get("kind") == "command":
            seen.add((m.get("program"), tuple(m.get("args_prefix") or [])))
    for rule in legacy_allowlist_rules(settings):
        m = rule["matcher"]
        k = (m.get("program"), tuple(m.get("args_prefix") or []))
        if k not in seen:
            out.append(rule)
            seen.add(k)
    return out


def pick_rule(rules: list[dict], tool: str, args: dict | None, workspace) -> dict | None:
    """按 deny > ask > allow、会话 > 工作区 > 用户 选出生效规则。"""
    matched = [r for r in rules if rule_matches(r, tool, args, workspace)]
    if not matched:
        return None
    matched.sort(key=_effective_sort_key)
    return matched[0]


def matched_rules(rules: list[dict], tool: str, args: dict | None, workspace) -> list[dict]:
    """按优先级排好序的匹配规则（审计/调试用）。"""
    matched = [r for r in rules if rule_matches(r, tool, args, workspace)]
    matched.sort(key=_effective_sort_key)
    return matched

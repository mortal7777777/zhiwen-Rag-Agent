"""严格 T0 只读命令解析器（权限模型 v2 · Phase 0 §5.3 / 评审 B6）。

旧 `safe_readonly_command` 的自动放行有可直接利用的绕过（评审实测）：
`echo $MYSQL_URL`、`cat ~/.ssh/id_rsa`、`cat ../.env.local`、
`GIT_CONFIG_COUNT=1 ... git status`、`PATH=/tmp/x git status` 等。

本模块是 T0 的唯一实现（`command_risk.safe_readonly_command` 委托到这里），规则：
1. 单行、无 `\\r`；拒绝反引号与任何 `$`（命令替换、`${}`、`$VAR`、`$'..'`）；
2. 拒绝 `~`、未加引号的通配符 `* ? [ { }`、未闭合引号与复合操作符（管道/重定向/
   串联/子 shell；无害重定向 `>/dev/null`、`2>&1` 先剔除）；
3. 拒绝任何 `NAME=value` 环境赋值前缀与 sudo/doas/env/command/nohup/time/
   timeout/nice/exec/xargs 包装；
4. 程序名必须在收窄后的只读白名单（不允许带路径的 `/bin/ls`）；
5. 逐参数校验：非选项参数不得是绝对路径/盘符/UNC/盘符相对/ADS/含 `..`/`~`，
   不得命中密钥基名（`.env*`/私钥/凭据）；提供 workspace 时按真实路径解析，
   必须仍在工作区内且不是受保护路径（防工作区内符号链接指向外部/密钥/控制面）；
6. git 只放行无全局选项的查询子命令，禁改写/外部程序参数（`-c`/`--exec-path`/
   `--output`/`--ext-diff` 等）；`git branch` 只允许列表，`git remote` 只允许 -v；
7. `sort -o`、`tree -o`、`uniq` 第二位置参数（输出文件）、`grep -f/--file`、
   `--files0-from` 等读文件清单/写输出的用法一律拒绝。

T0 只应在 Git Bash/POSIX 后端启用（Windows `cmd.exe` / WSL 语义不同，由调用方把关）。
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from .paths import classify_path, secret_path_reason

SAFE_READONLY_COMMANDS = {
    "echo", "pwd", "ls", "dir", "cat", "type", "head", "tail", "wc",
    "grep", "which", "where", "whoami", "stat", "file",
    "md5sum", "sha1sum", "sha256sum", "du", "df", "sort", "uniq",
    "cut", "tr", "ps", "netstat", "tasklist", "ver", "tree",
}

# 日常档（permission_strict_mode=false）扩展的只读系统诊断命令：
# 仅允许只读子命令/参数；解释器只允许白名单只读 cmdlet 的单条表达式（见下）。
DAILY_READONLY_COMMANDS = {
    "systeminfo",
    "driverquery",
    "wevtutil",
    "sc",
    "reg",
    "bcdedit",
    "verifier",
    "ipconfig",
    "powershell",
    "pwsh",
}

_SC_READONLY_SUBCOMMANDS = {
    "query", "queryex", "qc", "qdescription", "description",
    "enumdepend", "sdshow", "getdisplayname", "getkeyname",
}
_WEVTUTIL_READONLY_SUBCOMMANDS = {
    "qe", "gl", "gli", "el", "ep", "gp",
    "enum-logs", "enum-publishers", "enum-channels", "enum-keywords",
}
_PS_READONLY_CMDLETS = {
    "get-winevent", "get-ciminstance", "get-computerinfo",
    "get-process", "get-service", "get-disk", "get-physicaldisk",
    "get-volume", "get-hotfix", "get-pnpdevice", "get-date",
    "get-winuserlanguagelist", "get-timezone",
}
_PS_ALLOWED_PREFIX_FLAGS = {"-noprofile", "-nop", "-noninteractive", "-nologo"}
_PS_FORBIDDEN_CHARS = set("`$;|&(){}<>\n\r@#")

SAFE_GIT_SUBCOMMANDS = {
    "status", "diff", "log", "show", "rev-parse", "remote", "branch",
}

_GIT_DANGEROUS_FLAGS = {
    "-d", "-D", "--delete", "-m", "-M", "--move", "-c", "--copy",
    "--edit-description", "--output", "--ext-diff", "--textconv",
    "--exec-path", "--git-dir", "--work-tree", "--namespace", "--config-env",
}

_WRAPPER_PROGRAMS = {
    "sudo", "doas", "env", "command", "nohup", "time", "timeout", "nice",
    "exec", "xargs", "eval", "source", ".", "builtin", "cd", "pushd", "popd",
}

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
# Windows 风格单字母开关（dir /b、type /s、where /r 等）仅在下列程序里当开关
_SLASH_SWITCH_PROGRAMS = {"dir", "type", "where", "tree"}
_ZHIWEN_DB_NAMES = {"zhiwen.db", "zhiwen.db-wal", "zhiwen.db-shm", "zhiwen.db-journal"}
_CONTROL_DIR_NAMES = {".mcp-servers", ".playwright-mcp", ".agent_trash", "user_tools"}

# 需要拒绝的危险选项（按程序）
_GREP_FORBIDDEN_EXACT = {"-f", "--file", "--exclude-from"}
_GREP_FORBIDDEN_PREFIXES = ("--file=", "--exclude-from=")
# 任何程序都拒绝的选项前缀（从文件读取待处理路径清单 / 写输出）
_GLOBAL_FORBIDDEN_OPTION_PREFIXES = (
    "--files0-from",
    "--output=",
    "--output-file",
)


def _split_segments(command: str) -> list[str]:
    """按未加引号的 ; && || | & 换行拆段（与 command_risk 同语义的轻量副本）。"""
    from ..command_risk import _split_segments as _impl

    return _impl(command)


def _compound_reason(line: str) -> str:
    from ..command_risk import _compound_reason as _impl

    return _impl(line)


def _strip_harmless_redirects(line: str) -> str:
    from ..command_risk import _strip_harmless_redirects as _impl

    return _impl(line)


def _forbidden_char_reason(body: str) -> str | None:
    """未加引号的通配符/花括号（引号内是字面量，允许）。"""
    quote = ""
    i = 0
    while i < len(body):
        ch = body[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(body):
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < len(body):
            i += 2
            continue
        if ch in "\"'":
            quote = ch
            i += 1
            continue
        if ch in "*?[":
            return "命令含通配符（* ? [），只允许字面参数"
        if ch in "{}":
            return "命令含花括号展开（{ }），只允许字面参数"
        i += 1
    return None


def _looks_absolute(token: str) -> bool:
    t = str(token or "")
    if t.startswith(("/", "\\")):
        return True
    if _DRIVE_PREFIX_RE.match(t):
        return True
    return False


def _check_path_token(
    token: str,
    workspace,
    settings=None,
    *,
    allow_outside: bool = False,
) -> str | None:
    """校验一个非选项参数（相对路径/字面量）。返回拒绝原因或 None。"""
    tok = str(token or "")
    if not tok:
        return None
    if "\x00" in tok or "\r" in tok or "\n" in tok:
        return "命令参数含非法控制字符"
    if _looks_absolute(tok):
        if not allow_outside:
            return "命令引用了绝对路径/盘符路径（只允许工作区内相对路径）"
        cand_text = tok
        if os.name == "nt":
            m = re.match(r"^/([A-Za-z])(?:/(.*))?$", tok)
            if m:
                cand_text = f"{m.group(1).upper()}:/{m.group(2) or ''}"
            elif not re.match(r"^[A-Za-z]:[\\/]", tok):
                return "绝对路径仅支持 Windows 盘符路径（如 C:/Windows/...）"
        try:
            cand = os.path.realpath(os.path.expanduser(cand_text))
        except (OSError, ValueError):
            return "命令参数路径无效"
        parts = [p for p in re.split(r"[\\/]+", cand_text) if p]
        low_parts = [p.lower() for p in parts]
        if low_parts and low_parts[-1] in _ZHIWEN_DB_NAMES:
            return "命令引用了控制面数据库（zhiwen.db）"
        if any(p in _CONTROL_DIR_NAMES for p in low_parts):
            return "命令引用了控制面目录"
        try:
            protection = classify_path(settings, cand)
        except Exception:  # noqa: BLE001
            return "命令参数路径无法判定安全性"
        if protection.read_blocked:
            return f"命令目标为受保护路径（{protection.reason}）"
        return None
    if "~" in tok:
        return "命令参数含主目录展开（~）"
    parts = [p for p in re.split(r"[\\/]+", tok) if p]
    if any(p == ".." for p in parts):
        return "命令参数含路径穿越（..）"
    if ":" in tok:
        return "命令参数含冒号（盘符相对路径/ADS）"
    if parts:
        secret = secret_path_reason(tok)
        if secret:
            return f"命令引用了敏感文件（{secret}）"
        low_parts = [p.lower() for p in parts]
        if low_parts[-1] in _ZHIWEN_DB_NAMES:
            return "命令引用了控制面数据库（zhiwen.db）"
        if any(p in _CONTROL_DIR_NAMES for p in low_parts):
            return "命令引用了控制面目录"
    if workspace is not None:
        try:
            ws_real = os.path.realpath(str(workspace))
            # Path 拼接兼容 / 与 \；realpath 解析符号链接/junction
            cand = os.path.realpath(os.path.join(ws_real, tok.replace("/", os.sep)))
        except (OSError, ValueError):
            return "命令参数路径无效"
        try:
            within = os.path.normcase(cand) == os.path.normcase(ws_real) or (
                os.path.normcase(cand).startswith(
                    os.path.normcase(ws_real).rstrip("\\/") + os.sep
                )
            )
        except Exception:  # noqa: BLE001
            within = False
        if not within:
            return "命令目标指向工作区外（符号链接/越界）"
        protection = classify_path(settings, cand)
        if protection.read_blocked:
            return f"命令目标为受保护路径（{protection.reason}）"
    return None


def _check_option_value_path(
    opt: str, workspace, settings=None, *, allow_outside: bool = False
) -> str | None:
    """`--opt=value` 形式：对 value 做同样的路径/敏感文件校验。"""
    if "=" not in opt or not opt.startswith("-"):
        return None
    value = opt.split("=", 1)[1]
    if not value:
        return None
    return _check_path_token(value, workspace, settings, allow_outside=allow_outside)


def _strict_short_flag_chars(token: str) -> str:
    """取短选项字母集合（`-rn` → `rn`；`-` / `--x` → 空）。"""
    t = str(token or "")
    if t.startswith("--") or not t.startswith("-") or len(t) < 2:
        return ""
    return t[1:]



def _check_daily_program(
    prog: str, args: list[str], workspace, settings
) -> str | None:
    """日常档扩展的只读系统诊断命令校验（仅 allow_outside 时调用）。"""

    def _pos(tok: str) -> str | None:
        return _check_path_token(tok, workspace, settings, allow_outside=True)

    if prog in ("systeminfo", "driverquery", "ipconfig"):
        for arg in args:
            if arg.startswith("-") or arg.startswith("/"):
                continue
            reason = _pos(arg)
            if reason:
                return reason
        return None
    if prog == "wevtutil":
        if not args:
            return "wevtutil 需要只读子命令（如 qe/gl/el）"
        sub = args[0].lower()
        if sub.startswith("/"):
            return "wevtutil 缺少只读子命令"
        if sub not in _WEVTUTIL_READONLY_SUBCOMMANDS:
            return f"wevtutil {sub} 不在只读子命令集合"
        for arg in args[1:]:
            if re.match(r"^/[A-Za-z][A-Za-z0-9_-]*(:.*)?$", arg):
                continue
            reason = _pos(arg)
            if reason:
                return reason
        return None
    if prog == "sc":
        if not args:
            return "sc 需要只读子命令（如 query/qc）"
        sub = args[0].lower()
        if sub not in _SC_READONLY_SUBCOMMANDS:
            return f"sc {sub} 不在只读子命令集合"
        for arg in args[1:]:
            if arg.startswith("/"):
                return f"sc 参数不允许：{arg}"
            reason = _pos(arg)
            if reason:
                return reason
        return None
    if prog == "reg":
        if not args or args[0].lower() != "query":
            return "reg 仅允许 query 只读子命令"
        for arg in args[1:]:
            if re.match(r"^/[A-Za-z]+$", arg):
                continue
            reason = _pos(arg)
            if reason:
                return reason
        return None
    if prog == "bcdedit":
        if not args or args[0].lower() not in ("/enum", "enum"):
            return "bcdedit 仅允许 /enum 只读查询"
        return None
    if prog == "verifier":
        if not args or args[0].lower() not in (
            "/query", "query", "/querysettings", "querysettings"
        ):
            return "verifier 仅允许 /query 或 /querysettings 只读查询"
        return None
    if prog in ("powershell", "pwsh"):
        i = 0
        command_at = -1
        while i < len(args):
            low = args[i].lower()
            if low in ("-command", "-c"):
                command_at = i
                break
            if low in _PS_ALLOWED_PREFIX_FLAGS:
                i += 1
                continue
            return f"PowerShell 仅允许只读 -Command（不支持参数 {args[i]}）"
        if command_at < 0:
            return "PowerShell 仅允许 -NoProfile -NonInteractive -Command <只读 cmdlet>"
        rest = args[command_at + 1 :]
        if not rest:
            return "PowerShell -Command 缺少只读命令"
        expr = " ".join(rest).strip()
        if any(ch in expr for ch in _PS_FORBIDDEN_CHARS):
            return "PowerShell 只读命令包含管道/重定向/变量/脚本块等不允许字符"
        if '"' in expr or "'" in expr:
            return "PowerShell 只读命令不支持引号/复杂表达式"
        parts = expr.split()
        if not parts:
            return "PowerShell 只读命令为空"
        cmdlet = parts[0].lower()
        if cmdlet not in _PS_READONLY_CMDLETS:
            return f"PowerShell cmdlet {parts[0]} 不在只读白名单"
        for token in parts[1:]:
            if token.startswith("-"):
                continue
            reason = _pos(token)
            if reason:
                return reason
        return None
    return None

def strict_readonly_command(
    command: str,
    workspace=None,
    settings=None,
    *,
    allow_outside: bool = False,
) -> str | None:
    """严格 T0 判定：None = 可自动放行；否则返回拒绝原因（均不可被白名单前缀覆盖）。

    ``allow_outside=True``（日常档）：允许绝对路径（仍拒绝密钥/控制面/受保护路径）
    并启用只读系统诊断命令扩展白名单（wevtutil query / sc query / reg query /
    powershell 只读 cmdlet 等）。
    """
    line = str(command or "")
    if "\r" in line or "\n" in line:
        return "命令包含多行"
    if not line.strip():
        return "空命令"
    if "`" in line:
        return "命令含命令替换或参数展开"
    if "$" in line:
        return "命令含命令替换或参数展开"
    if "~" in line:
        return "命令含主目录展开（~）"
    compound = _compound_reason(line)
    if compound:
        return compound
    body = _strip_harmless_redirects(line)
    char_reason = _forbidden_char_reason(body)
    if char_reason:
        return char_reason
    segments = _split_segments(body)
    if len(segments) != 1:
        return "复合命令"
    segment = segments[0]
    try:
        toks = shlex.split(segment, posix=True)
    except ValueError:
        return "命令引号不闭合"
    if not toks:
        return "空命令"
    first = toks[0]
    if _ENV_ASSIGN_RE.match(first):
        return "命令含环境变量赋值前缀（NAME=value）"
    if _looks_absolute(first) or "/" in first or "\\" in first:
        return "命令程序不能带路径（只允许白名单命令名）"
    prog = first.lower()
    if prog.endswith(".exe"):
        prog = prog[:-4]
    if prog in _WRAPPER_PROGRAMS:
        return "提权/环境包装"
    args = toks[1:]

    # ---- git：只读子命令 + 禁危险参数 ----
    if prog == "git":
        if not args or args[0].startswith("-"):
            return "git 全局选项不允许自动放行"
        sub = args[0].lower()
        if sub not in SAFE_GIT_SUBCOMMANDS:
            return f"git {sub or '(无子命令)'} 不在只读集合"
        rest = args[1:]
        for arg in rest:
            low = arg.lower()
            if (
                low in _GIT_DANGEROUS_FLAGS
                or low.startswith("--output")
                or low.startswith("--ext-diff")
                or low.startswith("--textconv")
                or low.startswith("--exec-path")
                or low.startswith("--git-dir")
                or low.startswith("--work-tree")
                or low.startswith("--config-env")
            ):
                return "git 参数会修改文件、分支或调用外部程序"
            value_reason = _check_option_value_path(arg, workspace, settings, allow_outside=allow_outside)
            if value_reason:
                return value_reason
        if sub == "branch" and any(not a.startswith("-") for a in rest):
            return "git branch 只允许列表/查询"
        if sub == "remote" and any(
            a.lower() not in ("-v", "--verbose") for a in rest
        ):
            return "git remote 只允许 -v"
        for arg in rest:
            if arg.startswith("-"):
                continue
            path_reason = _check_path_token(arg, workspace, settings, allow_outside=allow_outside)
            if path_reason:
                return path_reason
        return None

    if allow_outside and prog in DAILY_READONLY_COMMANDS:
        return _check_daily_program(prog, args, workspace, settings)

    if prog not in SAFE_READONLY_COMMANDS:
        return "不在只读命令集合"

    # ---- 程序专属参数规则 ----
    if prog == "sort":
        if any(
            a.lower() == "-o"
            or a.lower().startswith("--output")
            or (
                a.startswith("-")
                and not a.startswith("--")
                and "o" in a[1:].lower()
            )
            for a in args
        ):
            return "sort 的 -o 会写文件"
        if any(a.lower().startswith("--compress-program") for a in args):
            return "sort 的 --compress-program 会执行外部程序"
    if prog == "tree":
        if any(
            a.lower() in ("-o", "--output")
            or a.lower().startswith("--output")
            or (
                a.startswith("-")
                and not a.startswith("--")
                and "o" in a[1:].lower()
            )
            for a in args
        ):
            return "tree 的 -o 会写文件"
        if any("l" in _strict_short_flag_chars(a) for a in args):
            return "tree 的 -l 会跟随符号链接"
    if prog == "ls" and any(
        a.lower() in ("-l", "--dereference")
        or "L" in _strict_short_flag_chars(a)
        for a in args
    ):
        return "ls 的 -L 会跟随符号链接"
    if prog == "uniq":
        positionals = [
            a
            for a in args
            if not a.startswith("-") and not re.fullmatch(r"/[A-Za-z?]", a)
        ]
        if len(positionals) > 1:
            return "uniq 的第二个位置参数是输出文件"
    if prog == "grep":
        for arg in args:
            low = arg.lower()
            if low in _GREP_FORBIDDEN_EXACT or low.startswith(
                _GREP_FORBIDDEN_PREFIXES
            ):
                return "grep 的 -f/--file/--exclude-from 会读取任意文件"
            if arg.startswith("-") and not arg.startswith("--") and "f" in arg[1:]:
                return "grep 的 -f/--file/--exclude-from 会读取任意文件"
    if prog == "file" and any(
        a == "-f"
        or a.lower().startswith("--files-from")
        or ("f" in _strict_short_flag_chars(a))
        for a in args
    ):
        return "file 的 -f/--files-from 会读取文件清单"

    for arg in args:
        low = arg.lower()
        if any(low.startswith(prefix) for prefix in _GLOBAL_FORBIDDEN_OPTION_PREFIXES):
            return "命令参数会从文件读取路径清单或写输出文件"

    # ---- 逐参数校验（选项与字面量）----
    for arg in args:
        if arg.startswith("--"):
            value_reason = _check_option_value_path(arg, workspace, settings, allow_outside=allow_outside)
            if value_reason:
                return value_reason
            continue
        if arg.startswith("-"):
            value_reason = _check_option_value_path(arg, workspace, settings, allow_outside=allow_outside)
            if value_reason:
                return value_reason
            continue
        if prog in _SLASH_SWITCH_PROGRAMS and re.fullmatch(r"/[A-Za-z?]", arg):
            continue  # Windows 风格开关（dir /b）
        path_reason = _check_path_token(arg, workspace, settings, allow_outside=allow_outside)
        if path_reason:
            return path_reason
    return None

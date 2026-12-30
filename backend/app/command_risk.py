"""高危命令判定：独立于权限模式的最后一道人工确认底线。

即使 `tool_permission_mode=allow`，或命令命中了自动放行白名单，只要命中本模块
也会强制走人工确认。判定偏保守：宁可多问一次，也不让系统级/不可逆操作静默执行。

边界：
- 不判断普通写操作（写/删文件属于 SENSITIVE_TOOLS 的职责）；
- 不负责拦截执行——用户批准后仍由 tools_extra 执行；
- 白名单是"自动放行前缀"，解释器命令（python/bash/powershell...）的命令体
  不受前缀约束，因此永远不能靠白名单自动放行（见 is_interpreter_command）。
"""

from __future__ import annotations

import re
import shlex

# 复合命令检测（原在 tools_extra.py；内置只读白名单也需要它，故下移共用）。
_COMPOUND_OPS = {
    ">": "重定向", "<": "输入重定向", "|": "管道", "&": "后台/串联",
    ";": "串联", "(": "子 shell/命令替换", ")": "子 shell/命令替换",
}


# 无害重定向：/dev/null 与 fd 复制（2>&1）。注意 Git Bash 下 `>nul` 会创建
# 真实文件（实测），不属于无害形式；用边界防止 `>/dev/nullfoo` 被误剔除。
_HARMLESS_REDIRECT_RE = re.compile(
    r"\d?>{1,2}\s*(?:/dev/null(?![A-Za-z0-9_.-])|&\d)", re.I
)


def _strip_harmless_redirects(line: str) -> str:
    """剔除无害重定向后再做判定（执行仍用原始命令）。"""
    return _HARMLESS_REDIRECT_RE.sub(" ", str(line or ""))


def _compound_reason(line: str) -> str:
    """检测未加引号包裹的 shell 操作符；安全则返回空串。

    前缀匹配挡不住复合命令：`ls > x.txt`、`ls | xargs rm`、`echo $(rm -rf x)`
    都以白名单前缀开头，却会写文件或串联破坏性操作。这里逐字符扫描并维护
    引号状态——引号内的操作符是普通字符（`echo "a;b"`、`echo ">"` 不能误伤）。
    不用 shlex.split：它会剥掉引号，引号内的纯操作符与未加引号的无法区分。
    无害重定向（`> /dev/null`、`2>&1`）先剔除再判。
    命令替换（反引号 / `$(`）由 safe_readonly_command 单独拦截。
    """
    body = _strip_harmless_redirects(line)
    hits: set[str] = set()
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
            i += 2  # 反斜杠转义的字符是普通字符
            continue
        if ch in "\"'":
            quote = ch
        elif ch in _COMPOUND_OPS:
            hits.add(_COMPOUND_OPS[ch])
        i += 1
    if quote:
        return "命令引号不闭合，无法判定"
    return ("命令含" + "、".join(sorted(hits))) if hits else ""

# 解释器前缀不能作为自动放行白名单：`python -c "..."`、`bash -c "..."` 的
# 命令体可以任意，前缀匹配等于没有限制。这里只影响"自动放行"，
# 人工批准后仍可执行。
INTERPRETER_COMMANDS = {
    "python", "python3", "py", "pip", "pip3",
    "bash", "sh", "zsh", "dash", "fish",
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "node", "nodejs", "npm", "npx", "yarn", "pnpm",
    "perl", "ruby", "php", "lua", "rscript",
    "wscript", "cscript", "mshta", "rundll32", "regsvr32",
}

# 整条命令级特征（管道/编码命令/fork bomb 等，无法靠单段首命令判断）
_WHOLE_PATTERNS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(
            r"\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b"
            r"[^|;\n]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|iex|powershell|pwsh|cmd)\b",
            re.I,
        ),
        "远程脚本直接执行",
    ),
    (
        re.compile(
            r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]*\s(?:-e|-enc|-encodedcommand)\s+[a-z0-9+/=]{16,}",
            re.I,
        ),
        "PowerShell 编码命令",
    ),
    (
        re.compile(r"\b(?:mshta|rundll32)\b[^\n]*(?:https?://|javascript:)", re.I),
        "远程/脚本宿主执行",
    ),
    (
        re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", re.I),
        "fork 炸弹",
    ),
    (
        re.compile(r"\d?>{1,2}\s*/dev/(?:sd|hd|nvme|disk|vd)", re.I),
        "写裸磁盘设备",
    ),
    (
        re.compile(
            r"\d?>{1,2}\s*(?:/etc/|/usr/|/bin/|/sbin/|/boot/|/dev/(?!null\b)|c:\\windows\\)",
            re.I,
        ),
        "重定向写入系统路径",
    ),
]

# 单段命令里出现这些解释器内联代码特征时，按高危处理（保守判定）
_INLINE_DESTRUCTIVE = re.compile(
    r"\b(?:rm\s+-[a-z]*[rf]|rmtree|os\.remove|os\.rmdir|os\.system|"
    r"shutil\.rmtree|rmsync|rmdirsync|unlinksync|execsync|spawnsync|fs\.rm|"
    r"remove-item|del\s+/[fsq]|rd\s+/s|format\s+[a-z]:|mkfs|diskpart|"
    r"shutdown|reboot|poweroff|dd\s+of=)\b",
    re.I,
)

_SYSTEM_PATHS = {
    "/", "~", "$home", "%systemdrive%", "%windir%", "%systemroot%",
    "/etc", "/usr", "/bin", "/sbin", "/boot", "/var", "/opt", "/home",
    "/root", "/dev", "/proc", "/sys",
}


def _norm(command: str) -> str:
    return re.sub(r"\s+", " ", str(command or "")).strip().lower()


def _strip_quotes(token: str) -> str:
    return str(token or "").strip().strip("\"'")


def _basename(program: str) -> str:
    base = _strip_quotes(program).replace("\\", "/").rsplit("/", 1)[-1].lower()
    base = re.sub(r"\.(?:exe|cmd|bat|com)$", "", base)
    if re.fullmatch(r"python3\.\d+", base):
        return "python3"
    return base


def _split_segments(command: str) -> list[str]:
    """按未加引号的 ; && || | & 换行拆成简单命令段（引号内的分隔符不拆）。"""
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";" or command.startswith("&&", i) or command.startswith("||", i):
            out.append("".join(buf))
            buf = []
            i += 2 if command.startswith(("&&", "||"), i) else 1
            continue
        if ch in "&|\n":
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


_SUDO_VALUE_FLAGS = {"-u", "-g", "-p", "-c", "-t", "-u", "-r", "-h", "-U"}
_ENV_VALUE_FLAGS = {"-u", "-s", "-i", "--unset", "--split-string"}


def _first_tokens(segment: str) -> list[str]:
    """拆出命令段的 token，跳过 sudo/env/timeout 等包装器与环境变量赋值。"""
    toks = segment.strip().split()
    i = 0
    while i < len(toks):
        t = _strip_quotes(toks[i]).lower()
        if re.match(r"^[a-z_][a-z0-9_]*=", t):
            i += 1
            continue
        if t in ("sudo", "doas"):
            i += 1
            while i < len(toks) and toks[i].startswith("-"):
                if toks[i].lower() in _SUDO_VALUE_FLAGS and i + 1 < len(toks):
                    i += 2
                else:
                    i += 1
            continue
        if t in ("env", "command", "nohup", "time"):
            i += 1
            while i < len(toks) and (
                toks[i].startswith("-")
                or re.match(r"^[a-z_][a-z0-9_]*=", toks[i].lower())
            ):
                if t == "env" and toks[i].lower() in _ENV_VALUE_FLAGS and i + 1 < len(toks):
                    i += 2
                else:
                    i += 1
            continue
        if t == "timeout":
            i += 1
            while i < len(toks) and toks[i].startswith("-"):
                i += 1
            if i < len(toks):
                i += 1  # duration
            continue
        if t == "nice":
            i += 1
            if i < len(toks) and toks[i].lower() == "-n" and i + 1 < len(toks):
                i += 2
            elif i < len(toks) and toks[i].startswith("-"):
                i += 1
            continue
        break
    return toks[i:]


def _first_program(segment: str) -> str:
    toks = _first_tokens(segment)
    return _basename(toks[0]) if toks else ""


def _is_system_path(token: str) -> bool:
    """目标是否为系统根/家目录/盘根等不可逆位置（不看普通子目录）。"""
    t = _strip_quotes(token).lower().replace("\\", "/")
    t = re.sub(r"/\*$", "", t)
    t = re.sub(r"/+$", "", t)
    if not t or t == "*":
        return True
    if t in _SYSTEM_PATHS:
        return True
    if re.fullmatch(r"[a-z]:", t):
        return True
    if re.fullmatch(
        r"[a-z]:/(?:windows|program files|program files \(x86\)|programdata|users)",
        t,
    ):
        return True
    return False


def _is_system_location(token: str) -> bool:
    """是否位于系统目录内部（/etc/passwd、C:/Windows/System32 等）。"""
    if _is_system_path(token):
        return True
    t = _strip_quotes(token).lower().replace("\\", "/")
    return bool(
        re.match(
            r"^(?:/(?:etc|usr|bin|sbin|boot|dev|proc|sys|var)/|"
            r"[a-z]:/(?:windows|program files|programdata|users)/)",
            t,
        )
    )


def _has_recursive_flag(args: list[str]) -> bool:
    for a in args:
        low = _strip_quotes(a).lower()
        if low in ("-r", "-rf", "-fr", "-recurse", "--recursive"):
            return True
        if low.startswith("--") and "recursive" in low:
            return True
        if low.startswith("-") and "r" in low.strip("-"):
            return True
    return False


def _targets(args: list[str]) -> list[str]:
    """过滤掉命令行开关，保留操作目标。

    只把 `-x` 与 Windows 单字母开关（`/s`、`/q`、`/f`）当开关；
    Unix 绝对路径 `/`、`/*` 是目标，不能被过滤掉。
    """
    out = []
    for arg in args:
        token = _strip_quotes(arg)
        if not token:
            continue
        if token.startswith("-"):
            continue
        if re.fullmatch(r"/[a-zA-Z?]", token):
            continue
        out.append(token)
    return out


def _segment_risk(segment: str) -> str | None:
    toks = _first_tokens(segment)
    if not toks:
        return None
    prog = _basename(toks[0])
    args = toks[1:]

    # ---- 不可逆 git 操作（权限模型 v2 §3.3/§4.3 T3 补强）----
    if prog == "git":
        sub = args[0].lower() if args else ""
        low_args = [a.lower() for a in args[1:]]
        if sub == "push" and any(
            a in ("-f", "--force", "--force-with-lease", "--mirror")
            or a.startswith("--force-with-lease=")
            for a in low_args
        ):
            return "强制推送（force push）"
        if sub == "reset" and "--hard" in low_args:
            return "不可逆 git 操作（reset --hard）"
        if sub == "clean":
            force = any(
                (not f.startswith("--") and "f" in f[1:]) or f == "--force"
                for f in low_args
                if f.startswith("-")
            )
            dry = any(
                f in ("-n", "--dry-run")
                or (not f.startswith("--") and "n" in f[1:])
                for f in low_args
                if f.startswith("-")
            )
            if force and not dry:
                return "不可逆 git 操作（clean -f）"
        return None

    # ---- 写入系统路径（cp/mv/install/tee/ln/mkdir/touch 到系统目录）----
    if prog in ("cp", "mv", "install", "tee", "ln", "mkdir", "touch"):
        if any(_is_system_location(t) for t in _targets(args)):
            return "写入系统路径"

    # ---- 解释器内联代码：递归检查命令体 ----
    if prog in INTERPRETER_COMMANDS:
        inline = _interpreter_inline_payload(prog, args)
        if inline:
            if _INLINE_DESTRUCTIVE.search(inline):
                return "解释器内联执行破坏性操作"
            # 递归一层：处理 powershell -Command "Remove-Item ..." 这类
            for sub in _split_segments(inline):
                reason = _segment_risk(sub)
                if reason:
                    return reason
        return None

    # ---- 递归删除 / 删除系统目录 ----
    if prog == "rm":
        if _has_recursive_flag(args) and any(
            _is_system_path(t) for t in _targets(args)
        ):
            return "递归删除系统/家目录"
        return None
    if prog in ("rd", "rmdir"):
        flags = [a.lower() for a in args if a.startswith("/") or a.startswith("-")]
        recursive = any(f in ("/s", "-r", "-recurse", "--recursive") for f in flags)
        if recursive and any(_is_system_path(t) for t in _targets(args)):
            return "递归删除系统目录"
        return None
    if prog in ("del", "erase"):
        flags = [a.lower() for a in args if a.startswith("/")]
        if "/s" in flags and any(_is_system_path(t) for t in _targets(args)):
            return "递归删除系统目录"
        return None
    if prog == "remove-item":
        if _has_recursive_flag(args) and any(
            _is_system_path(t) for t in _targets(args)
        ):
            return "递归删除系统目录"
        return None

    # ---- 磁盘 / 分区 ----
    if prog == "format":
        return "格式化磁盘"
    if prog == "diskpart" or prog.startswith("mkfs") or prog in (
        "mke2fs",
        "fdisk",
        "parted",
        "wipefs",
    ):
        return "磁盘分区/擦除"
    if prog == "dd":
        joined = _norm(" ".join(args))
        if "of=/dev/" in joined or "of=\\\\.\\" in joined:
            return "写裸磁盘设备"
        return None

    # ---- 系统电源 ----
    if prog in ("shutdown", "reboot", "poweroff", "halt"):
        return "关闭/重启系统"

    # ---- 权限 / 所有权 ----
    if prog in ("chmod", "chown", "chgrp"):
        # 即使不加 -R，改系统根目录的权限也可能让系统不可用
        if any(_is_system_path(t) for t in _targets(args)):
            return "修改系统目录权限"
        return None

    # ---- Windows 备份/还原/注册表 ----
    joined = _norm(" ".join(args))
    if prog == "vssadmin" and "delete" in joined and "shadow" in joined:
        return "删除系统还原点"
    if prog == "wmic" and "shadowcopy" in joined and "delete" in joined:
        return "删除系统还原点"
    if prog == "wbadmin" and "delete" in joined:
        return "删除系统备份"
    if prog == "cipher" and "/w" in joined:
        return "擦除磁盘空闲空间"
    if prog == "reg" and "delete" in joined and "hklm" in joined:
        return "删除机器级注册表项"
    if prog == "bcdedit" and any(
        a.lower() in ("/delete", "/deletevalue") for a in args
    ):
        return "修改启动配置"

    return None


def _interpreter_inline_payload(program: str, args: list[str]) -> str | None:
    """取出解释器的内联代码参数（-c / -Command / /c / -e），没有则 None。"""
    lowered = [a.lower() for a in args]
    inline_flags = {
        "python": ("-c",),
        "python3": ("-c",),
        "py": ("-c",),
        "bash": ("-c",),
        "sh": ("-c",),
        "zsh": ("-c",),
        "dash": ("-c",),
        "fish": ("-c",),
        "cmd": ("/c", "/k"),
        "cmd.exe": ("/c", "/k"),
        "powershell": ("-command", "-c"),
        "powershell.exe": ("-command", "-c"),
        "pwsh": ("-command", "-c"),
        "pwsh.exe": ("-command", "-c"),
        "node": ("-e", "--eval", "-p", "--print"),
        "nodejs": ("-e", "--eval"),
        "perl": ("-e",),
        "ruby": ("-e",),
        "php": ("-r",),
    }.get(program)
    if not inline_flags:
        return None
    for i, low in enumerate(lowered):
        if low in inline_flags and i + 1 < len(args):
            return " ".join(args[i + 1 :])
    return None


def high_risk_command(command: str) -> str | None:
    """返回高危原因；None 表示未命中（普通命令仍需按权限模式处理）。"""
    raw = str(command or "")
    if not raw.strip():
        return None
    normalized = _norm(raw)
    for pattern, reason in _WHOLE_PATTERNS:
        if pattern.search(normalized):
            return reason
    for segment in _split_segments(raw):
        reason = _segment_risk(segment)
        if reason:
            return reason
    return None


def is_interpreter_command(command: str) -> bool:
    """命令首个可执行程序是否为解释器（白名单不得自动放行这类命令）。"""
    segments = _split_segments(command)
    if not segments:
        return False
    return _first_program(segments[0]) in INTERPRETER_COMMANDS


def builtin_readonly_command_count() -> int:
    """内置只读命令规则数（安全只读命令 + git 只读子命令；设置页规则数展示用）。"""
    return len(SAFE_READONLY_COMMANDS) + len(_SAFE_GIT_SUBCOMMANDS)


def allowlist_eligible(command: str) -> str | None:
    """该命令能否加入用户自动放行前缀（None=可以；否则给出不可行原因）。

    与 command_allowed 不同：这里不依赖当前白名单，只看命令结构。复合命令、
    多行、解释器与高危命令在匹配用户前缀之前就会被拦下，写进白名单也永远
    不会生效——「永久允许」曾因此把大量死条目塞进 command_allowlist。
    2026-12-22（权限模型 v2）：环境赋值前缀、变量/主目录展开、包装器同样
    不可记住（`PATH=... git status`、`echo $MYSQL_URL` 等永远不会自动放行）。
    """
    raw = str(command or "")
    if "\n" in raw or "\r" in raw:
        return "命令包含多行"
    line = raw.strip()
    if not line:
        return "命令为空"
    risk = high_risk_command(line)
    if risk:
        return f"高危命令（{risk}）"
    if is_interpreter_command(line):
        return "解释器命令"
    if "`" in line or "$" in line:
        return "命令含命令替换或参数展开"
    if "~" in line:
        return "命令含主目录展开（~）"
    try:
        first_toks = shlex.split(line)
    except ValueError:
        return "命令引号不闭合"
    if first_toks:
        first = first_toks[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", first):
            return "命令含环境变量赋值前缀（NAME=value）"
        base = _basename(first)
        if base in {
            "sudo", "doas", "env", "command", "nohup", "time", "timeout",
            "nice", "exec", "xargs",
        }:
            return "提权/环境包装"
    compound = _compound_reason(line)
    if compound:
        return compound
    # 只读集合/危险用法类拒绝原因同样不可记住（cat .env / 绝对路径 / ls -L / sort -o 等）
    from .permission.command_policy import strict_readonly_command

    safe_reason = strict_readonly_command(line)
    if safe_reason is not None and not allowlist_prefix_can_override(safe_reason):
        return safe_reason
    return None


# ---------------- 内置只读命令白名单 ----------------
# 与用户可编辑的 command_allowlist 不同：这些是系统内置的低风险只读命令，
# 不需要用户逐条配置；仍受高危、复合命令、提权包装与命令替换约束。
SAFE_READONLY_COMMANDS = {
    "echo", "pwd", "ls", "dir", "cat", "type", "head", "tail", "wc",
    "grep", "which", "where", "whoami", "stat", "file",
    "md5sum", "sha1sum", "sha256sum", "du", "df", "sort", "uniq",
    "cut", "tr", "ps", "netstat", "tasklist", "ver", "tree",
}

_SAFE_GIT_SUBCOMMANDS = {
    "status", "diff", "log", "show", "rev-parse", "remote", "branch",
}
_GIT_MUTATING_FLAGS = {
    "-d", "-D", "--delete", "-m", "-M", "--move", "-c", "--copy",
    "--edit-description", "--output", "--ext-diff", "--textconv",
}

_HIGH_RISK_FILE_OPS = {"write_file", "edit_file", "delete_file"}
_SENSITIVE_FILE_SUBOPS = {"write", "append", "edit", "delete", "move"}


def _legacy_high_risk_file_reason(raw_path: str) -> str | None:
    """无 workspace 上下文时的字符串兜底判定（保留旧规则并补全保护清单）。"""
    raw_path = str(raw_path or "").strip().replace("\\", "/")
    if not raw_path:
        return None
    norm = re.sub(r"/+", "/", raw_path).strip("/").lower()
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts:
        return None
    base = parts[-1]
    joined = "/".join(parts)

    # 1. 环境密钥文件（.env / .env.local 等，.env.example 除外）与私钥/凭据
    if (base == ".env" or base.startswith(".env.")) and base != ".env.example":
        return "修改环境变量/密钥文件（.env）"
    if base.endswith((".pem", ".key", ".p12", ".pfx")):
        return "修改密钥文件"
    if base.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")):
        return "修改 SSH 私钥"
    if ".ssh" in parts or base in (".git-credentials", ".netrc", "credentials.json"):
        return "修改凭据文件"

    # 2. Git 钩子与配置（可植入任意命令在 commit/checkout 时执行）
    if ".git/hooks" in joined or joined.endswith(".git/config") or "scripts/githooks" in joined:
        return "修改 Git 钩子或仓库配置"

    # 3. 控制面：数据/账本目录、自写工具、运行目录、回收站、项目记忆
    if base in ("zhiwen.db", "zhiwen.db-wal", "zhiwen.db-shm"):
        return "修改控制面数据库（zhiwen.db）"
    if "data/agent_skills" in joined or "agent_skills/" in joined:
        return "修改技能目录（控制面）"
    if "user_tools/" in joined or joined.endswith("/user_tools") or joined == "user_tools":
        return "修改后端核心代码或自写工具目录"
    if any(
        seg in parts
        for seg in (".mcp-servers", ".playwright-mcp", ".agent_trash", "opensearch_meta")
    ):
        return "修改控制面/运行目录"
    if base == "agents.md":
        return "修改项目记忆文件（AGENTS.md）"

    # 4. 动态工具目录与后端应用代码（user_tools 会在下次请求 prepare 时自动 exec_module）
    if (
        joined.startswith("backend/app/")
        or "/backend/app/" in f"/{joined}/"
        or joined.startswith("app/user_tools/")
    ):
        return "修改后端核心代码或自写工具目录"

    return None


def high_risk_file_operation(
    name: str,
    args: dict | None,
    workspace=None,
    settings=None,
) -> str | None:
    """高危文件写/删判定：触碰密钥/控制面/项目记忆/源码/Git 钩子时强制人工确认。

    2026-12-22（权限模型 v2）：
    - 提供 workspace 时按**真实路径**分类（`permission.paths.classify_path`）：
      密钥/控制面属于硬拒绝（节点层先行拦截），项目记忆（AGENTS.md）/知问源码/
      Git 钩子/配置返回原因 → 任何模式都必须显式人工确认；
    - 未提供 workspace 时回落到字符串规则（兼容旧调用与单测）。
    """
    args = args or {}
    if name == "file_tool":
        op = str(args.get("operation") or "").strip().lower()
        if op not in _SENSITIVE_FILE_SUBOPS:
            return None
    elif name not in _HIGH_RISK_FILE_OPS:
        return None

    raw_path = str(args.get("path") or "").strip()
    if not raw_path:
        return None
    if workspace is not None:
        from pathlib import Path as _Path

        from .permission.paths import classify_path, real_path, unsafe_path_shape

        shape = unsafe_path_shape(raw_path)
        if shape:
            return shape
        p = _Path(raw_path).expanduser()
        target = p if p.is_absolute() else _Path(workspace) / p
        protection = classify_path(settings, real_path(target))
        if protection.write_requires_confirm:
            if protection.kind == "memory":
                return "修改项目记忆文件（AGENTS.md）需人工确认"
            if protection.kind == "git_control":
                return f"{protection.reason}（可植入任意命令）"
            return protection.reason
        if protection.write_hard_blocked:
            return protection.reason
        return None
    return _legacy_high_risk_file_reason(raw_path)


def safe_readonly_command(
    command: str,
    workspace=None,
    settings=None,
    *,
    allow_outside: bool = False,
) -> str | None:
    """内置只读命令判定：None = 可自动放行；否则返回拒绝原因。

    2026-12-22（权限模型 v2 · Phase 0 §5.3）：委托严格 T0 解析器
    `permission.command_policy.strict_readonly_command`——拒绝 `$VAR`/`~`/通配/
    环境赋值前缀/绝对路径/`..`/敏感文件，并在提供 workspace 时按真实路径校验
    每个参数（工作区内、非受保护路径）。旧实现的可绕过行为已移除。
    """
    from .permission.command_policy import strict_readonly_command

    return strict_readonly_command(
        command,
        workspace=workspace,
        settings=settings,
        allow_outside=allow_outside,
    )


def allowlist_prefix_can_override(reason: str) -> bool:
    """safe_readonly_command 的拒绝原因里，哪些允许被用户白名单前缀覆盖。

    只有「程序本身不在只读集合」这类策略性拒绝可以被用户显式信任覆盖
    （否则用户白名单将完全失效）；已知危险用法——命令替换、提权包装、
    sort/tree 的 -o、uniq 输出文件、git 改写/外部程序参数——必须始终人工
    确认。否则白名单里一条 `git diff` 就能让 `git diff --output=out.diff`
    静默写文件，「永久允许」里的 `echo` 能让 ``echo `rm -rf x` `` 直接执行。
    新增拒绝原因默认不可覆盖（安全侧默认）。
    """
    if reason == "不在只读命令集合":
        return True
    return reason.startswith("git ") and reason.endswith(" 不在只读集合")

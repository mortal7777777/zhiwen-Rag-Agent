"""路径规范化、默认工作区解析与受保护路径分类（权限模型 v2 · Phase 0 §5.1/§5.2）。

所有保护判定一律基于**真实路径**：`os.path.normcase(os.path.realpath(os.path.expanduser(p)))`，
不靠原始字符串前缀匹配（防 symlink / junction / `..` / 大小写 / 8.3 短名 / 盘符相对 /
ADS / UNC / `\\\\?\\` 前缀绕过）。

保护级别（PathProtection.kind）：
- ``secret``：密钥/凭据（.env*（.env.example 除外）、私钥、.ssh、凭据文件）——读写都硬拒绝；
- ``control``：控制面数据（动态取 settings.data_dir / settings.meta_dir、user_tools、
  .mcp-servers、.playwright-mcp、.agent_trash、~/.zhiwen 等）——读写都硬拒绝；
  例外：data_dir/agent_workspace（默认工作区）按普通工作区处理；data_dir/tool_results
  保留只读 carve-out（read_file 可读，写入仍拒绝）；
- ``memory``：项目记忆文件（AGENTS.md / project_memory_file）——读取允许，写入必须显式人工确认
  （日常档下工作区内的 AGENTS.md 由引擎按普通项目文件放行，见 engine._daily_workspace_memory）；
- ``git_control``：.git/hooks、.git/config、scripts/githooks——写入必须显式人工确认；
- ``harness_source``：运行中的知问源码树（`app.__file__` 判定 / 冻结解包目录）——写入必须
  显式人工确认（默认工作区 data_dir/agent_workspace 豁免）；与知问无关的普通项目代码不受限。
"""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# 默认工作区目录名：data_dir/agent_workspace（C5：独立于源码与用户目录）
AGENT_WORKSPACE_DIRNAME = "agent_workspace"
# 只读 carve-out 目录名：data_dir/tool_results（大工具输出落盘，read_file 可读）
TOOL_RESULTS_DIRNAME = "tool_results"


# ---------------- 真实路径规范化 ----------------


def strip_extended_prefix(path: str) -> str:
    """去掉 Windows 扩展长度/设备前缀（\\\\?\\ / \\\\?\\UNC\\），便于统一比较。"""
    s = str(path or "")
    if os.name == "nt":
        if s.startswith("\\\\?\\UNC\\"):
            s = "\\\\" + s[8:]
        elif s.startswith("\\\\?\\"):
            s = s[4:]
    return s


def real_path(path) -> Path:
    """解析为真实路径（展开 ~、解析符号链接/junction、规范大小写与 8.3 短名）。

    与 `Path.resolve()` 的区别：额外剥掉 `\\\\?\\` 前缀并经过 `os.path.realpath`；
    返回值保留磁盘上的真实大小写（供 relative_to 等路径运算使用）。
    """
    s = strip_extended_prefix(os.path.expanduser(str(path)))
    try:
        real = os.path.realpath(s)
    except (OSError, ValueError):
        real = os.path.abspath(s)
    return Path(strip_extended_prefix(real))


def canonical_path(path) -> str:
    """比较用规范键：`normcase(realpath(expanduser(p)))`（Windows 下小写）。"""
    return os.path.normcase(str(real_path(path)))


def _within_canonical(child: str, root: str) -> bool:
    """两个规范键的包含判断（child == root 或位于其下）。"""
    if not child or not root:
        return False
    if child == root:
        return True
    base = root.rstrip("\\/") + os.sep
    return child.startswith(base)


def is_within(child, root) -> bool:
    """真实路径包含判断：child 等于 root 或位于 root 之下。"""
    return _within_canonical(canonical_path(child), canonical_path(root))


_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")


def unsafe_path_shape(raw: str) -> str | None:
    """拒绝危险路径形态：UNC、\\\\?\\ / \\\\.\\ 设备前缀、盘符相对 C:foo、ADS 冒号、NUL。"""
    s = str(raw or "")
    if not s.strip():
        return None
    if "\x00" in s or "\r" in s or "\n" in s:
        return "路径含非法控制字符"
    if os.name == "nt":
        s2 = s.replace("/", "\\")
        if s2.startswith("\\\\?\\") or s2.startswith("\\\\.\\"):
            return "不支持设备/扩展前缀路径（\\\\?\\ / \\\\.\\）"
        if s2.startswith("\\\\"):
            return "不支持 UNC 网络路径（\\\\server\\share）"
        if _DRIVE_REL_RE.match(s2):
            return "不支持盘符相对路径（C:foo）"
        body = s2[2:] if re.match(r"^[A-Za-z]:", s2) else s2
        if ":" in body:
            return "路径含冒号（NTFS 备用数据流/非法路径）"
    return None


# ---------------- 工作区根校验与解析 ----------------

_POSIX_FORBIDDEN_ROOTS = {
    "/", "/etc", "/usr", "/bin", "/sbin", "/boot", "/dev", "/proc", "/sys",
    "/var", "/root", "/home", "/opt", "/lib", "/lib64",
}


def forbidden_workspace_root_reason(path) -> str | None:
    """工作区根目录黑名单：盘根、用户主目录（及其祖先）、系统目录。

    C5：拒绝把盘根（C:\\）、%USERPROFILE%、C:\\Windows 等设为工作区。
    """
    raw = str(path or "").strip().strip('"')
    if not raw:
        return "路径为空"
    shape = unsafe_path_shape(raw)
    if shape:
        return shape
    try:
        p = real_path(raw)
    except Exception as exc:  # noqa: BLE001
        return f"路径无效：{exc}"
    key = os.path.normcase(str(p))
    # 盘根 / 文件系统根
    try:
        if p.parent == p:
            return "不能使用盘根/文件系统根目录作为工作区"
    except Exception:  # noqa: BLE001
        pass
    # 用户主目录及其祖先（C:\Users、/home 等）
    try:
        home = real_path(Path.home())
        home_key = os.path.normcase(str(home))
        if key == home_key:
            return "不能使用用户主目录（%USERPROFILE%）作为工作区"
        if any(os.path.normcase(str(parent)) == key for parent in home.parents):
            return "不能使用包含用户主目录的上层目录作为工作区"
    except Exception:  # noqa: BLE001
        pass
    # Windows 系统目录
    sys_dirs: set[str] = set()
    for env_name in (
        "SystemRoot",
        "windir",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramData",
    ):
        value = os.environ.get(env_name)
        if value:
            try:
                sys_dirs.add(os.path.normcase(str(real_path(value))))
            except Exception:  # noqa: BLE001
                continue
    if os.name == "nt":
        try:
            sys_dirs.add(os.path.normcase(str(real_path(r"C:\Windows"))))
        except Exception:  # noqa: BLE001
            pass
    if key in sys_dirs:
        return "不能使用系统目录作为工作区"
    if os.name != "nt":
        norm_posix = str(p).replace("\\", "/").rstrip("/") or "/"
        if norm_posix in _POSIX_FORBIDDEN_ROOTS:
            return "不能使用系统根目录/系统目录作为工作区"
    return None


def _configured_data_dir(settings) -> Path:
    from ..config import PROJECT_ROOT
    from ..runtime_config import effective

    value = None
    if settings is not None:
        try:
            value = effective(settings, "data_dir")
        except Exception:  # noqa: BLE001
            value = None
    if value:
        return real_path(value)
    return real_path(PROJECT_ROOT / "data")


def _configured_meta_dir(settings) -> Path:
    from ..config import PROJECT_ROOT

    value = getattr(settings, "meta_dir", None) if settings is not None else None
    if value:
        return real_path(value)
    return real_path(PROJECT_ROOT / "opensearch_meta")


def default_workspace(settings) -> Path:
    """默认工作区：data_dir/agent_workspace（自动创建）。"""
    p = _configured_data_dir(settings) / AGENT_WORKSPACE_DIRNAME
    p.mkdir(parents=True, exist_ok=True)
    return real_path(p)


def resolve_workspace(settings, project_dir: str | None = None) -> Path:
    """解析工具工作区：tool_workspace → project_dir → data_dir/agent_workspace。

    - 不再回落 `backend/` 或冻结解包目录（A1）；
    - 配置指向盘根/用户目录/系统目录时记警告并回落默认工作区（运行时兜底）；
    - 默认工作区自动创建。
    """
    from ..runtime_config import effective

    configured = str(effective(settings, "tool_workspace") or "").strip()
    raw = configured or (str(project_dir).strip() if project_dir else "")
    if raw:
        reason = forbidden_workspace_root_reason(raw)
        if reason:
            logger.warning(
                "拒绝把 %s 作为工作区（%s），回退默认工作区 data_dir/%s",
                raw,
                reason,
                AGENT_WORKSPACE_DIRNAME,
            )
        else:
            p = real_path(raw)
            p.mkdir(parents=True, exist_ok=True)
            return p
    return default_workspace(settings)


# ---------------- 受保护路径分类 ----------------


@dataclass(frozen=True)
class PathProtection:
    """一条路径的保护判定结果（kind 为空串 = 普通路径）。"""

    kind: str = ""
    reason: str = ""
    read_blocked: bool = False
    write_hard_blocked: bool = False
    write_requires_confirm: bool = False

    @property
    def write_blocked(self) -> bool:
        return self.write_hard_blocked or self.write_requires_confirm

    @property
    def protected(self) -> bool:
        return bool(self.kind)


_SECRET_BASENAMES = {
    ".git-credentials",
    ".netrc",
    "_netrc",
    ".htpasswd",
    ".pgpass",
    "credentials.json",
    "application_default_credentials.json",
}
_SECRET_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
)
_SSH_KEY_PREFIXES = (
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "id_xmss",
)
_HARNESS_EXEC_DIR_NAMES = {".mcp-servers", ".playwright-mcp", ".agent_trash"}


def secret_basename_reason(basename: str) -> str | None:
    """单个文件名的密钥/凭据规则（`.env.example` 例外）。"""
    b = str(basename or "").strip().lower()
    if not b:
        return None
    if b == ".env" or (b.startswith(".env.") and b != ".env.example"):
        return "环境变量/密钥文件（.env）"
    if b in _SECRET_BASENAMES:
        return "凭据文件"
    if b.endswith(_SECRET_SUFFIXES):
        return "密钥文件"
    if any(b.startswith(prefix) for prefix in _SSH_KEY_PREFIXES):
        return "SSH 私钥"
    return None


def secret_path_reason(path) -> str | None:
    """路径中是否包含密钥/凭据（含 `.ssh` 目录段）。"""
    parts = [p for p in re.split(r"[\\/]+", str(path or "")) if p]
    if not parts:
        return None
    if ".ssh" in [p.lower() for p in parts]:
        return "SSH 密钥目录（.ssh）"
    return secret_basename_reason(parts[-1])


def harness_root() -> Path | None:
    """运行中知问源码根（开发态=仓库根；冻结态=解包目录/可执行文件目录）。"""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None)
        if base:
            try:
                return real_path(base)
            except Exception:  # noqa: BLE001
                return None
        return real_path(Path(sys.executable).resolve().parent)
    try:
        import app as app_pkg

        app_file = getattr(app_pkg, "__file__", None)
        if app_file:
            # backend/app/__init__.py → parents[2] = rag_knowledge_base/
            return real_path(Path(app_file).resolve().parents[2])
    except Exception:  # noqa: BLE001
        return None
    return None


def _user_tools_dir() -> Path | None:
    try:
        from ..user_tool_loader import USER_TOOLS_DIR

        return real_path(USER_TOOLS_DIR)
    except Exception:  # noqa: BLE001
        return None


def _memory_paths(settings) -> list[str]:
    out: list[str] = []
    try:
        from ..project_memory import project_memory_path

        out.append(canonical_path(project_memory_path(settings)))
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..config import PROJECT_ROOT

        out.append(canonical_path(PROJECT_ROOT / "AGENTS.md"))
    except Exception:  # noqa: BLE001
        pass
    return out


def _desktop_config_dirs() -> list[str]:
    """桌面端 Electron userData 目录（规范键）：config.json 可能保存 apiToken。"""
    candidates: list[str] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(os.path.join(appdata, "zhiwen-desktop"))
    try:
        home = Path.home()
        candidates.append(str(home / ".config" / "zhiwen-desktop"))
        candidates.append(
            str(home / "Library" / "Application Support" / "zhiwen-desktop")
        )
    except Exception:  # noqa: BLE001
        pass
    out: list[str] = []
    for raw in candidates:
        try:
            out.append(os.path.normcase(str(real_path(raw))))
        except Exception:  # noqa: BLE001
            out.append(os.path.normcase(raw))
    return out


def classify_path(settings, path) -> PathProtection:
    """对任意路径做保护分类（真实路径判定）。"""
    raw = str(path or "")
    if not raw.strip():
        return PathProtection()
    shape = unsafe_path_shape(raw)
    if shape:
        return PathProtection(
            kind="control",
            reason=shape,
            read_blocked=True,
            write_hard_blocked=True,
        )
    p = real_path(raw)
    pc = os.path.normcase(str(p))

    # 1. 密钥/凭据（任何位置硬拒绝）
    s_reason = secret_path_reason(p)
    if s_reason:
        return PathProtection(
            kind="secret",
            reason=s_reason,
            read_blocked=True,
            write_hard_blocked=True,
        )

    # 2. 控制面目录（动态求值，不写死 data/zhiwen.db）
    try:
        data_dir = _configured_data_dir(settings)
        data_c = os.path.normcase(str(data_dir))
        agent_ws_c = os.path.normcase(str(data_dir / AGENT_WORKSPACE_DIRNAME))
        tool_results_c = os.path.normcase(str(data_dir / TOOL_RESULTS_DIRNAME))
        if _within_canonical(pc, data_c):
            if _within_canonical(pc, agent_ws_c):
                pass  # 默认工作区：普通工作区区域（信任规则另行控制）
            elif _within_canonical(pc, tool_results_c):
                return PathProtection(
                    kind="control",
                    reason="工具输出目录（data_dir/tool_results，只读）",
                    read_blocked=False,
                    write_hard_blocked=True,
                )
            else:
                return PathProtection(
                    kind="control",
                    reason="智问数据/控制面目录（data_dir）",
                    read_blocked=True,
                    write_hard_blocked=True,
                )
    except Exception:  # noqa: BLE001
        pass
    try:
        meta_c = os.path.normcase(str(_configured_meta_dir(settings)))
        if _within_canonical(pc, meta_c):
            return PathProtection(
                kind="control",
                reason="运行账本/控制面目录（meta_dir）",
                read_blocked=True,
                write_hard_blocked=True,
            )
    except Exception:  # noqa: BLE001
        pass
    try:
        user_tools = _user_tools_dir()
        if user_tools is not None and _within_canonical(
            pc, os.path.normcase(str(user_tools))
        ):
            return PathProtection(
                kind="control",
                reason="自写工具目录（user_tools）",
                read_blocked=True,
                write_hard_blocked=True,
            )
    except Exception:  # noqa: BLE001
        pass
    try:
        zhiwen_home = Path.home() / ".zhiwen"
        if _within_canonical(pc, os.path.normcase(str(real_path(zhiwen_home)))):
            return PathProtection(
                kind="control",
                reason="智问用户配置目录（~/.zhiwen）",
                read_blocked=True,
                write_hard_blocked=True,
            )
    except Exception:  # noqa: BLE001
        pass
    # 桌面端 Electron userData（app.setName('zhiwen-desktop')）：config.json 在
    # 「接入已有服务」模式下可能存 apiToken；整目录按控制面处理（读写硬拒绝）。
    # 例外：冻结核心的默认工作区 data_dir/agent_workspace 可能位于 userData 之下，
    # 保持普通工作区（上方 data_dir 分支已放行，这里不能反手拦掉）。
    for desk_dir in _desktop_config_dirs():
        if _within_canonical(pc, desk_dir):
            try:
                data_dir = _configured_data_dir(settings)
                agent_ws_c = os.path.normcase(str(data_dir / AGENT_WORKSPACE_DIRNAME))
                if _within_canonical(pc, agent_ws_c):
                    continue
            except Exception:  # noqa: BLE001
                pass
            return PathProtection(
                kind="control",
                reason="桌面端配置目录（zhiwen-desktop）",
                read_blocked=True,
                write_hard_blocked=True,
            )
    low_parts = [seg.lower() for seg in p.parts]
    for dirname in _HARNESS_EXEC_DIR_NAMES:
        if dirname in low_parts:
            label = {
                ".mcp-servers": "MCP 运行目录",
                ".playwright-mcp": "Playwright 运行目录",
                ".agent_trash": "回收站目录",
            }[dirname]
            return PathProtection(
                kind="control",
                reason=f"{label}（{dirname}）",
                read_blocked=True,
                write_hard_blocked=True,
            )

    # 3. 项目记忆文件（允许读，写入必须显式确认，不可 auto）
    if p.name.lower() == "agents.md" or pc in _memory_paths(settings):
        return PathProtection(
            kind="memory",
            reason="项目记忆文件（AGENTS.md）",
            write_requires_confirm=True,
        )

    # 4. Git 钩子/仓库配置/钩子脚本（写入可植入任意命令）
    for idx in range(len(low_parts) - 1):
        if low_parts[idx] == ".git" and low_parts[idx + 1] == "hooks":
            return PathProtection(
                kind="git_control",
                reason="Git 钩子目录（.git/hooks）",
                write_requires_confirm=True,
            )
        if low_parts[idx] == "scripts" and low_parts[idx + 1] == "githooks":
            return PathProtection(
                kind="git_control",
                reason="Git 钩子脚本（scripts/githooks）",
                write_requires_confirm=True,
            )
    if len(low_parts) >= 2 and low_parts[-2:] == [".git", "config"]:
        return PathProtection(
            kind="git_control",
            reason="Git 仓库配置（.git/config）",
            write_requires_confirm=True,
        )

    # 5. 知问自身源码树（默认工作区 data_dir/agent_workspace 豁免）
    try:
        root = harness_root()
        if root is not None and _within_canonical(pc, os.path.normcase(str(root))):
            data_dir = _configured_data_dir(settings)
            agent_ws_c = os.path.normcase(str(data_dir / AGENT_WORKSPACE_DIRNAME))
            if not _within_canonical(pc, agent_ws_c):
                return PathProtection(
                    kind="harness_source",
                    reason="知问运行源码（修改后重启会影响权限/行为）",
                    write_requires_confirm=True,
                )
    except Exception:  # noqa: BLE001
        pass
    return PathProtection()

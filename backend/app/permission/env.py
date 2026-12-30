"""子进程环境变量白名单构建器（权限模型 v2 · Phase 0 §5.3）。

背景：后端进程本身持有 `.env.local` 注入的密钥（`MYSQL_URL`、`*_API_KEY`）与
桌面端注入的 `ZHIWEN_API_TOKEN`。此前 bash / bash_background / hooks / verify /
run_sandbox_command / workspace_info 的 git 探活直接继承完整 `os.environ`，模型
执行一条 `echo $MYSQL_URL` 就能拿到数据库口令。

本模块提供唯一的子进程环境构建入口 `build_subprocess_env()`：
- 只从 `os.environ` 复制最小白名单（PATH/HOME/TEMP/系统目录等，保证 Git Bash、
  Python、Node、git 正常运行）；
- 显式拒绝任何看起来像密钥/口令的环境变量名（即使将来有人误加进白名单）；
- 需要额外透传非敏感变量时，用环境变量 `ZHIWEN_SUBPROCESS_ENV_PASSTHROUGH`
  （逗号分隔的名字）显式声明；
- 调用方可通过 `extra` 追加本次子进程专用的变量（如 GIT_OPTIONAL_LOCKS）。
"""

from __future__ import annotations

import os
import re

# 跨平台最小白名单
_BASE_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "TZ",
    "TMPDIR",
    "LANG",
    "TEMP",
    "TMP",
)

# Windows 必需项（Git Bash / Python / Node / git 定位系统 DLL 与控制台编码）
_WINDOWS_ENV_KEYS = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "OS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "NUMBER_OF_PROCESSORS",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "USERNAME",
    "USERDOMAIN",
    "COMPUTERNAME",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "PROGRAMDATA",
    "PUBLIC",
    # conda / venv：让子进程里的 python 仍能定位同一环境（非密钥）
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
    "CONDA_EXE",
    "CONDA_SHLVL",
    "VIRTUAL_ENV",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
)

# 看起来像密钥/凭据的环境变量名：任何情况下都不透传
_SECRET_ENV_RE = re.compile(
    r"(?:^|_)("
    r"API_?KEYS?|TOKENS?|SECRETS?|PASSWORDS?|PASSWD|PWD_HASH|CREDENTIALS?|"
    r"AUTH|PRIVATE_KEY|ACCESS_KEY|SESSION_KEY"
    r")(?:$|_)",
    re.IGNORECASE,
)
_EXACT_SECRET_ENV_NAMES = {
    "MYSQL_URL",
    "DATABASE_URL",
    "DB_URL",
    "DSN",
    "REDIS_URL",
    "MONGO_URL",
    "PGPASSWORD",
    "ZHIWEN_API_TOKEN",
    "PROMPT_ADMIN_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "SENSENOVA_API_KEY",
    "TAVILY_API_KEY",
    "EXA_API_KEY",
}

PASSTHROUGH_ENV_NAME = "ZHIWEN_SUBPROCESS_ENV_PASSTHROUGH"


def is_secret_env_name(name: str) -> bool:
    """环境变量名是否属于密钥/凭据类（永不透传给子进程）。"""
    key = str(name or "").strip()
    if not key:
        return False
    if key.upper() in _EXACT_SECRET_ENV_NAMES:
        return True
    return bool(_SECRET_ENV_RE.search(key))


def _passthrough_names() -> list[str]:
    raw = os.environ.get(PASSTHROUGH_ENV_NAME, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def build_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造子进程环境：最小白名单 + 显式额外项；密钥类变量一律剥离。"""
    keys: list[str] = list(_BASE_ENV_KEYS)
    if os.name == "nt":
        keys.extend(_WINDOWS_ENV_KEYS)
    keys.extend(_passthrough_names())
    env: dict[str, str] = {}
    for key in keys:
        if is_secret_env_name(key):
            continue
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    # LC_* 本地化变量（非密钥）
    for key, value in os.environ.items():
        if key.startswith("LC_") and not is_secret_env_name(key):
            env.setdefault(key, value)
    for key, value in (extra or {}).items():
        if value is None:
            continue
        env[str(key)] = str(value)
    # 兜底：即使 extra 里混入密钥名也不透传（除非在显式白名单里以非密钥名声明）
    for key in list(env):
        if is_secret_env_name(key):
            env.pop(key, None)
    return env

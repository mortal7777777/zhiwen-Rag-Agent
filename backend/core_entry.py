"""冻结核心后端 sidecar 入口（PyInstaller onedir，见 desktop/scripts/build_backend_core.py）。

桌面端「基础应用版」内置冻结的核心后端：只包含对话/记忆/提示词/工具等核心能力，
知识库（OpenSearch + 本地 BGE/reranker）与 OCR（Paddle Worker）作为扩展外置，
不随核心包分发。

启动环境（由桌面端注入；未注入时冻结入口自动回落到用户数据目录）：
- ZHIWEN_HOST / ZHIWEN_PORT（默认 127.0.0.1:8000）
- ZHIWEN_USER_DATA 或 APPDATA/zhiwen-desktop → DATA_DIR / META_DIR / ZHIWEN_LOG_DIR
  （知识库扩展 manifest 或旧版接入元数据声明了既有 data_dir / meta_dir 时，
  未显式设置 DATA_DIR / META_DIR 的情况下优先复用该工作区目录）
- 数据库默认 SQLite（``<DATA_DIR>/zhiwen.db``）；显式 MYSQL_URL 仍走 MySQL
- 不从只读安装目录/仓库 .env.local 读取配置

注意：本模块顶层不得导入 app.*（需先写入环境变量默认值再加载 app.main）。
"""

from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path


def default_user_data_dir(env: dict | None = None) -> Path:
    """与 Electron 桌面端一致的 userData 目录（%APPDATA%/zhiwen-desktop）。"""
    env = os.environ if env is None else env
    explicit = str(env.get("ZHIWEN_USER_DATA", "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if os.name == "nt":
        base = str(env.get("APPDATA", "") or "").strip() or str(
            Path.home() / "AppData" / "Roaming"
        )
    else:
        base = str(env.get("XDG_DATA_HOME", "") or "").strip() or str(
            Path.home() / ".local" / "share"
        )
    return Path(base) / "zhiwen-desktop"


def apply_frozen_env_defaults(env: dict | None = None) -> dict:
    """冻结模式下为 data/meta/logs 目录提供可写默认值（不覆盖显式环境变量）。

    DATA_DIR / META_DIR 未显式提供时，先看知识库扩展是否接入/声明了既有工作区
    （仓库 data/ 与 opensearch_meta/），否则回落到 userData 下的 data/meta。
    """
    env = os.environ if env is None else env
    if not getattr(sys, "frozen", False):
        return env
    base = default_user_data_dir(env)
    env.setdefault("ZHIWEN_USER_DATA", str(base))
    env.setdefault("ZHIWEN_LOG_DIR", str(base / "logs"))
    data_default = base / "data"
    meta_default = base / "meta"
    if "DATA_DIR" not in env or "META_DIR" not in env:
        workspace: dict = {}
        try:
            # 延迟导入：本模块顶层不能导入 app.*（需先就绪环境变量默认值）；
            # app.extensions 仅依赖标准库，不会提前加载 app.config / app.main。
            from app.extensions import resolve_knowledge_base_workspace

            workspace = resolve_knowledge_base_workspace(env=env) or {}
        except Exception:  # noqa: BLE001 - 解析失败回落 userData 默认目录
            workspace = {}
        if "DATA_DIR" not in env and workspace.get("data_dir"):
            data_default = Path(workspace["data_dir"])
        if "META_DIR" not in env and workspace.get("meta_dir"):
            meta_default = Path(workspace["meta_dir"])
    env.setdefault("DATA_DIR", str(data_default))
    env.setdefault("META_DIR", str(meta_default))
    return env


def main() -> int:
    apply_frozen_env_defaults()
    multiprocessing.freeze_support()
    host = os.environ.get("ZHIWEN_HOST", "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.environ.get("ZHIWEN_PORT", "8000") or 8000)
    except ValueError:
        port = 8000
    import uvicorn

    from app.main import app

    uvicorn.run(app, host=host, port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

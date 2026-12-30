"""外置扩展包清单、路径解析与安装元数据（阶段 3A）。

目录约定（按优先级）：
1. 显式环境变量 ``ZHIWEN_EXTENSIONS_DIR``；
2. ``ZHIWEN_USER_DATA``（桌面端 / 冻结核心 sidecar 注入）下的 ``extensions/``；
3. 冻结运行时（``sys.frozen``）默认用户数据目录 ``<APPDATA>/zhiwen-desktop/extensions``；
4. 仓库开发模式兜底 ``<data_dir>/extensions``。

每个扩展占一个子目录 ``<extensions_dir>/<id>/``：
- ``manifest.json``：扩展包自带清单（schema 1）；
- ``install-meta.json``：安装器写入的安装元数据（source / sha256 / installed_at）；
- 其余为扩展载荷（OpenSearch 目录、OCR Worker 脚本/解释器/虚拟环境等）。

manifest.json（schema 1）示例：
```json
{
  "schema": 1,
  "id": "knowledge_base",
  "name": "知识库",
  "version": "1.2.0",
  "kind": "local",
  "config": {"opensearch_home": "opensearch"},
  "health": {"type": "http", "url": "http://127.0.0.1:9200/_cluster/health"}
}
```
- ``id`` 仅允许 ``knowledge_base`` / ``ocr``；
- ``kind`` = ``local``（本地托管，入口在扩展目录内）或 ``external``（外部服务 ``config.url``）；
- ``config`` 内的路径默认必须落在扩展目录内（相对 manifest 目录），
  绝对路径需要显式 ``config.allow_external_paths: true``；
- 路径解析优先级：显式环境变量（``ZHIWEN_OPENSEARCH_HOME`` / ``OCR_WORKER_PYTHON`` /
  ``OCR_WORKER_SCRIPT``，兼容旧用法与测试）> manifest 配置 > 仓库默认路径；
- 外部服务 URL 例外：manifest ``kind=external`` 的 ``config.url`` 在未显式设置
  ``OPENSEARCH_URL`` / ``PADDLE_OCR_URL`` 环境变量时生效（其余情况回退既有设置）。

坏清单不会让调用方崩溃：``read_manifest_state`` 捕获全部解析/校验错误并转成
``error`` 文本，由 capabilities / API 转成明确 detail。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

MANIFEST_SCHEMA = 1
MANIFEST_FILENAME = "manifest.json"
INSTALL_META_FILENAME = "install-meta.json"
SUPPORTED_EXTENSION_IDS = ("knowledge_base", "ocr")
DEFAULT_OPENSEARCH_HOME = r"D:\opensearch\opensearch-3.5.0"

_VERSION_RE = re.compile(r"^\d+(?:\.\d+){0,3}(?:[-+][0-9A-Za-z][0-9A-Za-z.-]*)?$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

def _is_http_url(value) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


class ManifestError(ValueError):
    """manifest.json 校验失败（消息可直接展示给用户）。"""


# ---------------------------------------------------------------------- 版本


def parse_version(value) -> tuple[tuple[int, ...], str]:
    """解析语义化版本（最多 4 段数字 + 可选 `-预发布` / `+构建`）。

    返回 ``(数字段元组, 预发布标记)``；不合法抛出 :class:`ManifestError`。
    """
    if not isinstance(value, str):
        raise ManifestError("version 必须是字符串")
    text = value.strip()
    if not text or not _VERSION_RE.match(text):
        raise ManifestError(f"version 格式不合法：{value!r}")
    core_part = text.split("+", 1)[0]
    pre = ""
    if "-" in core_part:
        core_str, pre = core_part.split("-", 1)
    else:
        core_str = core_part
    numbers = tuple(int(part) for part in core_str.split("."))
    return numbers, pre


def compare_versions(a: str, b: str) -> int:
    """比较两个版本：a>b 返回 1，相等 0，a<b 返回 -1（忽略 +build）。"""
    na, pa = parse_version(a)
    nb, pb = parse_version(b)
    width = max(len(na), len(nb))
    na = na + (0,) * (width - len(na))
    nb = nb + (0,) * (width - len(nb))
    if na != nb:
        return -1 if na < nb else 1
    if pa == pb:
        return 0
    # 同核心版本：正式版 > 预发布版
    if not pa:
        return 1
    if not pb:
        return -1
    return -1 if pa < pb else 1


# ---------------------------------------------------------------------- 目录


def _env_or_os(env: dict | None) -> dict:
    return os.environ if env is None else env


def _default_user_data_dir(env: dict) -> Path:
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


def extensions_dir(env: dict | None = None, settings=None) -> Path:
    """扩展根目录（见模块文档的优先级）。"""
    env = _env_or_os(env)
    explicit = str(env.get("ZHIWEN_EXTENSIONS_DIR", "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if str(env.get("ZHIWEN_USER_DATA", "") or "").strip():
        return _default_user_data_dir(env) / "extensions"
    if getattr(sys, "frozen", False):
        return _default_user_data_dir(env) / "extensions"
    data_dir = getattr(settings, "data_dir", None) if settings is not None else None
    if data_dir:
        return Path(data_dir) / "extensions"
    env_data = str(env.get("DATA_DIR", "") or "").strip()
    if env_data:
        return Path(env_data).expanduser() / "extensions"
    return Path(__file__).resolve().parents[2] / "data" / "extensions"


def repo_root() -> Path:
    """仓库根（backend/app/extensions.py → parents[2]）。"""
    return Path(__file__).resolve().parents[2]


def uninstalled_marker_path(
    ext_id: str, env: dict | None = None, settings=None
) -> Path:
    """卸载标记文件（记录该扩展被卸载过，防止开发机旧路径回退误判已安装）。"""
    return extensions_dir(env, settings) / f".uninstalled-{ext_id}"


# ---------------------------------------------------------------------- manifest 校验


def _resolve_config_path(
    raw, base_dir: Path, allow_external: bool, key: str
) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ManifestError(f"config.{key} 必须是非空路径字符串")
    text = raw.strip()
    raw_path = Path(text)
    is_abs = raw_path.is_absolute() or bool(re.match(r"^[A-Za-z]:[\\/]", text))
    base = Path(base_dir).resolve()
    if is_abs:
        if not allow_external:
            raise ManifestError(
                f"config.{key} 不允许绝对路径：{text}（需 config.allow_external_paths=true）"
            )
        return raw_path.expanduser().resolve()
    target = (base / raw_path).resolve()
    try:
        inside = target == base or target.is_relative_to(base)
    except AttributeError:  # pragma: no cover - Python < 3.9
        inside = str(target).startswith(str(base) + os.sep)
    if not inside:
        raise ManifestError(f"config.{key} 越界，不允许指向扩展目录之外：{text}")
    return target


def _normalize_health(raw) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ManifestError("health 必须是对象")
    out: dict = {}
    kind = raw.get("type", "http")
    if kind not in ("http", "tcp", "none"):
        raise ManifestError(f"health.type 不合法：{kind!r}")
    out["type"] = kind
    url = raw.get("url")
    if url is not None:
        if not _is_http_url(url):
            raise ManifestError("health.url 必须是 http/https URL")
        out["url"] = url.strip()
    if "port" in raw and raw.get("port") is not None:
        port = raw.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise ManifestError("health.port 必须是 1-65535 的整数")
        out["port"] = port
    if "path" in raw and raw.get("path") is not None:
        path = raw.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ManifestError("health.path 必须以 / 开头")
        out["path"] = path
    if "timeout_s" in raw and raw.get("timeout_s") is not None:
        timeout = raw.get("timeout_s")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ManifestError("health.timeout_s 必须是正数")
        out["timeout_s"] = float(timeout)
    return out


def validate_manifest(
    data, *, expected_id: str | None = None, base_dir: Path | None = None
) -> dict:
    """校验并归一化 manifest.json（schema 1）；失败抛 :class:`ManifestError`。"""
    if not isinstance(data, dict):
        raise ManifestError("扩展清单必须是 JSON 对象")
    schema = data.get("schema")
    if isinstance(schema, bool) or schema != MANIFEST_SCHEMA:
        raise ManifestError(f"不支持的清单 schema：{schema!r}（需要 {MANIFEST_SCHEMA}）")
    ext_id = data.get("id")
    if not isinstance(ext_id, str) or ext_id not in SUPPORTED_EXTENSION_IDS:
        raise ManifestError(f"未知扩展 id：{ext_id!r}")
    if expected_id is not None and ext_id != expected_id:
        raise ManifestError(f"清单 id（{ext_id}）与目标扩展（{expected_id}）不一致")
    version = data.get("version")
    parse_version(version)  # 校验格式
    name = data.get("name")
    if name is not None and not isinstance(name, str):
        raise ManifestError("name 必须是字符串")
    description = data.get("description")
    if description is not None and not isinstance(description, str):
        raise ManifestError("description 必须是字符串")
    kind = data.get("kind", "local")
    if kind not in ("local", "external"):
        raise ManifestError(f"kind 不合法：{kind!r}（仅支持 local / external）")

    raw_config = data.get("config", {})
    if raw_config is None:
        raw_config = {}
    if not isinstance(raw_config, dict):
        raise ManifestError("config 必须是对象")
    allow_external = raw_config.get("allow_external_paths", False)
    if not isinstance(allow_external, bool):
        raise ManifestError("config.allow_external_paths 必须是布尔值")

    config: dict = {"allow_external_paths": allow_external}
    root = Path(base_dir) if base_dir is not None else None

    # 公共：外部服务 URL / 环境变量
    url = raw_config.get("url")
    if url is not None:
        if not _is_http_url(url):
            raise ManifestError("config.url 必须是 http/https URL")
        config["url"] = url.strip()
    raw_env = raw_config.get("env")
    if raw_env is not None:
        if not isinstance(raw_env, dict):
            raise ManifestError("config.env 必须是对象")
        env_map: dict[str, str] = {}
        for key, value in raw_env.items():
            if not isinstance(key, str) or not _ENV_KEY_RE.match(key):
                raise ManifestError(f"config.env 键名不合法：{key!r}")
            if not isinstance(value, str):
                raise ManifestError(f"config.env.{key} 必须是字符串")
            env_map[key] = value
        if env_map:
            config["env"] = env_map

    if kind == "external":
        if not config.get("url"):
            raise ManifestError("external 模式必须提供 config.url")
        if ext_id == "knowledge_base":
            # external 知识库扩展可额外声明本地模型 / 模型运行时 / 既有工作区目录
            # （需 allow_external_paths）
            allowed_paths = (
                "embedding_model_dir",
                "reranker_cache_dir",
                "local_model_runtime_python",
                "local_model_runtime_script",
                "data_dir",
                "meta_dir",
            )
            required_paths = ()
        else:
            allowed_paths = ()
            required_paths = ()
    else:
        allowed_paths: tuple[str, ...]
        required_paths: tuple[str, ...]
        if ext_id == "knowledge_base":
            allowed_paths = (
                "opensearch_home",
                "embedding_model_dir",
                "reranker_cache_dir",
                "local_model_runtime_python",
                "local_model_runtime_script",
                "data_dir",
                "meta_dir",
            )
            required_paths = ("opensearch_home",)
        else:
            allowed_paths = (
                "ocr_worker_python",
                "ocr_worker_script",
                "model_dir",
                "model_cache_dir",
            )
            required_paths = ("ocr_worker_script",)
    if kind == "local" or ext_id == "knowledge_base":
        for key in allowed_paths:
            if key not in raw_config or raw_config.get(key) is None:
                continue
            raw_value = raw_config[key]
            if root is not None:
                # 校验路径合法性，同时把原值保留（安装后目录可能移动，重新解析）
                _resolve_config_path(raw_value, root, allow_external, key)
            elif not isinstance(raw_value, str) or not raw_value.strip():
                raise ManifestError(f"config.{key} 必须是非空路径字符串")
            config[key] = raw_value.strip() if isinstance(raw_value, str) else raw_value
        for key in required_paths:
            if key not in config:
                raise ManifestError(f"local 模式缺少必需配置 config.{key}")

    health = _normalize_health(data.get("health"))

    return {
        "schema": MANIFEST_SCHEMA,
        "id": ext_id,
        "name": (name or "").strip()[:120],
        "description": (description or "").strip()[:500],
        "version": str(version).strip(),
        "kind": kind,
        "config": config,
        "health": health,
    }


# ---------------------------------------------------------------------- manifest 加载


@dataclass
class ManifestState:
    id: str
    extension_dir: Path
    manifest_path: Path
    exists: bool = False
    manifest: dict | None = None
    error: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def valid(self) -> bool:
        return self.manifest is not None and not self.error


def _path_within(child: Path, parent: Path) -> bool:
    try:
        resolved_child = child.resolve()
        resolved_parent = parent.resolve()
    except OSError:
        return False
    try:
        return resolved_child == resolved_parent or resolved_child.is_relative_to(
            resolved_parent
        )
    except AttributeError:  # pragma: no cover
        return str(resolved_child).startswith(str(resolved_parent) + os.sep)


def read_manifest_state(
    ext_id: str,
    *,
    env: dict | None = None,
    settings=None,
) -> ManifestState:
    """读取扩展目录与 manifest.json（任何错误转成 state.error，不抛异常）。"""
    root = extensions_dir(env, settings)
    ext_dir = root / ext_id
    manifest_path = ext_dir / MANIFEST_FILENAME
    state = ManifestState(id=ext_id, extension_dir=ext_dir, manifest_path=manifest_path)
    if ext_id not in SUPPORTED_EXTENSION_IDS:
        state.error = f"未知扩展 id：{ext_id}"
        return state
    try:
        if ext_dir.is_symlink():
            state.exists = True
            state.error = "扩展目录是符号链接，已拒绝加载"
            return state
        if not ext_dir.exists():
            return state
        if not ext_dir.is_dir():
            state.exists = True
            state.error = f"扩展路径不是目录：{ext_dir}"
            return state
        state.exists = True
        if not _path_within(ext_dir, root):
            state.error = f"扩展目录越界：{ext_dir}"
            return state
        if not manifest_path.is_file():
            state.error = "缺少 manifest.json"
            return state
        try:
            raw_text = manifest_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            state.error = f"无法读取 manifest.json：{exc}"
            return state
        try:
            data = json.loads(raw_text)
        except ValueError as exc:
            state.error = f"manifest.json 不是合法 JSON：{str(exc)[:160]}"
            return state
        try:
            state.manifest = validate_manifest(data, expected_id=ext_id, base_dir=ext_dir)
        except ManifestError as exc:
            state.error = f"扩展清单无效：{exc}"
            return state
        meta_path = ext_dir / INSTALL_META_FILENAME
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                if isinstance(meta, dict):
                    state.meta = meta
            except (OSError, ValueError):
                logger.warning("扩展 %s 的 %s 无法解析，已忽略", ext_id, INSTALL_META_FILENAME)
    except OSError as exc:
        state.exists = True
        state.error = f"读取扩展目录失败：{exc}"
    return state


def manifest_path_value(state: ManifestState, key: str) -> Path | None:
    """把 manifest config 里的相对/绝对路径解析为绝对 Path。"""
    if not state.valid:
        return None
    cfg = state.manifest.get("config") or {}
    raw = cfg.get(key)
    if raw is None:
        return None
    try:
        return _resolve_config_path(
            raw, state.extension_dir, bool(cfg.get("allow_external_paths")), key
        )
    except ManifestError:
        return None


def resolve_knowledge_base_workspace(
    env: dict | None = None,
    settings=None,
) -> dict:
    """解析知识库扩展声明的既有工作区目录（data_dir / meta_dir）。

    优先级：
    1. manifest config.data_dir / config.meta_dir（接入已有服务时显式写入）；
    2. 旧版接入清单（0.3.13 及以前没有上述键）的 install-meta.attached_repo_root
       下的 data/ 与 opensearch_meta/（兼容升级后自动生效）。

    只返回实际存在的目录；否则调用方回落到桌面 userData 默认目录。
    """
    env_eff = _env_or_os(env)
    result: dict = {"data_dir": None, "meta_dir": None, "source": ""}
    state = read_manifest_state("knowledge_base", env=env_eff, settings=settings)
    if not state.valid:
        return result
    config = state.manifest.get("config") or {}
    for key in ("data_dir", "meta_dir"):
        if config.get(key):
            candidate = manifest_path_value(state, key)
            if candidate is not None and candidate.is_dir():
                result[key] = candidate
    if result["data_dir"] is not None or result["meta_dir"] is not None:
        result["source"] = "manifest"
        return result
    repo_raw = str((state.meta or {}).get("attached_repo_root") or "").strip()
    if repo_raw:
        try:
            repo = Path(repo_raw).expanduser().resolve()
        except (OSError, RuntimeError):
            repo = None
        if repo is not None and repo.is_dir():
            data_dir = repo / "data"
            meta_dir = repo / "opensearch_meta"
            if data_dir.is_dir():
                result["data_dir"] = data_dir.resolve()
            if meta_dir.is_dir():
                result["meta_dir"] = meta_dir.resolve()
            if result["data_dir"] is not None or result["meta_dir"] is not None:
                result["source"] = "attached_repo_root"
    return result


def _check_kb_optional_paths(
    config: dict, base_dir: Path, allow_external: bool
) -> tuple[bool, str]:
    """知识库模型目录 / 本地模型运行时的可选声明校验（local/external 共用）。"""
    for model_key in ("embedding_model_dir", "reranker_cache_dir"):
        raw = config.get(model_key)
        if not raw:
            continue
        try:
            model_dir = _resolve_config_path(raw, base_dir, allow_external, model_key)
        except ManifestError as exc:
            return False, str(exc)
        if not model_dir.is_dir():
            return False, f"缺少模型目录（{model_key}）：{model_dir}"
        try:
            has_entries = any(model_dir.iterdir())
        except OSError:
            has_entries = False
        if not has_entries:
            return False, f"模型目录为空（{model_key}）：{model_dir}"
    raw_script = config.get("local_model_runtime_script")
    if raw_script:
        try:
            runtime_script = _resolve_config_path(
                raw_script, base_dir, allow_external, "local_model_runtime_script"
            )
        except ManifestError as exc:
            return False, str(exc)
        if not runtime_script.is_file():
            return False, f"缺少本地模型运行时脚本：{runtime_script}"
    raw_python = config.get("local_model_runtime_python")
    if raw_python:
        try:
            runtime_python = _resolve_config_path(
                raw_python, base_dir, allow_external, "local_model_runtime_python"
            )
        except ManifestError as exc:
            return False, str(exc)
        if not runtime_python.exists():
            return False, f"本地模型运行时解释器不存在：{runtime_python}"
    # 既有工作区目录（接入已有服务时复用仓库 data/opensearch_meta）
    for workspace_key, label in (("data_dir", "知识库数据目录"), ("meta_dir", "知识库元数据目录")):
        raw_dir = config.get(workspace_key)
        if not raw_dir:
            continue
        try:
            workspace_dir = _resolve_config_path(
                raw_dir, base_dir, allow_external, workspace_key
            )
        except ManifestError as exc:
            return False, str(exc)
        if not workspace_dir.is_dir():
            return False, f"缺少{label}（{workspace_key}）：{workspace_dir}"
    return True, ""


def manifest_entry_detail(ext_id: str, manifest: dict, base_dir: Path) -> tuple[bool, str]:
    """校验本地扩展入口产物是否存在（external 模式要求 URL，知识库可附带模型路径）。"""
    kind = manifest.get("kind", "local")
    config = manifest.get("config") or {}
    allow_external = bool(config.get("allow_external_paths"))
    if kind == "external":
        if not config.get("url"):
            return False, "external 模式缺少 config.url"
        if ext_id == "knowledge_base":
            return _check_kb_optional_paths(config, base_dir, allow_external)
        return True, ""
    if ext_id == "knowledge_base":
        try:
            home = _resolve_config_path(
                config.get("opensearch_home"), base_dir, allow_external, "opensearch_home"
            )
        except ManifestError as exc:
            return False, str(exc)
        if not home.is_dir():
            return False, f"缺少 OpenSearch 目录：{home}"
        launcher = (
            home / "bin" / "opensearch.bat"
            if os.name == "nt"
            else home / "bin" / "opensearch"
        )
        if not launcher.exists():
            return False, f"缺少 OpenSearch 启动脚本：{launcher}"
        # 本地 BGE/reranker 模型与模型运行时为可选配置；声明了就必须存在
        return _check_kb_optional_paths(config, base_dir, allow_external)
    if ext_id == "ocr":
        try:
            script = _resolve_config_path(
                config.get("ocr_worker_script"), base_dir, allow_external, "ocr_worker_script"
            )
        except ManifestError as exc:
            return False, str(exc)
        if not script.is_file():
            return False, f"缺少 OCR Worker 脚本：{script}"
        raw_python = config.get("ocr_worker_python")
        if raw_python:
            try:
                python = _resolve_config_path(
                    raw_python, base_dir, allow_external, "ocr_worker_python"
                )
            except ManifestError as exc:
                return False, str(exc)
            if not python.exists():
                return False, f"OCR Worker 解释器不存在：{python}"
        return True, ""
    return False, f"未知扩展 id：{ext_id}"


# ---------------------------------------------------------------------- 路径/URL 解析（env > manifest > 默认）


def _read_first_line(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    for line in text.splitlines():
        value = line.strip()
        if value:
            return value
    return ""


def resolve_opensearch_home(
    env: dict | None = None,
    root: Path | None = None,
    settings=None,
) -> Path:
    """OpenSearch 安装目录：ZHIWEN_OPENSEARCH_HOME > manifest > 仓库指针 > 默认路径。"""
    env = _env_or_os(env)
    explicit = str(env.get("ZHIWEN_OPENSEARCH_HOME", "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state = read_manifest_state("knowledge_base", env=env, settings=settings)
    if state.valid and state.manifest["kind"] == "local":
        home = manifest_path_value(state, "opensearch_home")
        if home is not None:
            return home
    pointer = _read_first_line((root or repo_root()) / ".zhiwen-opensearch")
    if pointer:
        return Path(pointer)
    return Path(DEFAULT_OPENSEARCH_HOME)


def resolve_opensearch_url(settings, env: dict | None = None) -> str:
    """OpenSearch 服务地址：显式 OPENSEARCH_URL env > external manifest > 生效设置。"""
    from .runtime_config import effective_or

    env = _env_or_os(env)
    explicit = str(env.get("OPENSEARCH_URL", "") or "").strip()
    if explicit:
        return explicit
    state = read_manifest_state("knowledge_base", env=env, settings=settings)
    if state.valid and state.manifest.get("kind") in ("local", "external"):
        url = str((state.manifest.get("config") or {}).get("url") or "").strip()
        if url:
            return url
    return str(effective_or(settings, "opensearch_url", "http://localhost:9200") or "").strip()


def resolve_ocr_worker_script(env: dict | None = None, settings=None) -> Path:
    """OCR Worker 脚本：OCR_WORKER_SCRIPT > manifest > 仓库默认脚本。"""
    env = _env_or_os(env)
    explicit = str(env.get("OCR_WORKER_SCRIPT", "") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state = read_manifest_state("ocr", env=env, settings=settings)
    if state.valid and state.manifest["kind"] == "local":
        script = manifest_path_value(state, "ocr_worker_script")
        if script is not None:
            return script
    return Path(__file__).resolve().parents[1] / "scripts" / "dev" / "paddle_ocr_worker.py"


def resolve_ocr_worker_python(env: dict | None = None, settings=None) -> str:
    """OCR Worker 解释器：OCR_WORKER_PYTHON > manifest > 后端解释器（冻结时为空）。"""
    env = _env_or_os(env)
    explicit = str(env.get("OCR_WORKER_PYTHON", "") or "").strip()
    if explicit:
        return explicit
    state = read_manifest_state("ocr", env=env, settings=settings)
    if state.valid and state.manifest["kind"] == "local":
        python = manifest_path_value(state, "ocr_worker_python")
        if python is not None:
            return str(python)
    if getattr(sys, "frozen", False):
        return ""
    return sys.executable


def resolve_ocr_worker_env(env: dict | None = None, settings=None) -> dict[str, str]:
    """local OCR 扩展 manifest 中声明的附加环境变量（config.env）。

    若声明 ``config.model_cache_dir``，自动注入 ``PADDLE_PDX_CACHE_HOME``
    （PaddleX 模型缓存落在扩展目录内；显式 env 已配置时不覆盖）。
    """
    state = read_manifest_state("ocr", env=env, settings=settings)
    if state.valid and state.manifest["kind"] == "local":
        config = state.manifest.get("config") or {}
        env_map = dict(config.get("env") or {})
        cache = manifest_path_value(state, "model_cache_dir")
        if cache is not None:
            env_map.setdefault("PADDLE_PDX_CACHE_HOME", str(cache))
        return env_map
    return {}


def extension_model_dir(
    ext_id: str,
    key: str,
    *,
    settings=None,
    env: dict | None = None,
) -> Path | None:
    """扩展 manifest 声明的本地模型目录（嵌入/重排；local 或带路径声明的 external）。

    返回的目录仅表示清单声明的绝对路径（是否已下载由调用方判断）。
    """
    state = read_manifest_state(ext_id, env=env, settings=settings)
    if not state.valid:
        return None
    config = state.manifest.get("config") or {}
    if state.manifest.get("kind") == "external" and key not in config:
        return None
    if state.manifest.get("kind") not in ("local", "external"):
        return None
    return manifest_path_value(state, key)


def resolve_local_model_runtime(
    settings=None, env: dict | None = None
) -> dict:
    """本地 BGE 嵌入/重排运行时信息（manifest 声明 + 环境变量覆盖）。

    返回：
      url: 运行时地址（LOCAL_MODEL_RUNTIME_URL 或 http://127.0.0.1:8091）
      explicit_url: 是否由环境变量显式指定（显式指定时优先走 HTTP 运行时）
      force: ZHIWEN_LOCAL_MODEL_RUNTIME_FORCE=1 强制走运行时（测试/调优）
      declared: manifest 同时声明了存在的运行时脚本与解释器
      python/script: 运行时解释器与 worker 脚本路径字符串
      embedding_model_dir/reranker_cache_dir: 模型目录 Path | None
      env: manifest config.env
    """
    env = _env_or_os(env)
    explicit_url = str(env.get("LOCAL_MODEL_RUNTIME_URL", "") or "").strip().rstrip("/")
    raw_force = str(env.get("ZHIWEN_LOCAL_MODEL_RUNTIME_FORCE", "") or "").strip().lower()
    info: dict = {
        "url": explicit_url or "http://127.0.0.1:8091",
        "explicit_url": bool(explicit_url),
        "force": raw_force in ("1", "true", "yes", "on"),
        "declared": False,
        "python": "",
        "script": "",
        "embedding_model_dir": None,
        "reranker_cache_dir": None,
        "env": {},
    }
    state = read_manifest_state("knowledge_base", env=env, settings=settings)
    if not state.valid:
        return info
    config = state.manifest.get("config") or {}
    script = manifest_path_value(state, "local_model_runtime_script")
    python = manifest_path_value(state, "local_model_runtime_python")
    info["embedding_model_dir"] = manifest_path_value(state, "embedding_model_dir")
    info["reranker_cache_dir"] = manifest_path_value(state, "reranker_cache_dir")
    info["env"] = dict(config.get("env") or {})
    if script is not None:
        info["script"] = str(script)
    if python is not None:
        info["python"] = str(python)
    if (
        script is not None
        and python is not None
        and script.is_file()
        and python.exists()
    ):
        info["declared"] = True
    return info


def resolve_ocr_url(settings, env: dict | None = None) -> str:
    """OCR Worker 地址：显式 PADDLE_OCR_URL env > external manifest > 生效设置。"""
    from .runtime_config import effective_or

    env = _env_or_os(env)
    explicit = str(env.get("PADDLE_OCR_URL", "") or "").strip()
    if explicit:
        return explicit
    state = read_manifest_state("ocr", env=env, settings=settings)
    if state.valid and state.manifest["kind"] == "external":
        url = str((state.manifest.get("config") or {}).get("url") or "").strip()
        if url:
            return url
    return str(effective_or(settings, "paddle_ocr_url", "http://127.0.0.1:8090") or "").strip()


# ---------------------------------------------------------------------- catalog


def catalog_path(env: dict | None = None) -> Path | None:
    env = _env_or_os(env)
    raw = str(env.get("ZHIWEN_EXTENSION_CATALOG", "") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def parse_catalog(data, *, base_dir: Path | None = None) -> list[dict]:
    """解析扩展目录（catalog）JSON，非法条目静默跳过并记录警告。"""
    entries = data.get("extensions") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return []
    out: list[dict] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        ext_id = item.get("id")
        if ext_id not in SUPPORTED_EXTENSION_IDS:
            continue
        version = item.get("version")
        try:
            parse_version(version)
        except ManifestError:
            logger.warning("扩展目录条目版本不合法，已忽略：%s", item)
            continue
        entry: dict = {
            "id": ext_id,
            "version": str(version).strip(),
            "name": str(item.get("name") or "").strip()[:120],
            "description": str(item.get("description") or "").strip()[:500],
            "notes": str(item.get("notes") or "").strip()[:1000],
        }
        url = item.get("url")
        if url is not None:
            if not _is_http_url(url):
                logger.warning("扩展目录条目 url 不合法，已忽略：%s", ext_id)
                continue
            entry["url"] = url.strip()
        path = item.get("path")
        if path is not None:
            if not isinstance(path, str) or not path.strip():
                continue
            raw_path = Path(path.strip()).expanduser()
            if not raw_path.is_absolute() and base_dir is not None:
                raw_path = (base_dir / raw_path).resolve()
            entry["path"] = str(raw_path)
        if "url" not in entry and "path" not in entry:
            continue
        if "sha256" in item and item.get("sha256") is not None:
            sha = item.get("sha256")
            if not isinstance(sha, str) or not _SHA256_RE.match(sha.strip()):
                logger.warning("扩展目录条目 sha256 不合法，已忽略：%s", ext_id)
                continue
            entry["sha256"] = sha.strip().lower()
        size = item.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            entry["size"] = size
        out.append(entry)
    return out


_CATALOG_MAX_BYTES = 512 * 1024
_CATALOG_REMOTE_TTL_S = 300.0
_catalog_remote_cache: dict[str, tuple[float, object]] = {}


def catalog_remote_url(env: dict | None = None, settings=None) -> str:
    """远程 catalog URL：环境变量 > 设置页 > 空。"""
    env_eff = _env_or_os(env)
    explicit = str(env_eff.get("ZHIWEN_EXTENSION_CATALOG_URL", "") or "").strip()
    if explicit:
        return explicit
    if settings is not None:
        try:
            from .runtime_config import effective_or

            value = str(effective_or(settings, "extension_catalog_url", "") or "").strip()
            if value:
                return value
        except Exception:  # noqa: BLE001
            pass
    return ""


def catalog_public_key(env: dict | None = None, settings=None) -> str:
    env_eff = _env_or_os(env)
    explicit = str(env_eff.get("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", "") or "").strip()
    if explicit:
        return explicit
    if settings is not None:
        try:
            from .runtime_config import effective_or

            return str(
                effective_or(settings, "extension_catalog_public_key", "") or ""
            ).strip()
        except Exception:  # noqa: BLE001
            pass
    return ""


def catalog_signing_payload(data: dict) -> bytes:
    """签名载荷：去掉 signature 字段后的规范 JSON（排序键、紧凑分隔、UTF-8）。"""
    unsigned = {k: v for k, v in data.items() if k != "signature"}
    return json.dumps(
        unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _load_ed25519_public_key(raw: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    text = str(raw or "").strip()
    if not text:
        raise ValueError("公钥为空")
    if text.startswith("-----BEGIN"):
        return load_pem_public_key(text.encode("utf-8"))
    compact = "".join(text.split())
    try:
        blob = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("公钥不是合法 base64") from exc
    if blob.startswith(b"-----BEGIN"):
        return load_pem_public_key(blob)
    if len(blob) == 32:
        return Ed25519PublicKey.from_public_bytes(blob)
    raise ValueError("公钥解码后不是 32 字节 Ed25519 原始公钥")


def verify_catalog_signature(data, public_key: str) -> bool:
    """校验 catalog 的 Ed25519 签名（签名对象为去 signature 的规范 JSON）。"""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not isinstance(data, dict):
        return False
    signature = data.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        logger.warning("扩展目录缺少 signature（已配置验签公钥）")
        return False
    try:
        key = _load_ed25519_public_key(public_key)
        if not isinstance(key, Ed25519PublicKey):
            logger.warning("扩展目录验签公钥类型不是 Ed25519")
            return False
        sig_bytes = base64.b64decode("".join(signature.split()), validate=True)
        key.verify(sig_bytes, catalog_signing_payload(data))
        return True
    except InvalidSignature:
        logger.warning("扩展目录签名校验失败")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("扩展目录验签失败：%s", exc)
        return False


def _fetch_remote_catalog(url: str, env: dict | None = None) -> object | None:
    """拉取远程 catalog（TTL 缓存 + 限额；失败时回退旧缓存）。"""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        logger.warning("扩展目录 URL 不合法（仅支持 http/https）：%s", url)
        return None
    now = time.monotonic()
    cached = _catalog_remote_cache.get(url)
    if cached is not None and now - cached[0] < _CATALOG_REMOTE_TTL_S:
        return cached[1]
    env_eff = _env_or_os(env)
    timeout = 15.0
    try:
        timeout_raw = str(env_eff.get("ZHIWEN_EXTENSION_CATALOG_TIMEOUT_S", "") or "").strip()
        if timeout_raw:
            timeout = max(1.0, min(120.0, float(timeout_raw)))
    except ValueError:
        timeout = 15.0
    try:
        from .capabilities import is_local_url
        from .network import make_httpx_client, make_local_client

        client_factory = make_local_client if is_local_url(url) else make_httpx_client
        with client_factory(timeout=timeout, follow_redirects=True) as client:
            response = client.get(url)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        raw = response.content
        if len(raw) > _CATALOG_MAX_BYTES:
            raise ValueError(f"目录体积超过上限（{_CATALOG_MAX_BYTES} 字节）")
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("拉取远程扩展目录失败（%s）：%s", url, exc)
        if cached is not None:
            return cached[1]
        return None
    _catalog_remote_cache[url] = (now, data)
    return data


def load_catalog(env: dict | None = None, settings=None) -> list[dict]:
    """加载扩展目录（环境变量本地文件 > 环境变量/设置页远程 URL；默认空）。

    配置了验签公钥（``ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY`` 或设置页
    ``extension_catalog_public_key``）时，目录 JSON 必须带合法 Ed25519
    ``signature``，否则整体拒收（返回空列表）。
    """
    env_eff = _env_or_os(env)
    path = catalog_path(env)
    base_dir: Path | None = None
    if path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            logger.warning("读取扩展目录失败（%s）：%s", path, exc)
            return []
        base_dir = path.parent
    else:
        url = catalog_remote_url(env, settings)
        if not url:
            return []
        data = _fetch_remote_catalog(url, env)
        if data is None:
            return []
    public_key = catalog_public_key(env_eff, settings)
    if public_key:
        if not verify_catalog_signature(data, public_key):
            return []
    return parse_catalog(data, base_dir=base_dir)


def catalog_entry_for(
    ext_id: str, env: dict | None = None, settings=None
) -> dict | None:
    """该扩展在 catalog 中版本最高的条目。"""
    best: dict | None = None
    for entry in load_catalog(env, settings):
        if entry.get("id") != ext_id:
            continue
        if best is None:
            best = entry
            continue
        try:
            newer = compare_versions(entry["version"], best["version"]) > 0
        except ManifestError:
            newer = False
        if newer:
            best = entry
    return best


# ---------------------------------------------------------------------- 状态元数据


def extension_metadata(
    ext_id: str, settings=None, env: dict | None = None
) -> dict:
    """供 capabilities / 扩展列表使用的清单元数据（不探活、不抛异常）。"""
    env = _env_or_os(env)
    state = read_manifest_state(ext_id, env=env, settings=settings)
    catalog = catalog_entry_for(ext_id, env=env, settings=settings)
    available_version = catalog["version"] if catalog else None
    marker = uninstalled_marker_path(ext_id, env=env, settings=settings)
    meta: dict = {
        "managed": state.exists,
        "uninstalled": bool(not state.exists and marker.is_file()),
        "extension_dir": str(state.extension_dir),
        "kind": None,
        "version": None,
        "installed_at": None,
        "source": None,
        "sha256": None,
        "available_version": available_version,
        "update_available": False,
        "uninstallable": False,
        "manifest_error": state.error or "",
        "entry_ok": False,
        "entry_detail": "",
        "external": False,
        "health": {},
        "config": {},
        "components": {},
    }
    if state.valid:
        manifest = state.manifest
        install_meta = state.meta or {}
        entry_ok, entry_detail = manifest_entry_detail(
            ext_id, manifest, state.extension_dir
        )
        meta.update(
            kind=manifest["kind"],
            version=manifest["version"],
            installed_at=install_meta.get("installed_at"),
            source=install_meta.get("source"),
            sha256=install_meta.get("sha256"),
            uninstallable=True,
            entry_ok=entry_ok,
            entry_detail=entry_detail,
            external=manifest["kind"] == "external",
            health=dict(manifest.get("health") or {}),
            config=dict(manifest.get("config") or {}),
            components=dict(install_meta.get("components") or {})
            if isinstance(install_meta.get("components"), dict)
            else {},
        )
        if available_version:
            try:
                meta["update_available"] = (
                    compare_versions(available_version, manifest["version"]) > 0
                )
            except ManifestError:
                meta["update_available"] = False
    elif state.exists:
        meta["uninstallable"] = True
    return meta

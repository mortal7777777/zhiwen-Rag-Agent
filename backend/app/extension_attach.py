"""接入已有服务（独立冻结核心模式复用本机仓库的 OpenSearch / OCR / 本地模型）。

流程：
1. ``discover_existing_services`` 探测本机已有服务与资源（只读、不启动任何进程）；
2. ``attach_existing_extensions`` 把选中的资源写成扩展 manifest / install-meta
   （``source: "attached"``），之后检索/OCR/本地模型按常规扩展解析路径；
3. 已有服务在运行时用 ``kind=external`` 复用（不接管生命周期）；未运行但给出
   安装目录/解释器时用 ``kind=local`` + ``allow_external_paths=true`` 指向仓库
   既有资源（不复制大文件、不重新下载）。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import extension_installer as installer
from .extensions import (
    INSTALL_META_FILENAME,
    MANIFEST_FILENAME,
    ManifestError,
    extension_metadata,
    extensions_dir,
    manifest_path_value,
    read_manifest_state,
    validate_manifest,
)
from .runtime_config import effective_or

logger = logging.getLogger(__name__)

_OPENSEARCH_LAUNCHERS = ("opensearch.bat", "opensearch")
_OCR_HEALTH_SUFFIX = "/health"
_OS_HEALTH_SUFFIX = "/_cluster/health"
_OS_KEYWORDS = ("cluster_name", "status", "number_of_nodes")


# ---------------------------------------------------------------------- 工具


def _http_json(url: str, *, timeout: float = 2.0):
    """GET JSON（失败返回 None；不抛异常）。"""
    try:
        from .capabilities import is_local_url
        from .network import make_httpx_client, make_local_client

        factory = make_local_client if is_local_url(url) else make_httpx_client
        with factory(timeout=timeout, follow_redirects=True) as client:
            response = client.get(url)
        if response.status_code != 200:
            return None
        try:
            return response.json()
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001
        return None


def _probe_opensearch(url: str) -> bool:
    base = str(url or "").strip().rstrip("/")
    if not base:
        return False
    data = _http_json(base + _OS_HEALTH_SUFFIX)
    return isinstance(data, dict) and any(k in data for k in _OS_KEYWORDS)


def _probe_ocr_worker(url: str) -> bool:
    base = str(url or "").strip().rstrip("/")
    if not base:
        return False
    data = _http_json(base + _OCR_HEALTH_SUFFIX)
    if not isinstance(data, dict):
        return False
    status = str(data.get("status") or "").strip().lower()
    return status in ("ok", "ready", "healthy") or "model_ready" in data


def _launcher_path(home: Path) -> Path | None:
    for name in _OPENSEARCH_LAUNCHERS:
        candidate = home / "bin" / name
        if candidate.is_file():
            return candidate
    return None


def _dir_non_empty(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return path.is_dir() and next(path.iterdir(), None) is not None
    except OSError:
        return False


def _file_exists(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def _resolve_candidate_path(value) -> Path | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return Path(text).expanduser()
    except (OSError, RuntimeError):
        return None


def _site_packages_dirs(python_exe: Path) -> list[Path]:
    """不导入模块，按目录布局猜测解释器 site-packages（用于快速能力筛查）。"""
    root = python_exe.parent
    candidates = [root / "Lib" / "site-packages", root / "site-packages"]
    lib = root / "lib"
    try:
        if lib.is_dir():
            for entry in lib.iterdir():
                if entry.is_dir() and entry.name.startswith("python"):
                    candidates.append(entry / "site-packages")
    except OSError:
        pass
    return candidates


def _python_has_dist(python_exe: Path, names: tuple[str, ...]) -> bool:
    """解释器 site-packages 是否同时存在全部指定顶级包目录（不导入模块）。"""
    if not _file_exists(python_exe):
        return False
    entries: set[str] = set()
    for sp in _site_packages_dirs(python_exe):
        try:
            if not sp.is_dir():
                continue
            entries.update(p.name.lower() for p in sp.iterdir())
        except OSError:
            continue
    for name in names:
        base = name.replace("-", "_").lower()
        if base not in entries and not any(e.startswith(base + ".") for e in entries):
            return False
    return True


def _python_has_any_dist(python_exe: Path, names: tuple[str, ...]) -> bool:
    return any(_python_has_dist(python_exe, (name,)) for name in names)


def _repo_pointer(repo_root: Path | None, filename: str) -> Path | None:
    """读取仓库根指针文件（.zhiwen-python / .zhiwen-opensearch，首行路径）。"""
    if repo_root is None:
        return None
    pointer = repo_root / filename
    try:
        if not pointer.is_file():
            return None
        raw = pointer.read_text(encoding="utf-8-sig").splitlines()
        first = raw[0].strip() if raw else ""
        if not first:
            return None
        return Path(first)
    except (OSError, UnicodeError):
        return None


def _python_candidates(
    repo_root: Path | None,
    env: dict,
    manifest_state=None,
    env_keys: tuple[str, ...] = (),
) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path | None) -> None:
        if path is None:
            return
        try:
            key = str(path.resolve()).lower()
        except OSError:
            key = str(path).lower()
        if key in seen:
            return
        seen.add(key)
        out.append(path)

    for key in env_keys:
        _add(_resolve_candidate_path(env.get(key)))
    _add(_repo_pointer(repo_root, ".zhiwen-python"))
    if manifest_state is not None:
        for key in ("ocr_worker_python", "local_model_runtime_python"):
            try:
                _add(manifest_path_value(manifest_state, key))
            except Exception:  # noqa: BLE001
                pass
    if repo_root is not None:
        for rel in (
            ".venv/Scripts/python.exe",
            "venv/Scripts/python.exe",
            "backend/.venv/Scripts/python.exe",
            ".venv/bin/python",
            "venv/bin/python",
            "backend/.venv/bin/python",
        ):
            candidate = repo_root / rel
            if _file_exists(candidate):
                _add(candidate)
    conda_prefix = str(env.get("CONDA_PREFIX", "") or "").strip()
    if conda_prefix:
        prefix = Path(conda_prefix)
        _add(prefix / "python.exe")
        _add(prefix / "Scripts" / "python.exe")
        _add(prefix / "bin" / "python")
    try:
        env_file = Path.home() / ".conda" / "environments.txt"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                prefix = Path(line.strip())
                if not str(line).strip():
                    continue
                for rel in (
                    "python.exe",
                    "Scripts/python.exe",
                    "bin/python",
                ):
                    candidate = prefix / rel
                    if _file_exists(candidate):
                        _add(candidate)
    except OSError:
        pass
    if not getattr(sys, "frozen", False):
        _add(Path(sys.executable))
    which_python = shutil.which("python")
    if which_python:
        _add(Path(which_python))
    return out


def _pick_python(candidates: list[Path], dists: tuple[str, ...]) -> Path | None:
    for candidate in candidates:
        if _python_has_dist(candidate, dists):
            return candidate
    return None


def _repo_script(repo_root: Path | None, relative: str) -> Path | None:
    if repo_root is None:
        return None
    candidate = repo_root / relative
    return candidate if candidate.is_file() else None


def normalize_repo_root(raw: str | None = None, env: dict | None = None) -> Path | None:
    env_eff = os.environ if env is None else env
    text = str(raw or "").strip() or str(
        env_eff.get("ZHIWEN_PROJECT_ROOT", "") or ""
    ).strip() or str(env_eff.get("ZHIWEN_REPO_ROOT", "") or "").strip()
    if not text:
        return None
    try:
        path = Path(text).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    return path if path.is_dir() else None


def _detect_opensearch(
    settings, env: dict, existing_state, repo_root: Path | None
) -> dict:
    url_env = str(env.get("OPENSEARCH_URL", "") or "").strip()
    url_setting = str(getattr(settings, "opensearch_url", "") or "").strip()
    url = url_env or url_setting or "http://localhost:9200"
    if existing_state is not None and existing_state.valid:
        existing_url = str(
            (existing_state.manifest.get("config") or {}).get("url") or ""
        ).strip()
        if existing_url and not url_env:
            url = existing_url
    running = _probe_opensearch(url)
    home: Path | None = None
    for candidate in (
        _resolve_candidate_path(env.get("ZHIWEN_OPENSEARCH_HOME")),
        _resolve_candidate_path(env.get("OPENSEARCH_HOME")),
        manifest_path_value(existing_state, "opensearch_home")
        if existing_state is not None and existing_state.valid
        else None,
        _repo_pointer(repo_root, ".zhiwen-opensearch"),
    ):
        if candidate is not None and _launcher_path(candidate) is not None:
            home = candidate
            break
    if running:
        mode = "external"
        detail = f"检测到运行中的 OpenSearch：{url}"
    elif home is not None:
        mode = "local"
        detail = f"检测到本机 OpenSearch 安装目录：{home}"
    else:
        mode = ""
        detail = "未检测到运行中的 OpenSearch，也未找到安装目录"
    return {
        "available": bool(running or home is not None),
        "running": bool(running),
        "url": url.rstrip("/"),
        "home": str(home) if home is not None else "",
        "mode": mode,
        "detail": detail,
    }


def _detect_ocr(settings, env: dict, existing_state, repo_root: Path | None) -> dict:
    url = (
        str(env.get("PADDLE_OCR_URL", "") or "").strip()
        or str(getattr(settings, "paddle_ocr_url", "") or "").strip()
        or "http://127.0.0.1:8090"
    )
    if existing_state is not None and existing_state.valid:
        existing_url = str(
            (existing_state.manifest.get("config") or {}).get("url") or ""
        ).strip()
        if existing_url and not env.get("PADDLE_OCR_URL"):
            url = existing_url
    running = _probe_ocr_worker(url)
    python_candidates = _python_candidates(
        repo_root,
        env,
        manifest_state=existing_state,
        env_keys=("OCR_WORKER_PYTHON", "ZHIWEN_OCR_PYTHON", "ZHIWEN_PYTHON"),
    )
    python = _pick_python(python_candidates, ("paddleocr", "paddle"))
    if python is None:
        python = _pick_python(python_candidates, ("paddleocr",))
    if python is None:
        # 配置里显式给出的解释器（即便无法静态判断依赖）优先于运行中外部模式
        for candidate in python_candidates[:1]:
            if _file_exists(candidate):
                python = candidate
                break
    script: Path | None = None
    for candidate in (
        _resolve_candidate_path(env.get("OCR_WORKER_SCRIPT")),
        _repo_script(repo_root, "backend/scripts/dev/paddle_ocr_worker.py"),
    ):
        if candidate is not None and candidate.is_file():
            script = candidate
            break
    if script is None and existing_state is not None and existing_state.valid:
        candidate = manifest_path_value(existing_state, "ocr_worker_script")
        if candidate is not None and candidate.is_file():
            script = candidate
    if script is None:
        fallback = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "dev"
            / "paddle_ocr_worker.py"
        )
        if fallback.is_file():
            script = fallback
    if running:
        mode = "external"
        detail = f"检测到运行中的 OCR Worker：{url}"
    elif python is not None and script is not None:
        mode = "local"
        detail = f"检测到 OCR 解释器与 Worker 脚本"
    else:
        mode = ""
        missing = []
        if python is None:
            missing.append("解释器")
        if script is None:
            missing.append("Worker 脚本")
        detail = "未检测到运行中的 OCR Worker，缺少 " + "、".join(missing)
    return {
        "available": bool(running or (python is not None and script is not None)),
        "running": bool(running),
        "url": url.rstrip("/"),
        "python": str(python) if python is not None else "",
        "script": str(script) if script is not None else "",
        "mode": mode,
        "detail": detail,
        "python_candidates": [
            str(p)
            for p in python_candidates
            if _file_exists(p)
            and _python_has_any_dist(p, ("paddleocr", "paddle", "torch"))
        ][:8],
    }


def _detect_local_models(
    settings, env: dict, existing_state, repo_root: Path | None
) -> dict:
    embedding: Path | None = None
    reranker: Path | None = None

    def _first_dir(candidates) -> Path | None:
        for candidate in candidates:
            if candidate is not None and _dir_non_empty(candidate):
                return candidate
        return None

    embedding = _first_dir(
        [
            _resolve_candidate_path(env.get("EMBEDDING_MODEL_DIR")),
            manifest_path_value(existing_state, "embedding_model_dir")
            if existing_state is not None and existing_state.valid
            else None,
            _resolve_candidate_path(getattr(settings, "embedding_model_dir", "")),
            (repo_root.parent / "local_models" / "bge-base-zh-v1.5")
            if repo_root is not None
            else None,
        ]
    )
    reranker = _first_dir(
        [
            _resolve_candidate_path(env.get("RERANKER_CACHE_DIR")),
            manifest_path_value(existing_state, "reranker_cache_dir")
            if existing_state is not None and existing_state.valid
            else None,
            _resolve_candidate_path(getattr(settings, "reranker_cache_dir", "")),
            (
                repo_root.parent
                / "local_models"
                / "models--BAAI--bge-reranker-v2-m3"
            )
            if repo_root is not None
            else None,
        ]
    )
    python_candidates = _python_candidates(
        repo_root,
        env,
        manifest_state=existing_state,
        env_keys=("ZHIWEN_LOCAL_MODEL_PYTHON", "ZHIWEN_PYTHON"),
    )
    runtime_python = _pick_python(python_candidates, ("torch", "sentence_transformers"))
    if runtime_python is None:
        runtime_python = _pick_python(python_candidates, ("torch",))
    script: Path | None = None
    for candidate in (
        _resolve_candidate_path(env.get("ZHIWEN_LOCAL_MODEL_WORKER_SCRIPT")),
        _repo_script(repo_root, "backend/scripts/dev/local_model_worker.py"),
    ):
        if candidate is not None and candidate.is_file():
            script = candidate
            break
    if script is None and existing_state is not None and existing_state.valid:
        candidate = manifest_path_value(existing_state, "local_model_runtime_script")
        if candidate is not None and candidate.is_file():
            script = candidate
    if script is None:
        fallback = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "dev"
            / "local_model_worker.py"
        )
        if fallback.is_file():
            script = fallback
    missing: list[str] = []
    if embedding is None:
        missing.append("嵌入模型目录")
    if reranker is None:
        missing.append("重排模型目录")
    if runtime_python is None:
        missing.append("带 torch + sentence-transformers 的 Python")
    if script is None:
        missing.append("模型运行时脚本")
    available = not missing
    return {
        "available": available,
        "embedding_model_dir": str(embedding) if embedding is not None else "",
        "reranker_cache_dir": str(reranker) if reranker is not None else "",
        "runtime_python": str(runtime_python) if runtime_python is not None else "",
        "runtime_script": str(script) if script is not None else "",
        "detail": "检测到本地 BGE 嵌入/重排模型与运行时解释器"
        if available
        else "未完整检测到本地模型资源：缺少 " + "、".join(missing),
        "python_candidates": [
            str(p) for p in python_candidates if _file_exists(p)
        ][:8],
    }


def _detect_workspace(repo_root: Path | None) -> dict:
    """检测仓库根下既有的知识库工作区（data / opensearch_meta / data_versions）。"""
    result = {
        "available": False,
        "repo_root": str(repo_root) if repo_root is not None else "",
        "data_dir": "",
        "meta_dir": "",
        "data_versions_dir": "",
        "detail": "未配置仓库根，未检测到既有知识库工作区",
    }
    if repo_root is None:
        return result
    data_dir = repo_root / "data"
    meta_dir = repo_root / "opensearch_meta"
    versions_dir = repo_root / "data_versions"
    for key, candidate in (
        ("data_dir", data_dir),
        ("meta_dir", meta_dir),
        ("data_versions_dir", versions_dir),
    ):
        if candidate.is_dir():
            result[key] = str(candidate.resolve())
    result["available"] = bool(result["data_dir"] or result["meta_dir"])
    if result["available"]:
        parts = []
        if result["data_dir"]:
            parts.append(f"数据目录 {result['data_dir']}")
        if result["meta_dir"]:
            parts.append(f"元数据目录 {result['meta_dir']}")
        result["detail"] = "检测到既有知识库工作区（" + "；".join(parts) + "）"
    else:
        result["detail"] = "未在仓库根下检测到 data/ 或 opensearch_meta/"
    return result


def discover_existing_services(
    *, repo_root: str | None = None, settings=None, env: dict | None = None
) -> dict:
    from .config import get_settings

    settings = settings if settings is not None else get_settings()
    env_eff = os.environ if env is None else env
    root = normalize_repo_root(repo_root, env_eff)
    kb_state = read_manifest_state("knowledge_base", env=env_eff, settings=settings)
    ocr_state = read_manifest_state("ocr", env=env_eff, settings=settings)
    detected = {
        "opensearch": _detect_opensearch(settings, env_eff, kb_state, root),
        "ocr": _detect_ocr(settings, env_eff, ocr_state, root),
        "local_models": _detect_local_models(settings, env_eff, kb_state, root),
        "workspace": _detect_workspace(root),
    }
    installed = {
        "knowledge_base": bool(kb_state.exists and kb_state.valid),
        "ocr": bool(ocr_state.exists and ocr_state.valid),
    }
    return {
        "ok": True,
        "repo_root": str(root) if root is not None else "",
        "extension_dir": str(extensions_dir(env=env_eff, settings=settings)),
        "installed": installed,
        "detected": detected,
    }


# ---------------------------------------------------------------------- 写入


def _remove_path(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def _write_attached(
    ext_id: str,
    manifest: dict,
    *,
    meta_extra: dict,
    root: Path,
    force: bool = False,
) -> dict:
    target = root / ext_id
    if target.is_symlink():
        raise installer.ExtensionInstallError("扩展目录是符号链接，拒绝写入", 400)
    if target.exists() and not force:
        raise installer.ExtensionInstallError(
            f"扩展 {ext_id} 目录已存在；如需覆盖请先卸载或传 force=true", 409
        )
    try:
        validated = validate_manifest(manifest, expected_id=ext_id, base_dir=target)
    except ManifestError as exc:
        raise installer.ExtensionInstallError(f"生成的扩展清单无效：{exc}", 400)
    staging = root / f".attach-{ext_id}-{uuid.uuid4().hex}"
    backup: Path | None = None
    try:
        staging.mkdir(parents=True, exist_ok=False)
        (staging / MANIFEST_FILENAME).write_text(
            json.dumps(validated, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        meta = {
            "schema": 1,
            "id": ext_id,
            "version": validated["version"],
            "source": "attached",
            "attached_at": datetime.now(timezone.utc).isoformat(),
        }
        meta.update(meta_extra)
        (staging / INSTALL_META_FILENAME).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        if target.exists():
            backup = root / f".trash-attach-{ext_id}-{uuid.uuid4().hex}"
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except OSError:
            if backup is not None and backup.exists() and not target.exists():
                try:
                    os.replace(backup, target)
                except OSError:
                    pass
            raise
        if backup is not None:
            _remove_path(backup)
        try:
            (root / f".uninstalled-{ext_id}").unlink(missing_ok=True)
        except OSError:
            pass
        return validated
    except installer.ExtensionInstallError:
        _remove_path(staging)
        raise
    except OSError as exc:
        _remove_path(staging)
        raise installer.ExtensionInstallError(f"写入扩展目录失败：{exc}", 500)


def _health_url(url: str) -> str:
    base = str(url or "").strip().rstrip("/")
    if base.endswith(_OCR_HEALTH_SUFFIX):
        return base
    return base + _OCR_HEALTH_SUFFIX


def attach_existing_extensions(
    payload: dict | None = None,
    *,
    settings=None,
    env: dict | None = None,
) -> dict:
    from .config import get_settings

    payload = payload or {}
    settings = settings if settings is not None else get_settings()
    env_eff = os.environ if env is None else env
    root = extensions_dir(env=env_eff, settings=settings)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise installer.ExtensionInstallError(f"无法创建扩展目录：{exc}", 500)
    repo_root_raw = str(payload.get("repo_root") or "").strip() or None
    discovered = discover_existing_services(
        repo_root=repo_root_raw, settings=settings, env=env_eff
    )
    os_info = dict(discovered["detected"]["opensearch"])
    ocr_info = dict(discovered["detected"]["ocr"])
    models_info = dict(discovered["detected"]["local_models"])
    workspace_info = dict(discovered["detected"].get("workspace") or {})

    def _override(info: dict, field: str, payload_key: str) -> None:
        value = str(payload.get(payload_key) or "").strip()
        if value:
            info[field] = value

    _override(os_info, "url", "opensearch_url")
    _override(os_info, "home", "opensearch_home")
    _override(ocr_info, "url", "ocr_url")
    _override(ocr_info, "python", "ocr_python")
    _override(ocr_info, "script", "ocr_script")
    _override(models_info, "embedding_model_dir", "embedding_model_dir")
    _override(models_info, "reranker_cache_dir", "reranker_cache_dir")
    _override(models_info, "runtime_python", "local_model_runtime_python")
    _override(models_info, "runtime_script", "local_model_runtime_script")
    _override(workspace_info, "data_dir", "data_dir")
    _override(workspace_info, "meta_dir", "meta_dir")

    workspace_config: dict[str, str] = {}
    for ws_key in ("data_dir", "meta_dir"):
        raw_value = str(workspace_info.get(ws_key) or "").strip()
        if not raw_value:
            continue
        ws_path = Path(raw_value).expanduser()
        if ws_path.is_dir():
            workspace_config[ws_key] = str(ws_path.resolve())
        elif str(payload.get(ws_key) or "").strip():
            raise installer.ExtensionInstallError(
                f"配置的知识库目录不存在（{ws_key}）：{raw_value}", 400
            )

    want_kb = bool(payload.get("knowledge_base", True))
    want_ocr = bool(payload.get("ocr", True))
    want_models = bool(payload.get("local_models", True))
    force = bool(payload.get("force", False))
    attached: list[str] = []
    skipped: dict[str, str] = {}
    now_iso = datetime.now(timezone.utc).isoformat()
    from .extension_provisioning import recipe_version

    if want_kb:
        os_mode = str(os_info.get("mode") or "")
        # 重新按覆盖值判定（payload 可能显式指定 URL / 安装目录）
        if not os_mode:
            if _probe_opensearch(str(os_info.get("url") or "")):
                os_mode = "external"
            elif os_info.get("home") and _launcher_path(
                Path(str(os_info["home"]))
            ) is not None:
                os_mode = "local"
        if not os_mode:
            skipped["knowledge_base"] = "未检测到可复用的 OpenSearch（服务未运行且未找到安装目录）"
        else:
            config: dict = {"allow_external_paths": True, **workspace_config}
            detail = ""
            if os_mode == "external":
                config["url"] = str(os_info["url"]).rstrip("/")
                detail = f"OpenSearch 外部服务 {config['url']}"
            else:
                home = Path(str(os_info["home"])).expanduser()
                if _launcher_path(home) is None:
                    skipped["knowledge_base"] = f"OpenSearch 安装目录缺少入口：{home}"
                    os_mode = ""
                else:
                    config["opensearch_home"] = str(home)
                    detail = f"OpenSearch 本机安装 {home}"
            if os_mode and workspace_config:
                detail += " + 既有工作区 " + " / ".join(
                    sorted(workspace_config)
                )
            if os_mode:
                components: dict = {}
                if want_models and models_info.get("available"):
                    embedding = str(models_info.get("embedding_model_dir") or "").strip()
                    reranker = str(models_info.get("reranker_cache_dir") or "").strip()
                    runtime_python = str(models_info.get("runtime_python") or "").strip()
                    runtime_script = str(models_info.get("runtime_script") or "").strip()
                    if (
                        embedding
                        and reranker
                        and runtime_python
                        and runtime_script
                    ):
                        config["embedding_model_dir"] = embedding
                        config["reranker_cache_dir"] = reranker
                        config["local_model_runtime_python"] = runtime_python
                        config["local_model_runtime_script"] = runtime_script
                        components = {
                            "embedding": {
                                "fingerprint": "attached",
                                "version": "BAAI/bge-base-zh-v1.5",
                                "dest": embedding,
                                "installed_at": now_iso,
                                "attached": True,
                            },
                            "reranker": {
                                "fingerprint": "attached",
                                "version": "BAAI/bge-reranker-v2-m3",
                                "dest": reranker,
                                "installed_at": now_iso,
                                "attached": True,
                            },
                            "runtime": {
                                "fingerprint": "attached",
                                "version": "local-runtime",
                                "dest": runtime_python,
                                "installed_at": now_iso,
                                "attached": True,
                            },
                            "worker": {
                                "fingerprint": "attached",
                                "version": "local-runtime",
                                "dest": runtime_script,
                                "installed_at": now_iso,
                                "attached": True,
                            },
                        }
                        detail += " + 本地 BGE 模型与现有 Python 运行时"
                manifest = {
                    "schema": 1,
                    "id": "knowledge_base",
                    "name": "知识库扩展（接入已有服务）",
                    "description": "复用本机已有 OpenSearch / 本地 BGE 模型（不重新下载）",
                    "version": recipe_version("knowledge_base"),
                    "kind": os_mode,
                    "config": config,
                    "health": {
                        "type": "http",
                        "url": str(os_info["url"]).rstrip("/") + _OS_HEALTH_SUFFIX,
                    },
                }
                lock = installer._lock_for("knowledge_base")
                if not lock.acquire(blocking=False):
                    raise installer.ExtensionInstallError(
                        "知识库扩展正在执行其他安装/升级/卸载任务，请稍后再试", 409
                    )
                try:
                    _write_attached(
                        "knowledge_base",
                        manifest,
                        meta_extra={
                            "attached_repo_root": str(discovered.get("repo_root") or ""),
                            "components": components,
                            "include_models": bool(components),
                            "detail": detail,
                        },
                        root=root,
                        force=force,
                    )
                finally:
                    lock.release()
                attached.append("knowledge_base")
                try:
                    from .extension_supervisor import notify_extension_changed

                    notify_extension_changed("knowledge_base", "install", settings=settings)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("接入知识库扩展后服务联动失败：%s", exc)

    if want_ocr:
        ocr_running = bool(ocr_info.get("running")) or _probe_ocr_worker(
            str(ocr_info.get("url") or "")
        )
        python = str(ocr_info.get("python") or "").strip()
        script = str(ocr_info.get("script") or "").strip()
        if ocr_running:
            manifest = {
                "schema": 1,
                "id": "ocr",
                "name": "OCR 扫描件解析扩展（接入已有服务）",
                "description": "复用本机运行中的 OCR Worker",
                "version": recipe_version("ocr"),
                "kind": "external",
                "config": {"url": str(ocr_info.get("url") or "").rstrip("/")},
                "health": {"type": "http", "url": _health_url(str(ocr_info.get("url") or ""))},
            }
            mode_detail = f"OCR Worker 外部服务 {manifest['config']['url']}"
        elif script and _file_exists(Path(script)) and python:
            manifest = {
                "schema": 1,
                "id": "ocr",
                "name": "OCR 扫描件解析扩展（接入已有服务）",
                "description": "复用本机已有 OCR Python 解释器与 Worker 脚本",
                "version": recipe_version("ocr"),
                "kind": "local",
                "config": {
                    "allow_external_paths": True,
                    "ocr_worker_script": script,
                    "ocr_worker_python": python,
                },
                "health": {"type": "http", "url": _health_url(str(ocr_info.get("url") or ""))},
            }
            mode_detail = f"OCR 本机解释器 {python}"
        else:
            skipped["ocr"] = "未检测到可复用的 OCR Worker 或 Python 解释器/脚本"
            manifest = None
        if manifest is not None:
            lock = installer._lock_for("ocr")
            if not lock.acquire(blocking=False):
                raise installer.ExtensionInstallError(
                    "OCR 扩展正在执行其他安装/升级/卸载任务，请稍后再试", 409
                )
            try:
                _write_attached(
                    "ocr",
                    manifest,
                    meta_extra={
                        "attached_repo_root": str(discovered.get("repo_root") or ""),
                        "components": {},
                        "detail": mode_detail,
                    },
                    root=root,
                    force=force,
                )
            finally:
                lock.release()
            attached.append("ocr")
            try:
                from .extension_supervisor import notify_extension_changed

                notify_extension_changed("ocr", "install", settings=settings)
            except Exception as exc:  # noqa: BLE001
                logger.warning("接入 OCR 扩展后服务联动失败：%s", exc)

    return {
        "ok": True,
        "attached": attached,
        "skipped": skipped,
        "detected": discovered["detected"],
        "extensions": {
            ext_id: extension_metadata(ext_id, settings=settings, env=env_eff)
            for ext_id in ("knowledge_base", "ocr")
        },
    }

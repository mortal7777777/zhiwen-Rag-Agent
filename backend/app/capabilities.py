"""可选扩展能力注册表：核心轻量启动，重依赖能力按需启用。

P1 口径：
- 开关：knowledge_base_enabled / ocr_enabled（真实 Settings 默认关闭；
  测试替身/旧对象缺少字段时按旧行为默认启用，避免破坏存量语义）；
- 依赖探活：/api/capabilities 按需返回 installed/status/detail；
- 核心（对话、工作区文件、提示词、记忆、联网搜索）不依赖 OpenSearch / Paddle。
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import sys
import time
from pathlib import Path

from fastapi import HTTPException

logger = logging.getLogger(__name__)

EXTENSION_SPECS: dict[str, dict] = {
    "knowledge_base": {
        "name": "知识库",
        "description": "文档入库、混合检索与引用出处（OpenSearch + 嵌入 / 重排）",
        "setting": "knowledge_base_enabled",
        "requires": ["mysql", "opensearch"],
        "weight": "heavy",
    },
    "ocr": {
        "name": "OCR 扫描件解析",
        "description": "扫描 PDF / 图片型课件走 PP-StructureV3 Worker；关闭时只解析文本层",
        "setting": "ocr_enabled",
        "requires": ["ocr_worker"],
        "weight": "heavy",
    },
}


def capability_enabled(capability_id: str, settings=None) -> bool:
    """能力是否启用：DB 覆盖 > Settings 属性 > 旧行为回退 True。"""
    spec = EXTENSION_SPECS.get(capability_id)
    if not spec:
        return False
    if settings is None:
        from .config import get_settings

        settings = get_settings()
    try:
        from .runtime_config import effective_or

        return bool(effective_or(settings, spec["setting"], True))
    except Exception:
        return True


def _setting(settings, key: str, fallback):
    try:
        from .runtime_config import effective_or

        value = effective_or(settings, key, fallback)
    except Exception:
        value = fallback
    return fallback if value is None else value


def ocr_worker_script(settings=None) -> Path:
    """OCR Worker 脚本路径：OCR_WORKER_SCRIPT > manifest > 仓库内默认脚本。"""
    from .extensions import resolve_ocr_worker_script

    return resolve_ocr_worker_script(settings=settings)


def ocr_worker_python(env=None, settings=None) -> str:
    """OCR Worker 使用的 Python 解释器。

    优先级：显式 OCR_WORKER_PYTHON > OCR 扩展 manifest > 后端解释器
    （开发模式两者共用 conda 环境）。冻结后的核心后端（阶段 2 sidecar）
    sys.executable 不是 Python，此时返回空串，要求 manifest 或 OCR_WORKER_PYTHON
    指定 OCR 扩展自己的解释器。
    """
    from .extensions import resolve_ocr_worker_python

    return resolve_ocr_worker_python(env=env, settings=settings)


def is_local_url(url: str) -> bool:
    return bool(
        re.match(
            r"^https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:/|$)",
            str(url or "").strip(),
            re.I,
        )
    )


# 兼容旧内部命名
_is_local_url = is_local_url


def _ocr_url(settings) -> str:
    from .extensions import resolve_ocr_url

    return resolve_ocr_url(settings)


def _ocr_worker_reachable(settings, timeout: float = 0.8) -> bool:
    """本机 OCR Worker 是否已有服务响应（独立 OCR 服务由用户/扩展包自行启动）。"""
    url = _ocr_url(settings).rstrip("/")
    if not url:
        return False
    try:
        from .network import make_local_client

        with make_local_client(timeout=timeout) as client:
            resp = client.get(f"{url}/health")
        return resp.status_code == 200
    except Exception:
        return False


def ocr_worker_installed(settings, probe: bool = True, env=None) -> bool:
    """OCR Worker 是否可用。

    已安装扩展包（``<extensions_dir>/ocr/`` 存在）时以 manifest 为准：
    - external：声明了 config.url 即已安装；
    - local：Worker 脚本存在，且 manifest 解释器（或显式 OCR_WORKER_PYTHON）
      存在；未声明解释器时沿用开发模式判定（后端可导入 paddleocr，冻结核心不可用）。
    未安装扩展包（无 ocr 扩展目录）时保持旧判定：
    1. 显式配置了非本机 URL（外部 / 容器 Worker）→ 视为已安装；
    2. 本机 URL 已有服务响应 /health（独立 OCR 服务）→ 视为已安装，
       不要求后端进程本身安装 paddleocr；
    3. 本机默认部署：Worker 脚本存在，且显式 OCR_WORKER_PYTHON 存在
       或当前后端解释器可导入 paddleocr（开发环境后端与 Worker 共用解释器）。
    """
    from .extensions import (
        extension_metadata,
        read_manifest_state,
        resolve_ocr_worker_python,
        resolve_ocr_worker_script,
    )

    state = read_manifest_state("ocr", env=env, settings=settings)
    if state.exists:
        if not state.valid:
            return False
        manifest = state.manifest
        if manifest["kind"] == "external":
            return bool((manifest.get("config") or {}).get("url"))
        script = resolve_ocr_worker_script(env=env, settings=settings)
        if not script.exists():
            return False
        source_env = os.environ if env is None else env
        explicit_python = str(source_env.get("OCR_WORKER_PYTHON", "") or "").strip()
        manifest_python = (manifest.get("config") or {}).get("ocr_worker_python")
        if explicit_python or manifest_python:
            python = resolve_ocr_worker_python(env=env, settings=settings)
            return bool(python) and Path(python).exists()
        if getattr(sys, "frozen", False):
            return False
        try:
            return importlib.util.find_spec("paddleocr") is not None
        except Exception:
            return False

    if extension_metadata("ocr", settings=settings, env=env).get("uninstalled"):
        # 扩展包被卸载后不回退开发机旧路径（repo 脚本 + conda paddleocr）
        return False

    url = _ocr_url(settings)
    if not url:
        return False
    if not is_local_url(url):
        return True
    if probe and _ocr_worker_reachable(settings):
        return True
    if not ocr_worker_script().exists():
        return False
    explicit_python = str(os.environ.get("OCR_WORKER_PYTHON", "") or "").strip()
    if explicit_python:
        return Path(explicit_python).exists()
    if getattr(sys, "frozen", False):
        return False
    try:
        return importlib.util.find_spec("paddleocr") is not None
    except Exception:
        return False


def probe_ocr_worker(settings, timeout: float = 1.5) -> dict:
    url = _ocr_url(settings).rstrip("/")
    started = time.perf_counter()
    try:
        from .network import make_local_client

        with make_local_client(timeout=timeout) as client:
            resp = client.get(f"{url}/health")
        data = resp.json() if resp.status_code == 200 else {}
        ready = bool(
            isinstance(data, dict)
            and data.get("status") == "ok"
            and data.get("model_ready")
        )
        return {
            "ok": ready,
            "status": "ready" if ready else "stopped",
            "detail": "" if ready else f"Worker 未就绪（HTTP {resp.status_code}）",
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "model_ready": bool(isinstance(data, dict) and data.get("model_ready")),
            "device": str(data.get("device") or "") if isinstance(data, dict) else "",
            "pid": data.get("pid") if isinstance(data, dict) else None,
            "pages_since_start": data.get("pages_since_start") if isinstance(data, dict) else None,
            "max_pages_per_process": (
                data.get("max_pages_per_process") if isinstance(data, dict) else None
            ),
            "idle_seconds": data.get("idle_seconds") if isinstance(data, dict) else None,
            "pipeline_version": (
                data.get("pipeline_version") if isinstance(data, dict) else ""
            )
            or "",
        }
    except Exception as exc:  # noqa: BLE001 - 探活失败转状态
        return {
            "ok": False,
            "status": "stopped",
            "detail": str(exc)[:200],
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "model_ready": False,
        }


def _probe_health(settings) -> dict:
    from .api.health import _check_mysql, _check_opensearch

    return {
        "mysql": _check_mysql(),
        "opensearch": _check_opensearch(1.5),
        "ocr_worker": probe_ocr_worker(settings, 1.5),
    }


def _supervisor_state(capability_id: str) -> dict:
    """后端扩展服务 Supervisor 的运行态（未启用/未启动时返回空 dict）。"""
    try:
        from .extension_supervisor import supervisor_view

        return supervisor_view(capability_id) or {}
    except Exception:
        return {}


def capabilities_snapshot(settings=None, probe: bool = False) -> dict:
    """列出核心与可选扩展状态；probe=True 时才做实时依赖探活。"""
    if settings is None:
        from .config import get_settings

        settings = get_settings()
    kb_enabled = capability_enabled("knowledge_base", settings)
    ocr_enabled = capability_enabled("ocr", settings)
    checks = _probe_health(settings) if probe else {}
    kb_sup = _supervisor_state("knowledge_base")
    ocr_sup = _supervisor_state("ocr")
    kb_sup_state = str(kb_sup.get("state") or "")

    from .extensions import extension_metadata

    kb_meta = extension_metadata("knowledge_base", settings)
    kb_external = bool(kb_meta.get("managed") and kb_meta.get("kind") == "external")
    # 无扩展管理目录时：开发机旧路径保持 installed=True 兼容；已卸载过（标记文件）
    # 或冻结核心（无仓库/本机 OpenSearch 默认环境）判为未安装，提示安装扩展包。
    kb_installed = True
    if kb_meta.get("managed"):
        kb_installed = bool(kb_meta.get("entry_ok"))
    elif kb_meta.get("uninstalled") or getattr(sys, "frozen", False):
        kb_installed = False

    kb: dict = {
        "id": "knowledge_base",
        "name": EXTENSION_SPECS["knowledge_base"]["name"],
        "description": EXTENSION_SPECS["knowledge_base"]["description"],
        "weight": "heavy",
        "installed": kb_installed,
        "enabled": kb_enabled,
        "toggleable": True,
        "requires": ["mysql", "opensearch"],
        "version": kb_meta.get("version"),
        "installed_at": kb_meta.get("installed_at"),
        "source": kb_meta.get("source")
        or (
            "extension"
            if kb_meta.get("managed")
            else ("development" if kb_installed else None)
        ),
        "kind": kb_meta.get("kind") or "legacy",
        "update_available": bool(kb_meta.get("update_available")),
        "available_version": kb_meta.get("available_version"),
        "uninstallable": bool(kb_meta.get("uninstallable")),
    }
    if kb_meta.get("manifest_error"):
        kb["manifest_error"] = kb_meta["manifest_error"]
    if kb_meta.get("entry_detail"):
        kb["entry_detail"] = kb_meta["entry_detail"]
    if not kb_installed:
        if kb_meta.get("managed"):
            problem = (
                kb_meta.get("manifest_error")
                or kb_meta.get("entry_detail")
                or "未安装知识库扩展"
            )
            kb["detail"] = f"{problem}（安装或重新安装知识库扩展后可用）"
        else:
            kb["detail"] = "未安装知识库扩展：请在「设置 → 扩展」安装，或配置外部 OpenSearch 后启用"
        kb["status"] = "not_installed"
    elif not kb_enabled:
        kb["status"] = "disabled"
        kb["detail"] = "已关闭：核心对话 / 文件 / 提示词 / 记忆无需 OpenSearch"
    elif not probe:
        if kb_sup_state == "starting":
            kb["status"] = "starting"
            kb["detail"] = kb_sup.get("detail") or "正在启动 OpenSearch…"
        elif kb_external:
            kb["status"] = "enabled"
            kb["detail"] = "已启用（外部 OpenSearch 服务）"
        else:
            kb["status"] = "enabled"
            kb["detail"] = "已启用"
    else:
        mysql_ok = bool((checks.get("mysql") or {}).get("ok"))
        os_ok = bool((checks.get("opensearch") or {}).get("ok"))
        kb["status"] = "ready" if mysql_ok and os_ok else "degraded"
        kb["detail"] = (
            "OpenSearch 与 MySQL 就绪"
            if kb["status"] == "ready"
            else "MySQL / OpenSearch 未就绪"
        )
        if kb_external and not os_ok:
            err = (checks.get("opensearch") or {}).get("error") or ""
            kb["detail"] = (
                f"外部 OpenSearch 服务不可达：{err}" if err else "外部 OpenSearch 服务不可达"
            )
        if kb["status"] != "ready" and kb_sup_state == "starting":
            kb["status"] = "starting"
            kb["detail"] = kb_sup.get("detail") or "正在启动 OpenSearch（首次约 30–90 秒）…"
        elif (
            kb["status"] != "ready"
            and kb_sup_state in ("unavailable", "error")
            and kb_sup.get("detail")
        ):
            kb["detail"] = kb_sup["detail"]
        kb["checks"] = {
            "mysql": checks.get("mysql"),
            "opensearch": checks.get("opensearch"),
        }
    if kb_sup:
        kb["supervisor"] = kb_sup

    ocr_meta = extension_metadata("ocr", settings)
    ocr_external = bool(ocr_meta.get("managed") and ocr_meta.get("kind") == "external")
    ocr_installed = ocr_worker_installed(settings)
    ocr_url = _ocr_url(settings)
    ocr_source = ocr_meta.get("source")
    if not ocr_source:
        if ocr_meta.get("managed"):
            ocr_source = "external"
        elif not ocr_installed:
            ocr_source = None
        else:
            ocr_source = (
                "external" if ocr_url and not is_local_url(ocr_url) else "development"
            )
    ocr: dict = {
        "id": "ocr",
        "name": EXTENSION_SPECS["ocr"]["name"],
        "description": EXTENSION_SPECS["ocr"]["description"],
        "weight": "heavy",
        "installed": ocr_installed,
        "enabled": ocr_enabled,
        "toggleable": True,
        "requires": ["ocr_worker"],
        "version": ocr_meta.get("version"),
        "installed_at": ocr_meta.get("installed_at"),
        "source": ocr_source,
        "kind": ocr_meta.get("kind") or "legacy",
        "update_available": bool(ocr_meta.get("update_available")),
        "available_version": ocr_meta.get("available_version"),
        "uninstallable": bool(ocr_meta.get("uninstallable")),
    }
    if ocr_meta.get("manifest_error"):
        ocr["manifest_error"] = ocr_meta["manifest_error"]
    if ocr_meta.get("entry_detail"):
        ocr["entry_detail"] = ocr_meta["entry_detail"]
    try:
        from .runtime_config import resolve_ocr_start_mode

        ocr_mode = resolve_ocr_start_mode(settings)
    except Exception:  # noqa: BLE001
        ocr_mode = "on_demand"
    lazy = ocr_mode != "manual"
    ocr_sup_state = str(ocr_sup.get("state") or "")
    if not ocr_installed:
        ocr["status"] = "not_installed"
        if ocr_meta.get("managed"):
            problem = (
                ocr_meta.get("manifest_error")
                or ocr_meta.get("entry_detail")
                or "OCR 扩展入口缺失"
            )
            ocr["detail"] = f"{problem}（请重新安装或卸载 OCR 扩展）"
        else:
            ocr["detail"] = "未检测到本地 OCR Worker / PaddleOCR（轻量环境可安装 OCR 扩展或配置外部 Worker 后启用）"
    elif not ocr_enabled:
        ocr["status"] = "disabled"
        ocr["detail"] = "已关闭：扫描 PDF 只解析原生文本层，不拉起 Worker"
    elif not probe:
        if ocr_sup_state == "starting":
            ocr["status"] = "starting"
            ocr["detail"] = ocr_sup.get("detail") or "OCR Worker 启动中…"
        elif ocr_external:
            ocr["status"] = "enabled"
            ocr["detail"] = "已启用（外部 OCR 服务）"
        else:
            ocr["status"] = "enabled"
            ocr["detail"] = {
                "on_demand": "已启用（首次需要时按需启动并预热）",
                "background": "已启用（应用启动后后台预热）",
                "always_on": "已启用（随应用启动常驻）",
                "manual": "已启用（手动管理 Worker）",
            }.get(ocr_mode, "已启用")
    else:
        worker = checks.get("ocr_worker") or {}
        if worker.get("ok"):
            ocr["status"] = "ready"
            ocr["detail"] = "OCR Worker 已就绪"
        elif ocr_external:
            err = worker.get("detail") or ""
            ocr["status"] = "stopped"
            ocr["detail"] = (
                f"外部 OCR 服务不可达：{err}" if err else "外部 OCR 服务不可达"
            )
        elif ocr_sup_state == "starting":
            ocr["status"] = "starting"
            ocr["detail"] = ocr_sup.get("detail") or "OCR Worker 启动中（首次加载模型约 40–100 秒）…"
        elif ocr_sup_state == "error" and ocr_sup.get("detail"):
            ocr["status"] = "stopped"
            ocr["detail"] = ocr_sup["detail"]
        elif lazy:
            ocr["status"] = "lazy"
            if ocr_mode == "background":
                ocr["detail"] = (
                    ocr_sup.get("detail")
                    or "OCR Worker 未运行，将在应用启动后后台预热（空闲退出后首次解析时按需拉起）"
                )
            else:
                ocr["detail"] = (
                    ocr_sup.get("detail")
                    or "OCR Worker 未常驻，首次解析时自动拉起并预热（冷启动约 40–100 秒）"
                )
        else:
            ocr["status"] = "stopped"
            ocr["detail"] = worker.get("detail") or "OCR Worker 未运行"
        ocr["checks"] = {"ocr_worker": worker}
    if ocr_sup:
        ocr["supervisor"] = ocr_sup

    return {
        "version": 1,
        "core": {
            "id": "agent_core",
            "name": "智能体核心",
            "description": "对话、工具调用、受控执行、提示词、记忆与联网搜索",
            "enabled": True,
            "installed": True,
            "dependencies": ["mysql"],
        },
        "extensions": [kb, ocr],
    }


def require_capability(capability_id: str):
    """FastAPI 路由依赖：能力关闭时返回 409 + X-Zhiwen-Capability 头。"""

    def _dependency() -> None:
        if capability_enabled(capability_id):
            return
        spec = EXTENSION_SPECS.get(capability_id, {})
        name = spec.get("name", capability_id)
        raise HTTPException(
            status_code=409,
            detail=f"{name}扩展未启用，请在「设置 → 扩展」中启用",
            headers={"X-Zhiwen-Capability": capability_id},
        )

    return _dependency

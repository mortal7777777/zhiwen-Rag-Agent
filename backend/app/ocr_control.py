"""OCR Worker 维护控制：实时状态查询 + 手动启动 / 预热（维护自检与 API 共用）。

- 状态来源：capability 开关 + 扩展安装状态 + Supervisor + 本进程托管进程 +
  Worker /health 探活；可区分 disabled / not_installed / lazy / stopped /
  starting / ready / external。
- 手动操作：启动 Worker（spawn_ocr_worker，首次加载模型约 40–100 秒）或
  预热模型（已就绪时 POST /warmup；未运行时启动即加载模型）。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

MODE_LABELS = {
    "on_demand": "按需启动",
    "background": "后台预热",
    "always_on": "常驻",
    "manual": "手动",
}


def _mode_label(mode: str) -> str:
    return MODE_LABELS.get(str(mode or ""), str(mode or ""))


def _probe_health(settings, service=None) -> dict:
    """Worker 健康：测试替身/自定义客户端沿用 available()；真实客户端实时探活。"""
    paddle = getattr(service, "paddle_ocr", None) if service is not None else None
    if paddle is not None and not hasattr(paddle, "_health_data"):
        try:
            available = bool(paddle.available())
        except Exception as exc:  # noqa: BLE001 - 探活失败转状态
            return {
                "ok": False,
                "status": "stopped",
                "detail": str(exc)[:200],
                "model_ready": False,
            }
        return {
            "ok": available,
            "status": "ready" if available else "stopped",
            "detail": "" if available else str(getattr(paddle, "last_error", "") or "连接失败"),
            "model_ready": available,
            "device": str(getattr(paddle, "device", "") or ""),
        }
    from .capabilities import probe_ocr_worker

    return probe_ocr_worker(settings, timeout=1.2)


def ocr_worker_status(settings, service=None) -> dict:
    """聚合 OCR Worker 状态（不拉起进程、不加载模型）。"""
    from .capabilities import capability_enabled, is_local_url, ocr_worker_installed
    from .extensions import resolve_ocr_url
    from .rag.paddle_ocr import owned_ocr_worker
    from .runtime_config import effective_or, resolve_ocr_start_mode

    enabled = bool(capability_enabled("ocr", settings))
    try:
        mode = str(resolve_ocr_start_mode(settings) or "on_demand")
    except Exception:  # noqa: BLE001
        mode = "on_demand"
    try:
        url = str(resolve_ocr_url(settings) or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001
        url = str(
            effective_or(settings, "paddle_ocr_url", "http://127.0.0.1:8090") or ""
        ).strip().rstrip("/")
    local = is_local_url(url)
    try:
        installed = bool(ocr_worker_installed(settings, probe=False))
    except Exception:  # noqa: BLE001 - 安装判定失败按已安装继续探测
        installed = True
    proc = None
    try:
        proc = owned_ocr_worker()
    except Exception:  # noqa: BLE001
        proc = None
    owned = proc is not None
    health: dict = {"ok": False, "status": "stopped", "detail": ""}
    if enabled and url:
        try:
            health = _probe_health(settings, service)
        except Exception as exc:  # noqa: BLE001
            health = {"ok": False, "status": "stopped", "detail": str(exc)[:200]}
    ready = bool(health.get("ok"))
    if not enabled:
        state = "disabled"
    elif not installed and not ready:
        state = "not_installed"
    elif ready:
        state = "ready"
    elif not local:
        state = "external"
    elif owned:
        state = "starting"
    elif mode == "on_demand":
        state = "lazy"
    else:
        state = "stopped"

    paddle = getattr(service, "paddle_ocr", None) if service is not None else None
    device = str(health.get("device") or getattr(paddle, "device", "") or "").strip()
    if not device:
        device = str(effective_or(settings, "paddle_ocr_device", "cpu") or "cpu")
    pid = health.get("pid") if isinstance(health, dict) else None
    if not pid and owned and proc is not None:
        pid = getattr(proc, "pid", None)
    sup: dict = {}
    try:
        from .extension_supervisor import supervisor_view

        sup = supervisor_view("ocr") or {}
    except Exception:  # noqa: BLE001
        sup = {}
    starting = state == "starting"
    can_start = enabled and installed and local and not ready and not owned
    can_warm = (
        enabled
        and installed
        and local
        and state in ("lazy", "stopped", "starting", "ready")
    )
    return {
        "state": state,
        "enabled": enabled,
        "installed": installed,
        "mode": mode,
        "mode_label": _mode_label(mode),
        "url": url,
        "local": local,
        "ready": ready,
        "starting": starting,
        "owned": owned,
        "can_start": can_start,
        "can_warm": can_warm,
        "device": device,
        "pid": pid,
        "pages_since_start": health.get("pages_since_start"),
        "max_pages_per_process": health.get("max_pages_per_process"),
        "idle_seconds": health.get("idle_seconds"),
        "pipeline_version": health.get("pipeline_version") or "",
        "error": str(health.get("detail") or "").strip(),
        "supervisor": sup,
    }


def request_ocr_warmup(settings, base_url: str, timeout: float = 8.0) -> dict:
    """调用 Worker /warmup（显式预热当前实例；已就绪时幂等）。"""
    from .rag.paddle_ocr import shared_ocr_token

    token = shared_ocr_token()
    headers = {"X-OCR-Token": token} if token else {}
    target = str(base_url or "").strip().rstrip("/")
    if not target:
        return {"ok": False, "detail": "未配置 OCR Worker 地址"}
    try:
        from .network import make_local_client

        with make_local_client(timeout=timeout) as client:
            resp = client.post(f"{target}/warmup", headers=headers)
        if resp.status_code != 200:
            return {
                "ok": False,
                "detail": f"Worker 预热失败（HTTP {resp.status_code}）：{resp.text[:160]}",
            }
        data = resp.json() if resp.content else {}
        ok = bool(data.get("ok", True)) and bool(data.get("model_ready", True))
        return {
            "ok": ok,
            "detail": "" if ok else "Worker 尚未就绪",
            "model_ready": bool(data.get("model_ready", True)),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"[:200]}


def control_ocr_worker(settings, action: str = "start", service=None) -> dict:
    """手动启动 / 预热 OCR Worker。

    action:
    - start：未运行则拉起（首次加载模型约 40–100 秒）；已就绪直接复用；
    - warm：已就绪调用 /warmup；未运行则拉起（启动即预热模型）。
    不会在 OCR 扩展未启用/未安装时拉起进程（返回明确错误与提示）。
    """
    action = str(action or "start").strip().lower()
    if action not in ("start", "warm"):
        return {"ok": False, "code": "invalid_action", "detail": "不支持的操作"}
    status = ocr_worker_status(settings, service=service)
    state = status["state"]
    if state == "disabled":
        return {
            "ok": False,
            "code": "ocr_disabled",
            "detail": "OCR 扩展已关闭，请先在「扩展」页启用后再启动/预热",
            "status": status,
        }
    if state == "not_installed":
        return {
            "ok": False,
            "code": "ocr_not_installed",
            "detail": "尚未安装 OCR 扩展，请先在「扩展」页安装（或配置外部 Worker）",
            "status": status,
        }
    if not status["local"]:
        if status["ready"]:
            if action == "warm":
                warm = request_ocr_warmup(settings, status["url"])
                if warm.get("ok"):
                    return {
                        "ok": True,
                        "action": "warmed",
                        "detail": "OCR 模型已预热就绪",
                        "status": ocr_worker_status(settings, service=service),
                    }
                return {
                    "ok": False,
                    "code": "warm_failed",
                    "detail": warm.get("detail") or "预热失败",
                    "status": status,
                }
            return {
                "ok": True,
                "action": "reused",
                "detail": "外部 OCR Worker 已就绪",
                "status": status,
            }
        return {
            "ok": False,
            "code": "external_unreachable",
            "detail": "外部 OCR Worker 不可达，请检查远程服务状态",
            "status": status,
        }
    if status["ready"]:
        if action == "warm":
            warm = request_ocr_warmup(settings, status["url"])
            if warm.get("ok"):
                return {
                    "ok": True,
                    "action": "warmed",
                    "detail": "OCR 模型已预热就绪",
                    "status": ocr_worker_status(settings, service=service),
                }
            return {
                "ok": False,
                "code": "warm_failed",
                "detail": warm.get("detail") or "预热失败",
                "status": status,
            }
        return {
            "ok": True,
            "action": "reused",
            "detail": "OCR Worker 已运行并就绪",
            "status": status,
        }
    if status["owned"] or status["starting"]:
        return {
            "ok": True,
            "action": "starting",
            "detail": "OCR Worker 正在启动并预热模型（首次约 40–100 秒）…",
            "status": status,
        }
    from .rag.paddle_ocr import spawn_ocr_worker

    try:
        proc = spawn_ocr_worker(settings, status["url"] or None)
    except Exception as exc:  # noqa: BLE001 - 缺解释器/脚本等转明确错误
        logger.warning("手动启动 OCR Worker 失败：%s", exc)
        return {
            "ok": False,
            "code": "start_failed",
            "detail": f"启动 OCR Worker 失败：{exc}",
            "status": status,
        }
    new_status = {
        **status,
        "state": "starting",
        "starting": True,
        "owned": True,
        "ready": False,
        "can_start": False,
        "can_warm": True,
        "pid": getattr(proc, "pid", None),
    }
    detail = (
        "已启动 OCR Worker 并开始预热模型（首次约 40–100 秒）…"
        if action == "warm"
        else "已启动 OCR Worker，模型加载中（首次约 40–100 秒）…"
    )
    return {
        "ok": True,
        "action": "started_warming" if action == "warm" else "started",
        "pid": getattr(proc, "pid", None),
        "detail": detail,
        "status": new_status,
    }

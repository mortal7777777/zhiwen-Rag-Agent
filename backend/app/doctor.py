"""运行自检：把分散的健康信号聚合成「检查项 + 修复建议」。

只读、不触发模型加载/重建；网络探活都带短超时（MySQL/OpenSearch 各 ≤3s）。
前端在「设置 → 维护」里展示，也可直接 curl /api/doctor。
"""

from __future__ import annotations

import logging
from datetime import datetime

from .cost import budget_status
from .maintenance import disk_usage, storage_report
from .runtime_config import active_embedding_entry, chat_provider_config, effective_or
from .single_instance import lock_status

logger = logging.getLogger(__name__)

_LEVELS = {"ok": 0, "warn": 1, "error": 2}


def _deps() -> dict:
    from .api.health import _check_mysql, _check_opensearch

    return {"mysql": _check_mysql(), "opensearch": _check_opensearch()}


def _fmt_gb(value: int | float | None) -> str:
    if value is None:
        return "—"
    return f"{value / 1024 / 1024 / 1024:.1f} GB"


def _check_instance_lock(checks: list[dict]) -> None:
    status = lock_status()
    if status.get("held"):
        checks.append(
            {
                "id": "instance_lock",
                "level": "ok",
                "title": "单实例锁",
                "detail": f"已持有 {status.get('path')}（pid={status.get('pid')}）",
                "hint": "",
            }
        )
    else:
        checks.append(
            {
                "id": "instance_lock",
                "level": "warn",
                "title": "单实例锁",
                "detail": "当前进程未持有 META_DIR 独占锁（可能未通过 lifespan 启动）",
                "hint": "确认没有第二个后端进程占用同一 META_DIR；本机开发可忽略。",
            }
        )


def _check_dependencies(checks: list[dict]) -> dict:
    try:
        deps = _deps()
    except Exception as exc:  # noqa: BLE001 - 自检本身不能抛
        deps = {"mysql": {"ok": False, "error": str(exc)}, "opensearch": {"ok": False}}
    for key, label in (("mysql", "MySQL"), ("opensearch", "OpenSearch")):
        item = deps.get(key) or {}
        if item.get("ok"):
            latency = item.get("latency_ms")
            detail = f"连接正常（{latency} ms）" if latency is not None else "连接正常"
            if key == "opensearch" and item.get("status"):
                detail += f"，集群 {item['status']}"
            checks.append(
                {"id": key, "level": "ok", "title": label, "detail": detail, "hint": ""}
            )
        else:
            checks.append(
                {
                    "id": key,
                    "level": "error",
                    "title": label,
                    "detail": str(item.get("error") or "连接失败")[:300],
                    "hint": "检查服务是否启动/端口与连接串是否正确；Docker 部署看容器健康。",
                    "fix": {"id": "recheck", "label": "重新检测"},
                }
            )
    os_status = str((deps.get("opensearch") or {}).get("status") or "").lower()
    if os_status in ("yellow", "red"):
        checks.append(
            {
                "id": "opensearch_cluster",
                "level": "warn",
                "title": "OpenSearch 集群状态",
                "detail": f"集群状态为 {os_status}",
                "hint": "单节点 yellow 常见于副本未分配，可忽略；red 需检查磁盘水位与索引。",
            }
        )
    return deps


def _check_index(service, checks: list[dict]) -> dict:
    status: dict = {}
    health: dict = {}
    if service is None:
        checks.append(
            {
                "id": "index",
                "level": "warn",
                "title": "知识库索引",
                "detail": "RAG 服务未初始化，跳过索引检查",
                "hint": "",
            }
        )
        return health
    try:
        status = service.index_status()
    except Exception as exc:  # noqa: BLE001
        checks.append(
            {
                "id": "index",
                "level": "error",
                "title": "知识库索引",
                "detail": f"读取索引状态失败：{exc}",
                "hint": "确认 OpenSearch 可用与别名 zhiwen_kb_current 存在。",
            }
        )
        return health
    try:
        health = service.index_health()
    except Exception as exc:  # noqa: BLE001
        health = {}
        checks.append(
            {
                "id": "index_health",
                "level": "warn",
                "title": "索引健康",
                "detail": f"读取索引健康失败：{exc}",
                "hint": "",
            }
        )

    physical = status.get("physical_index")
    if not physical:
        checks.append(
            {
                "id": "index",
                "level": "error",
                "title": "知识库索引",
                "detail": status.get("error") or "索引不存在（别名指向为空）",
                "hint": "在「知识库 → 索引健康」重建索引，或 POST /api/index/rebuild。",
                "fix": {"id": "open_kb", "label": "前往知识库重建"},
            }
        )
    elif health.get("rebuild_required"):
        reasons = "；".join(health.get("rebuild_reasons") or []) or "结构/维度/解析器不匹配"
        checks.append(
            {
                "id": "index",
                "level": "error",
                "title": "知识库索引",
                "detail": f"{physical} 需要重建：{reasons}",
                "hint": "POST /api/index/rebuild（需请求头 X-Zhiwen-Rebuild: confirm），期间旧索引继续服务。",
                "fix": {"id": "open_kb", "label": "前往知识库重建"},
            }
        )
    else:
        detail = f"{physical} · {status.get('doc_count')} 块"
        checks.append(
            {"id": "index", "level": "ok", "title": "知识库索引", "detail": detail, "hint": ""}
        )

    stale = int(health.get("added_count") or 0) + int(health.get("changed_count") or 0) + int(
        health.get("missing_count") or 0
    )
    if stale and not health.get("rebuild_required"):
        checks.append(
            {
                "id": "index_stale",
                "level": "warn",
                "title": "索引增量待处理",
                "detail": (
                    f"新增 {health.get('added_count', 0)} / 变化 {health.get('changed_count', 0)} "
                    f"/ 缺失 {health.get('missing_count', 0)} 个文件"
                ),
                "hint": "POST /api/index/refresh 或在知识库页点「刷新索引」应用增量。",
                "fix": {"id": "refresh_index", "label": "应用增量索引"},
            }
        )

    job = health.get("last_job") or {}
    job_status = str(job.get("status") or "")
    if job_status in ("failed", "error", "interrupted"):
        level = "error" if job_status in ("failed", "error") else "warn"
        checks.append(
            {
                "id": "index_job",
                "level": level,
                "title": "最近索引任务",
                "detail": f"{job.get('kind')} {job_status}：{str(job.get('error') or '')[:200]}",
                "hint": "知识库页可对失败/中断任务点重试；持续失败查看 backend 日志。",
                "fix": {"id": "open_logs", "label": "查看日志"},
            }
        )
    return health


def _check_ocr(settings, service, checks: list[dict]) -> None:
    parse_mode = str(effective_or(settings, "pdf_parse_backend", "auto"))
    try:
        from .ocr_control import ocr_worker_status

        status = ocr_worker_status(settings, service=service)
    except Exception as exc:  # noqa: BLE001 - 状态聚合失败不拖垮自检
        status = {
            "state": "unknown",
            "mode_label": "未知",
            "url": "",
            "device": "",
            "error": str(exc)[:200],
        }
    state = str(status.get("state") or "unknown")
    mode_label = str(status.get("mode_label") or status.get("mode") or "")
    url = str(status.get("url") or "")
    device = str(status.get("device") or "")
    fixes: list[dict] = []
    level = "ok"
    hint = ""
    parse_active = parse_mode in ("auto", "paddle")

    if state == "disabled":
        detail = f"OCR 扩展已关闭（启动方式：{mode_label}）；扫描件仅解析原生文本层"
        if parse_active:
            level = "warn"
            hint = "需要扫描件/课件解析时启用 OCR 扩展，然后按需启动或预热 Worker。"
        if status.get("installed"):
            fixes.append({"id": "enable_ocr", "label": "启用 OCR 扩展"})
        else:
            fixes.append({"id": "open_extensions", "label": "前往扩展页"})
        fixes.append({"id": "recheck", "label": "重新检测"})
    elif state == "not_installed":
        detail = "未安装 OCR 扩展（PP-StructureV3 Worker 不可用）"
        if parse_active:
            level = "warn"
            hint = "在「扩展」页安装 OCR 扩展，或配置外部 OCR Worker 地址。"
        fixes.append({"id": "open_extensions", "label": "前往扩展页"})
        fixes.append({"id": "recheck", "label": "重新检测"})
    elif state == "external":
        if status.get("ready"):
            detail = f"外部 OCR Worker 已就绪（{url}）"
            fixes.append({"id": "warm_ocr", "label": "预热模型"})
        else:
            level = "warn" if parse_active else "ok"
            detail = f"外部 OCR Worker 不可达（{url}）"
            hint = "检查远程 OCR 服务地址/令牌或网络连通性。"
        fixes.append({"id": "recheck", "label": "重新检测"})
    elif state == "ready":
        extra_parts = []
        if device:
            extra_parts.append(f"设备 {device}")
        extra_parts.append(f"启动方式：{mode_label}")
        if status.get("pid"):
            extra_parts.append(f"pid {status['pid']}")
        if status.get("pages_since_start") is not None:
            cap = status.get("max_pages_per_process")
            pages = status.get("pages_since_start")
            extra_parts.append(f"已处理 {pages}" + (f"/{cap} 页" if cap else " 页"))
        detail = f"已连接 {url}（{'，'.join(extra_parts)}，模型已就绪）"
        fixes.append({"id": "warm_ocr", "label": "预热模型"})
        fixes.append({"id": "recheck", "label": "重新检测"})
    elif state == "starting":
        detail = "OCR Worker 启动并预热中（首次加载模型约 40–100 秒），完成后自动变为就绪"
        hint = "可稍等片刻（页面会自动刷新状态），或点击「重新检测」。"
        fixes.append({"id": "recheck", "label": "刷新状态"})
    elif state == "lazy":
        detail = f"OCR Worker 未运行（启动方式：{mode_label}，首次复杂解析时自动拉起并预热模型）"
        if parse_active:
            level = "warn"
            hint = "需要立即使用 OCR 时可手动启动或预热（首次加载约 40–100 秒）；按需启动模式下解析时也会自动拉起。"
        fixes.extend(
            [
                {"id": "start_ocr", "label": "启动 Worker"},
                {"id": "warm_ocr", "label": "启动并预热"},
                {"id": "recheck", "label": "重新检测"},
            ]
        )
    elif state == "stopped":
        detail = f"OCR Worker 未运行（启动方式：{mode_label}）"
        if parse_active:
            level = "warn"
            hint = "可手动启动 Worker 或启动并预热模型（首次加载约 40–100 秒）。"
        fixes.extend(
            [
                {"id": "start_ocr", "label": "启动 Worker"},
                {"id": "warm_ocr", "label": "启动并预热"},
                {"id": "recheck", "label": "重新检测"},
            ]
        )
    else:
        level = "warn" if parse_active else "ok"
        detail = f"OCR Worker 状态未知：{status.get('error') or '探测失败'}"
        hint = "点击「重新检测」重试；持续失败查看 backend 日志。"
        fixes.append({"id": "recheck", "label": "重新检测"})

    check = {
        "id": "ocr",
        "level": level,
        "title": "OCR Worker",
        "detail": detail,
        "hint": hint,
        "worker": status,
        "fixes": fixes,
    }
    if fixes:
        check["fix"] = fixes[0]
    checks.append(check)


def _check_models(settings, service, checks: list[dict]) -> None:
    entry = active_embedding_entry(settings)
    provider = str(entry.get("provider") or "local")
    if provider != "local" or service is None:
        checks.append(
            {
                "id": "models",
                "level": "ok",
                "title": "嵌入/重排",
                "detail": (
                    "API 模式（不占用本地 GPU）："
                    f"{entry.get('model') or entry.get('name') or '供应商默认'}"
                ),
                "hint": "",
            }
        )
        return
    try:
        state = service.gpu_models_status()
        checks.append(
            {
                "id": "models",
                "level": "ok",
                "title": "嵌入/重排",
                "detail": (
                    f"本地模型「{entry.get('name') or entry.get('id')}」："
                    f"embedding {'已加载' if state.get('embeddings_loaded') else '未加载'}，"
                    f"reranker {'已加载' if state.get('reranker_loaded') else '未加载'}，"
                    f"活跃 {state.get('active_users', 0)}，空闲 {state.get('idle_seconds', 0)}s"
                ),
                "hint": "",
                "fix": {"id": "warm_models", "label": "预热模型"},
            }
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            {
                "id": "models",
                "level": "warn",
                "title": "嵌入/重排",
                "detail": f"读取模型状态失败：{exc}",
                "hint": "",
            }
        )


def _check_provider(settings, checks: list[dict]) -> None:
    try:
        cfg = chat_provider_config(settings) or {}
    except Exception as exc:  # noqa: BLE001
        cfg = {}
        checks.append(
            {
                "id": "provider",
                "level": "error",
                "title": "对话模型供应商",
                "detail": f"读取配置失败：{exc}",
                "hint": "到「设置 → 模型」检查供应商配置。",
            }
        )
        return
    name = str(cfg.get("name") or cfg.get("id") or "未配置")
    MODEL_SETTINGS_FIX = {
        "id": "open_settings",
        "label": "打开模型设置",
        "tab": "models",
    }
    if not cfg:
        checks.append(
            {
                "id": "provider",
                "level": "error",
                "title": "对话模型供应商",
                "detail": "未找到已启用的对话供应商",
                "hint": "「设置 → 模型」新增供应商并填入 API Key；或设置 DEEPSEEK_API_KEY。",
                "fix": MODEL_SETTINGS_FIX,
            }
        )
    elif not str(cfg.get("api_key") or "").strip():
        checks.append(
            {
                "id": "provider",
                "level": "error",
                "title": "对话模型供应商",
                "detail": f"{name} 缺少 API Key",
                "hint": "「设置 → 模型」补充 Key（保存后立即生效）。",
                "fix": MODEL_SETTINGS_FIX,
            }
        )
    elif not str(cfg.get("model") or "").strip():
        checks.append(
            {
                "id": "provider",
                "level": "warn",
                "title": "对话模型供应商",
                "detail": f"{name} 未指定模型",
                "hint": "在供应商卡片里选择/填写模型名。",
                "fix": MODEL_SETTINGS_FIX,
            }
        )
    else:
        checks.append(
            {
                "id": "provider",
                "level": "ok",
                "title": "对话模型供应商",
                "detail": f"{name} · {cfg.get('model')}",
                "hint": "",
            }
        )


def _check_disk(settings, checks: list[dict]) -> None:
    usage = disk_usage(settings)
    if usage is None:
        checks.append(
            {
                "id": "disk",
                "level": "warn",
                "title": "磁盘空间",
                "detail": "无法读取磁盘使用情况",
                "hint": "",
            }
        )
        return
    percent = float(usage.get("percent") or 0)
    detail = (
        f"已用 {percent}% · 可用 {_fmt_gb(usage.get('free'))} / 总计 {_fmt_gb(usage.get('total'))}"
    )
    if percent >= 95:
        level, hint = "error", "OpenSearch 接近 flood 水位会变只读；先清理 /meta 缓存或归档备份。"
    elif percent >= 85:
        level, hint = "warn", "磁盘余量偏低；在「维护」页查看分类占用并按保留策略清理。"
    else:
        level, hint = "ok", ""
    checks.append({"id": "disk", "level": level, "title": "磁盘空间", "detail": detail, "hint": hint})


def _check_auth(settings, checks: list[dict]) -> None:
    token = str(getattr(settings, "api_token", "") or "").strip()
    expose_docs = bool(getattr(settings, "expose_docs", True))
    if not token:
        checks.append(
            {
                "id": "auth",
                "level": "warn",
                "title": "API 认证",
                "detail": "未设置 ZHIWEN_API_TOKEN：所有 /api/* 请求无认证",
                "hint": (
                    "仅限单用户本机使用。对外/局域网部署请在 .env（本机为 backend/.env.local）"
                    "设置 ZHIWEN_API_TOKEN=<随机串> 后重启后端；前端首次 401 会弹窗输入一次并记住，"
                    "再叠加 prod/TLS。生成随机串：python -c \"import secrets; print(secrets.token_hex(32))\"。"
                ),
            }
        )
    elif expose_docs:
        checks.append(
            {
                "id": "auth",
                "level": "warn",
                "title": "API 认证",
                "detail": "已启用 Token，但 /docs 与 /openapi.json 仍开放",
                "hint": "对外部署设置 EXPOSE_DOCS=0（prod 覆盖层已强制关闭）。",
            }
        )
    else:
        checks.append(
            {
                "id": "auth",
                "level": "ok",
                "title": "API 认证",
                "detail": "已启用 Token，接口文档已关闭",
                "hint": "",
            }
        )


def _check_cost(settings, db, checks: list[dict]) -> None:
    try:
        status = budget_status(settings, db)
    except Exception as exc:  # noqa: BLE001
        checks.append(
            {
                "id": "cost",
                "level": "warn",
                "title": "成本护栏",
                "detail": f"读取预算状态失败：{exc}",
                "hint": "",
            }
        )
        return
    if not status.get("enabled"):
        checks.append(
            {
                "id": "cost",
                "level": "ok",
                "title": "成本护栏",
                "detail": "未启用月度预算（仅用量统计）",
                "hint": "需要预算提醒/拦截时到「设置 → 维护 → 成本护栏」设置。",
            }
        )
        return
    detail = (
        f"本月估算 ¥{status.get('spent_cny', 0)} / 预算 ¥{status.get('budget_cny', 0)}"
        f"（{status.get('month')}，{float(status.get('ratio') or 0) * 100:.0f}%，动作 "
        f"{'拦截' if status.get('action') == 'block' else '仅提醒'}）"
    )
    level = "ok"
    hint = ""
    if status.get("error"):
        level, hint = "warn", status.get("error") or ""
    elif status.get("blocked"):
        level = "error"
        hint = "已暂停新的对话请求；调整预算/动作或关闭护栏后可恢复（设置 → 维护）。"
    elif status.get("level") == "over":
        level = "warn"
        hint = "已达预算但动作为仅提醒；如需硬拦截把动作改为“拦截”。"
    elif status.get("level") == "warn":
        level = "warn"
        hint = "接近预算上限，注意用量或调整预算。"
    fix = None
    if level != "ok":
        fix = {"id": "open_settings", "label": "调整预算护栏", "tab": "maintenance"}
    checks.append(
        {
            "id": "cost",
            "level": level,
            "title": "成本护栏",
            "detail": detail,
            "hint": hint,
            **({"fix": fix} if fix else {}),
        }
    )


def run_doctor(settings, service=None, db=None) -> dict:
    """聚合自检：返回 {status, checks[], summary, storage, version, generated_at}。"""
    checks: list[dict] = []
    _check_instance_lock(checks)
    _check_dependencies(checks)
    health = _check_index(service, checks)
    _check_ocr(settings, service, checks)
    _check_models(settings, service, checks)
    _check_provider(settings, checks)
    _check_disk(settings, checks)
    _check_auth(settings, checks)
    _check_cost(settings, db, checks)

    counts = {"ok": 0, "warn": 0, "error": 0}
    for item in checks:
        counts[item["level"]] = counts.get(item["level"], 0) + 1
    status = "error" if counts["error"] else ("warn" if counts["warn"] else "ok")

    try:
        storage = storage_report(settings)
    except Exception as exc:  # noqa: BLE001 - 存储统计失败不拖垮自检
        storage = {"error": str(exc)}
        logger.warning("自检存储统计失败：%s", exc)

    return {
        "status": status,
        "version": getattr(settings, "version", ""),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "summary": counts,
        "checks": checks,
        "storage": storage,
        "index": {k: health.get(k) for k in ("rebuild_required", "doc_count", "parse_version")} if health else {},
    }

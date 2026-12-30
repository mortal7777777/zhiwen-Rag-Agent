"""运行时设置接口：免重启切换模型/供应商/主题参数。"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..agent.agent import AgentService
from ..config import get_settings
from ..db import get_db
from ..provider_candidates import models_candidates as _models_candidates
from ..rag.service import RAGService
from ..runtime_config import (
    EDITABLE_KEYS,
    READONLY_KEYS,
    active_embedding_entry,
    active_reranker_entry,
    clear_overrides,
    editable_schema,
    effective,
    effective_or,
    embedding_model_entries,
    get_active_provider,
    get_overrides,
    get_providers,
    load_overrides,
    mask_key,
    mask_model_entries,
    reranker_model_entries,
    save_overrides,
)
from .deps import get_agent_service, get_service

router = APIRouter(tags=["settings"])
logger = logging.getLogger(__name__)

# 这些键决定本地嵌入/重排/索引资源，保存后必须全量 refresh；
# 其余键只重置对话模型/查询扩展器，避免每次改阈值都卸载重载本地 BGE。
_RAG_INFRA_KEYS = frozenset(
    {
        "data_dir",
        "embedding_provider",
        "embedding_api_base_url",
        "embedding_api_key",
        "embedding_api_model",
        "embedding_models",
        "active_embedding_model",
        "reranker_provider",
        "reranker_api_base_url",
        "reranker_api_key",
        "reranker_api_model",
        "reranker_models",
        "active_reranker_model",
    }
)


def _needs_full_rag_refresh(updates: dict) -> bool:
    return bool(set(updates or {}) & _RAG_INFRA_KEYS)


@router.get("/settings/schema")
def get_settings_schema() -> dict:
    """可调项元数据（类型/区间/枚举/分组/展示名）。

    单一来源是 runtime_config._SPECS：新增一个可调项只改声明表，前端可据此
    渲染表单与做前端校验（不再需要三处同步）。不含任何敏感值。
    """
    return {"fields": editable_schema()}


@router.get("/settings/provider-presets")
def get_provider_presets() -> dict:
    """内置供应商预设（cc-switch 式"从预设开始"），只含非敏感字段。"""
    from ..provider_presets import PROVIDER_PRESETS

    return {"presets": PROVIDER_PRESETS}


@router.get("/settings/model-candidates")
def model_candidates(kind: str = "embedding") -> dict:
    """本机可发现的本地模型目录（多模型设置页的候选列表）。

    embedding: local_models/ 下的目录（embedding_model_dir 的同级）；
    reranker: reranker_cache_dir 的同级目录。
    """
    settings = get_settings()
    if kind == "reranker":
        root = Path(settings.reranker_cache_dir).expanduser().parent
    else:
        root = Path(settings.embedding_model_dir).expanduser().parent
    candidates: list[str] = []
    if root.exists():
        candidates = sorted(
            p.name
            for p in root.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )
    return {"kind": kind, "root": str(root), "candidates": candidates}


@router.get("/settings")
def get_settings_view(db: Session = Depends(get_db)) -> dict:
    """读取生效配置（API Key 脱敏）+ 供应商清单（cc-switch 式）。"""
    settings = get_settings()
    load_overrides(db)
    editable = {}
    for key in EDITABLE_KEYS:
        value = effective(settings, key)
        if key.endswith("api_key"):
            value = mask_key(value)
        elif key == "providers" and isinstance(value, list):
            # 供应商列表内嵌 api_key：同样脱敏，否则 GET /settings 会把所有
            # 密钥明文返回（前端原样回传时后端按 **** 前缀还原旧值）
            value = [_mask_provider(p) for p in value]
        elif key in ("embedding_models", "reranker_models") and isinstance(value, list):
            value = mask_model_entries(value)
        elif key == "tool_permission_mode":
            from ..permission.capabilities import normalize_permission_mode

            value = normalize_permission_mode(value)
        editable[key] = value
    readonly = {key: str(getattr(settings, key, "")) for key in READONLY_KEYS}
    overrides = get_overrides()
    providers = [_mask_provider(p) for p in get_providers(settings)]
    return {
        "editable": editable,
        "readonly": readonly,
        "providers": providers,
        "active_chat_provider": overrides.get(
            "active_chat_provider",
            (get_active_provider(settings, "chat") or {}).get("id"),
        ),
        "active_vision_provider": overrides.get(
            "active_vision_provider",
            (get_active_provider(settings, "vision") or {}).get("id"),
        ),
        # 多模型：解析后的条目（列表为空时含隐式 legacy 条目），前端以此渲染
        "embedding_models": mask_model_entries(embedding_model_entries(settings)),
        "active_embedding_model": active_embedding_entry(settings).get("id"),
        "reranker_models": mask_model_entries(reranker_model_entries(settings)),
        "active_reranker_model": active_reranker_entry(settings).get("id"),
        "embedding_models_explicit": bool(overrides.get("embedding_models")),
        "reranker_models_explicit": bool(overrides.get("reranker_models")),
        # 权限模式规则概况（聊天页权限 chip tooltip 的「生效规则数」）
        "permission_summary": _permission_summary(settings),
    }


def _permission_summary(settings) -> dict:
    from ..permissions import permission_summary

    try:
        return permission_summary(settings)
    except Exception:  # noqa: BLE001 - 展示数据失败不影响设置读取
        return {}


def _mask_provider(provider: dict) -> dict:
    """返回脱敏后的供应商配置（API Key 只留后 4 位；敏感请求头同规则）。"""
    from ..runtime_config import is_sensitive_header

    out = dict(provider)
    out["api_key"] = mask_key(provider.get("api_key"))
    headers = provider.get("headers")
    if isinstance(headers, dict):
        out["headers"] = {
            name: (mask_key(val) or "" if is_sensitive_header(name) else val)
            for name, val in headers.items()
        }
    return out


class ExportSettingsIn(BaseModel):
    """导出请求体（C3：明文密钥导出必须 POST + 二次确认）。"""

    include_keys: bool = False
    confirm_plaintext_keys: bool = False


def _export_settings_payload(db, include: bool) -> dict:
    load_overrides(db)
    overrides = get_overrides()
    exported: dict = {}
    for key, value in overrides.items():
        if key == "providers" and isinstance(value, list):
            exported[key] = value if include else [_mask_provider(p) for p in value]
        elif key in ("embedding_models", "reranker_models") and isinstance(value, list):
            # 条目内嵌 api_key：默认导出同样脱敏，避免明文密钥落盘
            exported[key] = value if include else mask_model_entries(value)
        elif key.endswith("api_key") and not include:
            exported[key] = mask_key(value)
        else:
            exported[key] = value
    return {
        "version": get_settings().version,
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "include_keys": include,
        "overrides": exported,
    }


@router.get("/settings/export")
def export_settings(
    include_keys: int = 0,
    request: Request = None,
    db: Session = Depends(get_db),
) -> dict:
    """导出运行时设置（脱敏版）。明文导出走 POST + 二次确认（C3）。

    只导出设置页保存过的覆盖项（overrides），不含会话/文档；环境变量默认值
    请另存 `.env`（本接口刻意不读环境变量，避免把部署密钥打进导出文件）。
    """
    from .fs import require_local_or_token

    require_local_or_token(request)
    if include_keys:
        raise HTTPException(
            status_code=400,
            detail="明文密钥导出已禁用 GET：请改用 POST /api/settings/export 并携带 "
            "{include_keys: true, confirm_plaintext_keys: true}（需鉴权与二次确认）",
        )
    return _export_settings_payload(db, include=False)


@router.post("/settings/export")
def export_settings_post(
    payload: ExportSettingsIn,
    request: Request = None,
    db: Session = Depends(get_db),
) -> dict:
    """导出运行时设置（POST：include_keys=true 需二次确认字段）。"""
    from .fs import require_local_or_token

    require_local_or_token(request)
    include = bool(payload.include_keys)
    if include and not payload.confirm_plaintext_keys:
        raise HTTPException(
            status_code=400,
            detail="导出明文密钥需要二次确认（confirm_plaintext_keys=true）",
        )
    return _export_settings_payload(db, include=include)


BYPASS_HOST_WARNING = (
    "Bypass（高级）在 host 模式下等价于本机用户权限：可读写任意文件、访问任意服务，"
    "不只是跳过确认。请确认后再切换（confirm_bypass=true）。"
)


def _bypass_needs_confirm(settings, raw_mode, payload: dict | None) -> bool:
    """C4：host 模式下切到 bypass 需要显式强警告确认。"""
    from ..permission.capabilities import (
        MODE_ALIASES,
        execution_env,
        normalize_permission_mode,
    )

    if raw_mode is None:
        return False
    key = str(raw_mode).strip().lower()
    if key not in MODE_ALIASES:
        return False
    if normalize_permission_mode(key) != "bypass":
        return False
    if execution_env(settings) != "host":
        return False
    try:
        if normalize_permission_mode(
            effective(settings, "tool_permission_mode")
        ) == "bypass":
            return False  # 已在 bypass：普通保存不重复弹强警告
    except Exception:  # noqa: BLE001
        pass
    return not bool((payload or {}).get("confirm_bypass"))


_HOST_SENSITIVE_SETTING_KEYS = frozenset(
    {
        "data_dir",
        "tool_workspace",
        "project_memory_file",
        "verify_command",
        "command_allowlist",
        "tool_permission_mode",
        "skill_sandbox_enabled",
        "credential_store_mode",
    }
)


def _search_status_payload(provider: str, base_url: str) -> dict:
    """SearXNG 实例/容器状态（非 searxng 供应商直接返回 not_searxng，不探测）。

    恒不抛错：探测异常折算为 reason=probe_error，不能拖垮设置保存/查询。
    """
    base = str(base_url or "")
    if provider != "searxng":
        return {
            "provider": provider,
            "base_url": base,
            "reachable": False,
            "can_start": False,
            "reason": "not_searxng",
            "hint": "当前搜索供应商不是 SearXNG，无需本地实例",
            "error": "",
            "docker": {"installed": False, "engine_running": False, "error": ""},
            "container": None,
        }
    from ..searxng_control import status as searxng_status

    try:
        return {"provider": provider, **searxng_status(base)}
    except Exception as exc:  # noqa: BLE001 - 状态探测失败不影响设置读写
        return {
            "provider": provider,
            "base_url": base,
            "reachable": False,
            "can_start": False,
            "reason": "probe_error",
            "hint": "探测 SearXNG 状态失败",
            "error": str(exc)[:200],
            "docker": {"installed": False, "engine_running": False, "error": ""},
            "container": None,
        }


@router.put("/settings")
def update_settings(
    payload: dict,
    request: Request = None,
    db: Session = Depends(get_db),
    agent: AgentService = Depends(get_agent_service),
    service: RAGService = Depends(get_service),
) -> dict:
    """保存设置并立即生效（清空模型缓存，下次请求用新配置）。"""
    updates = payload.get("updates") if isinstance(payload, dict) else None
    if not isinstance(updates, dict):
        updates = {}
    if set(updates) & _HOST_SENSITIVE_SETTING_KEYS:
        from .fs import require_local_or_token

        require_local_or_token(request)
    settings = get_settings()
    if _bypass_needs_confirm(settings, updates.get("tool_permission_mode"), payload):
        raise HTTPException(status_code=409, detail=BYPASS_HOST_WARNING)
    prev_provider = str(effective(settings, "web_search_provider") or "duckduckgo")
    prev_searxng_url = str(effective(settings, "searxng_base_url") or "")
    merged = save_overrides(db, updates, settings=settings)
    # Docker 沙箱配置变更（镜像/只读/网络/代理/容器模式/执行环境）：停掉已开的持久容器，
    # 下次命令按新配置重建；切回 host 时也立即回收。
    if any(
        key in updates
        for key in (
            "command_sandbox",
            "sandbox_container_mode",
            "sandbox_image",
            "sandbox_workspace_readonly",
            "sandbox_network",
            "sandbox_egress_proxy",
        )
    ):
        try:
            from ..tools_extra import docker_sandbox

            docker_sandbox.stop_all()
        except Exception as exc:  # noqa: BLE001 - 回收失败不影响设置保存
            logger.warning("停止持久沙箱容器失败：%s", exc)
    agent.refresh()
    if _needs_full_rag_refresh(updates):
        service.refresh()
    else:
        service.refresh_chat_only()
    # 切换 embedding 模型时返回切换结果：就绪=秒切；未就绪=提示后台构建
    embedding_switch = None
    if "active_embedding_model" in updates or "embedding_models" in updates:
        try:
            embedding_switch = service.embedding_switch_status()
        except Exception as exc:  # noqa: BLE001 - 状态探测失败不影响保存
            embedding_switch = {"status": "unknown", "error": str(exc)[:200]}
    # 响应脱敏:providers 里的 api_key 只留后 4 位(与 GET 一致),
    # 避免保存设置后响应把完整密钥明文带回浏览器/日志
    masked = dict(merged)
    if isinstance(masked.get("providers"), list):
        masked["providers"] = [_mask_provider(p) for p in masked["providers"]]
    for key in list(masked):
        if key.endswith("api_key"):
            masked[key] = mask_key(masked[key])
        elif key in ("embedding_models", "reranker_models") and isinstance(
            masked[key], list
        ):
            masked[key] = mask_model_entries(masked[key])
    # 切到 SearXNG（或改了实例地址）时返回实例/容器状态：前端据此提示
    # 「启动 / 稍后 / 改用 DuckDuckGo」。其余保存不探测，避免每次存设置都跑 Docker。
    search_status = None
    new_provider = str(effective(settings, "web_search_provider") or "duckduckgo")
    new_searxng_url = str(effective(settings, "searxng_base_url") or "")
    if new_provider == "searxng" and (
        prev_provider != "searxng" or prev_searxng_url != new_searxng_url
    ):
        search_status = _search_status_payload(new_provider, new_searxng_url)
    return {
        "ok": True,
        "overrides": masked,
        "embedding_switch": embedding_switch,
        "search_status": search_status,
    }




@router.post("/settings/import")
def import_settings(
    payload: dict,
    request: Request = None,
    db: Session = Depends(get_db),
    agent: AgentService = Depends(get_agent_service),
    service: RAGService = Depends(get_service),
) -> dict:
    """导入设置导出文件和/或覆盖项：只应用 EDITABLE_KEYS 内的键。

    接受 `{"overrides": {...}}`（/settings/export 的完整导出文件）或直接键值对。
    含本机敏感键（工作目录/白名单/沙箱等）时要求本机或 API Token。
    """
    raw = payload if isinstance(payload, dict) else {}
    source = raw.get("overrides") if isinstance(raw.get("overrides"), dict) else raw
    keys = [k for k in source if k in EDITABLE_KEYS]
    skipped = sorted(k for k in source if k not in EDITABLE_KEYS and k not in ("version", "exported_at", "include_keys"))
    if not keys:
        raise HTTPException(status_code=400, detail="没有可导入的设置项")
    if set(keys) & _HOST_SENSITIVE_SETTING_KEYS:
        from .fs import require_local_or_token

        require_local_or_token(request)
    updates = {k: source[k] for k in keys}
    if _bypass_needs_confirm(get_settings(), updates.get("tool_permission_mode"), raw):
        raise HTTPException(status_code=409, detail=BYPASS_HOST_WARNING)
    merged = save_overrides(db, updates, settings=get_settings())
    agent.refresh()
    if _needs_full_rag_refresh(updates):
        service.refresh()
    else:
        service.refresh_chat_only()
    return {
        "ok": True,
        "applied": sorted(k for k in keys if k in merged),
        "skipped": skipped,
    }


@router.post("/settings/reset")
def reset_settings(
    payload: dict | None = None,
    request: Request = None,
    db: Session = Depends(get_db),
    agent: AgentService = Depends(get_agent_service),
    service: RAGService = Depends(get_service),
) -> dict:
    """恢复默认设置：清除设置页保存的覆盖项（可选 keys；默认清空全部）。

    只清 DB 覆盖值，环境变量/.env 不受影响；含供应商密钥的覆盖也会被清除。
    """
    keys = payload.get("keys") if isinstance(payload, dict) else None
    if keys is not None and not isinstance(keys, list):
        raise HTTPException(status_code=422, detail="keys 必须是数组")
    result = clear_overrides(
        db,
        keys=[str(k) for k in keys] if keys is not None else None,
        settings=get_settings(),
    )
    agent.refresh()
    service.refresh()
    return {
        "ok": True,
        "cleared": result["cleared"],
        "remaining": sorted(result["overrides"]),
    }


@router.get("/settings/models")
def list_chat_models() -> dict:
    """拉取当前激活对话供应商支持的模型列表（候选端点按序尝试）。

    全部远端候选不可用（如 DeepSeek /anthropic 未实现模型列表且根端点
    也不可达）时，回退到供应商配置里保存的模型名，不把裸 404 甩给前端。
    """
    from ..network import make_httpx_client
    from ..runtime_config import chat_provider_config, provider_api_format

    cfg = chat_provider_config(get_settings()) or {}
    if not cfg.get("api_key"):
        return {"ok": False, "models": [], "error": "未配置对话模型 API Key"}
    last_error = ""
    with make_httpx_client(timeout=15) as client:
        for url, headers in _models_candidates(cfg):
            try:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                models = [
                    {"id": m.get("id") or m.get("name") or ""}
                    for m in (data.get("data") or [])
                    if isinstance(m, dict) and (m.get("id") or m.get("name"))
                ]
                if models:
                    return {"ok": True, "models": models}
                last_error = f"{url} 未返回模型"
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                last_error = f"HTTP {status}" if status else str(exc)[:120]
                continue
    fallback = [{"id": m} for m in (cfg.get("models") or []) if m]
    if fallback:
        return {
            "ok": True,
            "models": fallback,
            "note": f"未拉到在线模型列表（{last_error}），已返回配置中保存的模型名",
        }
    if provider_api_format(cfg) == "anthropic":
        return {
            "ok": False,
            "models": [],
            "error": "该供应商未提供模型列表接口，请手动填写模型名",
        }
    return {"ok": False, "models": [], "error": last_error}


@router.post("/settings/providers/test")
def test_provider_connection(payload: dict) -> dict:
    """测试单个供应商（支持未保存草稿；恒 HTTP 200，由 ok 判别成败）。

    payload = 完整供应商 cfg；api_key 为 `****` 掩码时，仅当 id 与 base_url
    主机都能对上已存记录才还原（见 provider_probe.restore_masked_key）。
    """
    from ..provider_probe import probe_provider

    cfg = payload if isinstance(payload, dict) else {}
    return probe_provider(cfg, get_providers(get_settings()))


@router.post("/settings/providers/models")
def list_provider_models(payload: dict) -> dict:
    """按指定供应商配置拉模型列表（修复"永远拉激活供应商"的既有 bug）。"""
    from ..provider_probe import probe_models, restore_masked_key

    cfg = payload if isinstance(payload, dict) else {}
    fixed, err = restore_masked_key(cfg, get_providers(get_settings()))
    if err:
        return {"ok": False, "models": [], "error": err}
    if not fixed.get("api_key"):
        return {"ok": False, "models": [], "error": "未配置 API Key"}
    return probe_models(fixed)


@router.post("/settings/providers/speedtest")
def speedtest_providers() -> dict:
    """对全部已启用 chat 供应商并发测延迟（输入是服务端已存配置，Key 不过浏览器）。"""
    from ..provider_probe import speedtest

    return {"ok": True, "results": speedtest(get_providers(get_settings()))}


@router.post("/settings/search/test")
def test_web_search(payload: dict | None = None, db: Session = Depends(get_db)) -> dict:
    """按当前生效配置执行一次联网搜索，检查 Key/代理/实例地址是否可用。

    不写会话、不调用生成模型；恒 HTTP 200，由返回的 ok/error 判别成败。
    """
    load_overrides(db)
    settings = get_settings()
    provider = str(effective(settings, "web_search_provider") or "duckduckgo")
    query = str((payload or {}).get("query") or "OpenAI").strip()[:100] or "OpenAI"
    if provider == "off":
        return {
            "ok": False,
            "provider": provider,
            "query": query,
            "elapsed_ms": 0,
            "count": 0,
            "summary": "联网搜索已关闭",
            "error": "联网搜索已关闭（设置 → 检索 → 搜索供应商）",
            "results": [],
        }
    from ..agent.tools.web_search import execute_web_search

    started = time.perf_counter()
    result = execute_web_search(
        query,
        provider,
        str(effective(settings, "tavily_api_key") or ""),
        int(effective(settings, "web_search_max_results") or 6),
        str(effective(settings, "searxng_base_url") or ""),
        str(effective(settings, "searxng_engines") or ""),
        exa_api_key=str(effective(settings, "exa_api_key") or ""),
        provider_chain=str(effective(settings, "web_search_provider_chain") or ""),
        language=str(effective(settings, "web_search_language") or "auto"),
        snippet_budget=int(effective(settings, "web_search_snippet_budget") or 2200),
        max_per_domain=int(effective(settings, "web_search_max_per_domain") or 2),
        domain_rules=str(effective(settings, "web_search_domain_rules") or ""),
    )
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    results = result.get("results") or []
    return {
        "ok": not result.get("error"),
        "provider": provider,
        "provider_requested": result.get("provider_requested") or provider,
        "provider_used": result.get("provider_used") or "",
        "attempts": result.get("attempts") or [],
        "query": query,
        "elapsed_ms": elapsed_ms,
        "count": len(results),
        "summary": result.get("summary") or "",
        "error": result.get("error") or "",
        "error_hint": result.get("error_hint") or "",
        "results": [
            {
                "title": item.get("title") or "",
                "url": item.get("url") or "",
                "snippet": (item.get("snippet") or "")[:200],
                "credibility": item.get("credibility") or "",
                "credibility_reason": item.get("credibility_reason") or "",
                "domain": item.get("domain") or "",
                "published_at": item.get("published_at") or "",
                "freshness": item.get("freshness") or "",
                "corroborated": bool(item.get("corroborated")),
                "verification_note": item.get("verification_note") or "",
            }
            for item in results[:3]
        ],
    }


@router.get("/settings/search/status")
def get_search_status(db: Session = Depends(get_db)) -> dict:
    """SearXNG 可达性与本地容器状态 + 保存的搜索降级链/各源配置健康摘要。

    非 searxng 供应商直接返回 reason=not_searxng，不跑 Docker 探测。
    """
    load_overrides(db)
    settings = get_settings()
    provider = str(effective(settings, "web_search_provider") or "duckduckgo")
    base_url = str(effective(settings, "searxng_base_url") or "")
    payload = _search_status_payload(provider, base_url)
    try:
        from ..agent.tools.web_search import parse_provider_chain

        chain = parse_provider_chain(
            str(effective(settings, "web_search_provider_chain") or ""), provider
        )
        providers: dict[str, dict] = {}
        for name in chain:
            if name == "searxng":
                providers[name] = {
                    "available": bool(base_url),
                    "note": "点「测试连接」或「刷新」查看实例可达性",
                }
            elif name == "tavily":
                configured = bool(effective(settings, "tavily_api_key"))
                providers[name] = {
                    "available": configured,
                    "note": "已配置 Key" if configured else "未配置 TAVILY_API_KEY",
                }
            elif name == "exa":
                configured = bool(effective(settings, "exa_api_key"))
                providers[name] = {
                    "available": True,
                    "note": "已配置 API Key" if configured else "公共端点免 Key（免费配额）",
                }
            else:
                providers[name] = {"available": True, "note": "免配置"}
        payload["chain"] = chain
        payload["providers"] = providers
    except Exception as exc:  # noqa: BLE001 - 健康摘要失败不影响主状态
        payload["chain"] = [provider]
        payload["providers"] = {}
        payload["chain_error"] = str(exc)[:120]
    return payload


@router.post("/settings/search/searxng/start")
def start_searxng(request: Request = None, db: Session = Depends(get_db)) -> dict:
    """启动（必要时按固定模板创建）本地 SearXNG 容器，等实例可达后返回状态。

    高敏本机动作（会拉起 Docker Desktop / 拉取镜像），未配置 API Token 时
    仅允许本机调用；只操作名称/镜像含 searxng 的容器，不接受任何参数。
    恒 HTTP 200，由返回的 ok/error 判别成败（前端直接展示提示）。
    """
    from .fs import require_local_or_token

    require_local_or_token(request)
    load_overrides(db)
    settings = get_settings()
    base_url = str(effective(settings, "searxng_base_url") or "")
    from ..searxng_control import start as start_container

    try:
        result = start_container(base_url)
    except Exception as exc:  # noqa: BLE001 - 恒 200 由 ok 判别，便于前端展示原因
        result = {
            "ok": False,
            "action": "failed",
            "reason": "probe_error",
            "base_url": base_url,
            "hint": "",
            "error": str(exc)[:200],
        }
    return {"provider": "searxng", **result}


@router.get("/settings/providers/export")
def export_providers(
    include_keys: int = 0,
    request: Request = None,
) -> dict:
    """导出供应商配置（脱敏版）。明文导出走 POST + 二次确认（C3）。"""
    from .fs import require_local_or_token

    require_local_or_token(request)
    if include_keys:
        raise HTTPException(
            status_code=400,
            detail="明文密钥导出已禁用 GET：请改用 POST /api/settings/providers/export 并携带 "
            "{include_keys: true, confirm_plaintext_keys: true}（需鉴权与二次确认）",
        )
    from ..provider_io import export_payload

    return export_payload(False)


@router.post("/settings/providers/export")
def export_providers_post(
    payload: ExportSettingsIn,
    request: Request = None,
) -> dict:
    """导出供应商配置（POST：include_keys=true 需二次确认字段）。"""
    from .fs import require_local_or_token

    require_local_or_token(request)
    include = bool(payload.include_keys)
    if include and not payload.confirm_plaintext_keys:
        raise HTTPException(
            status_code=400,
            detail="导出明文密钥需要二次确认（confirm_plaintext_keys=true）",
        )
    from ..provider_io import export_payload

    return export_payload(include)


@router.post("/settings/providers/import")
def import_providers(
    payload: dict,
    db: Session = Depends(get_db),
    agent: AgentService = Depends(get_agent_service),
    service: RAGService = Depends(get_service),
) -> dict:
    """导入供应商配置（同 id 覆盖、空/掩码 Key 保留旧值、新 id 掩码 Key 拒收）。"""
    from ..provider_io import import_providers as run_import

    result = run_import(payload, db=db, settings=get_settings())
    if result.get("ok"):
        agent.refresh()
        service.refresh()
    return result


@router.post("/settings/switch-chat-provider")
def switch_chat_provider(
    payload: dict,
    db: Session = Depends(get_db),
    agent: AgentService = Depends(get_agent_service),
    service: RAGService = Depends(get_service),
) -> dict:
    """快捷切换激活对话供应商（聊天页头部下拉）。

    与 PUT /settings 的区别：只清对话缓存（refresh_chat_only），不触发
    RAGService 的嵌入/重排重载——本地 BGE 重新加载体感数秒，快捷切换要高频用。
    """
    provider_id = str((payload or {}).get("provider_id") or "").strip()
    if not provider_id:
        raise HTTPException(status_code=422, detail="缺少 provider_id")
    target = next(
        (
            p
            for p in get_providers(get_settings())
            if p.get("id") == provider_id and p.get("type") == "chat"
        ),
        None,
    )
    if target is None:
        raise HTTPException(status_code=404, detail="供应商不存在")
    if not target.get("enabled", True):
        raise HTTPException(status_code=409, detail="供应商未启用，请先在设置中开启")
    merged = save_overrides(
        db, {"active_chat_provider": provider_id}, settings=get_settings()
    )
    agent.refresh_chat_only()
    service.refresh_chat_only()
    return {
        "ok": True,
        "active_chat_provider": merged.get("active_chat_provider"),
        "model": target.get("model") or "",
    }


@router.post("/settings/tool-permission-mode")
def switch_tool_permission_mode(
    payload: dict,
    db: Session = Depends(get_db),
) -> dict:
    """聊天页快捷切换权限模式（manual / auto / readonly / bypass）。

    兼容旧值 ask→manual、acceptedits→auto、allow→bypass；C4：host 下切到 bypass
    必须携带 confirm_bypass=true（强警告确认），否则 409。
    只写覆盖值：权限模式在 tools 节点按请求读取（effective_or），
    不涉及模型/RAG 缓存，无需 refresh。
    """
    from ..permission.capabilities import MODE_ALIASES, normalize_permission_mode

    raw = str((payload or {}).get("mode") or "").strip().lower()
    if raw not in MODE_ALIASES:
        raise HTTPException(status_code=422, detail="无效的权限模式")
    mode = normalize_permission_mode(raw)
    if _bypass_needs_confirm(get_settings(), mode, payload):
        raise HTTPException(status_code=409, detail=BYPASS_HOST_WARNING)
    merged = save_overrides(
        db, {"tool_permission_mode": mode}, settings=get_settings()
    )
    from ..permissions import permission_summary

    return {
        "ok": True,
        "tool_permission_mode": normalize_permission_mode(
            merged.get("tool_permission_mode") or mode
        ),
        "permission_summary": permission_summary(get_settings()),
    }


def _permission_workspace(settings, payload: dict | None = None):
    """规则管理用的工作区（未显式指定时取当前生效工作区）。"""
    from ..permission.paths import resolve_workspace

    raw = str((payload or {}).get("workspace") or "").strip()
    if raw:
        from ..permission.paths import real_path

        return real_path(raw)
    try:
        return resolve_workspace(settings, None)
    except Exception:  # noqa: BLE001
        return None


@router.get("/settings/permission-rules")
def list_permission_rules(
    conversation_id: int | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """权限规则清单 + 旧 command_allowlist 迁移预览（/permissions 与设置页用）。"""
    from ..permission.rules import (
        list_rules,
        preview_legacy_allowlist,
    )
    from ..permissions import permission_summary

    settings = get_settings()
    load_overrides(db)
    workspace = _permission_workspace(settings)
    return {
        "rules": list_rules(settings, workspace=workspace, conversation_id=conversation_id),
        "legacy_allowlist": preview_legacy_allowlist(settings),
        "summary": permission_summary(settings),
    }


@router.post("/settings/permission-rules")
def create_permission_rule(
    payload: dict,
    db: Session = Depends(get_db),
) -> dict:
    """新增规则（user/workspace/session 作用域；allow 规则受结构/控制面约束）。"""
    from ..permission.rules import add_rule

    settings = get_settings()
    load_overrides(db)
    data = payload if isinstance(payload, dict) else {}
    workspace = _permission_workspace(settings, data)
    try:
        rule = add_rule(
            db,
            effect=str(data.get("effect") or ""),
            matcher=data.get("matcher") if isinstance(data.get("matcher"), dict) else None,
            tool=str(data.get("tool") or ""),
            scope=str(data.get("scope") or "user"),
            scope_key=str(data.get("scope_key") or ""),
            settings=settings,
            workspace=workspace,
            conversation_id=data.get("conversation_id"),
            created_by=str(data.get("created_by") or "user"),
            ttl_days=data.get("ttl_days"),
            expires_at=data.get("expires_at"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "rule": rule}


@router.delete("/settings/permission-rules/{rule_id}")
def delete_permission_rule(
    rule_id: str,
    conversation_id: int | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """删除/撤销一条规则。"""
    from ..permission.rules import remove_rule

    removed = remove_rule(db, rule_id, conversation_id=conversation_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    return {"ok": True, "removed": removed}


@router.post("/settings/permission-rules/revoke-command")
def revoke_command_rule(
    payload: dict,
    db: Session = Depends(get_db),
) -> dict:
    """撤销审批卡刚「记住」的命令规则（按命令规范化结构 + 作用域反查最新一条）。"""
    from ..permission import rules as permission_rules

    data = payload if isinstance(payload, dict) else {}
    command = str(data.get("command") or "").strip()
    scope = str(data.get("scope") or "session").strip().lower()
    conversation_id = data.get("conversation_id")
    if not command:
        raise HTTPException(status_code=422, detail="缺少 command")
    struct = permission_rules.normalize_command(command)
    if not struct:
        raise HTTPException(status_code=422, detail="命令无法解析")
    settings = get_settings()
    workspace = _permission_workspace(settings)
    candidates = []
    for rule in permission_rules.list_rules(
        settings,
        workspace=workspace,
        conversation_id=conversation_id,
        include_expired=True,
    ):
        if str(rule.get("scope") or "user") != scope:
            continue
        m = rule.get("matcher") or {}
        if m.get("kind") != "command":
            continue
        if m.get("program") == struct["program"] and list(
            m.get("args_prefix") or []
        ) == struct["args"]:
            candidates.append(rule)
    if not candidates:
        raise HTTPException(status_code=404, detail="未找到对应规则")
    candidates.sort(key=lambda r: str(r.get("created_at") or ""))
    removed = permission_rules.remove_rule(
        db, str(candidates[-1].get("id") or ""), conversation_id=conversation_id
    )
    if removed is None:
        raise HTTPException(status_code=404, detail="未找到对应规则")
    return {"ok": True, "removed": removed}


@router.post("/settings/permission-rules/import-allowlist")
def import_permission_allowlist(
    db: Session = Depends(get_db),
) -> dict:
    """把旧 command_allowlist 的合法条目迁成持久用户规则（跳过不安全/宽泛条目并回报）。"""
    from ..permission.rules import migrate_legacy_allowlist

    settings = get_settings()
    load_overrides(db)
    workspace = _permission_workspace(settings)
    result = migrate_legacy_allowlist(db, settings, workspace=workspace)
    return {"ok": True, **result}


@router.get("/settings/permission-audit")
def list_permission_audit(
    limit: int = 50,
    decision: str = "",
    tool: str = "",
    policy_source: str = "",
    conversation_id: int | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """最近权限决定审计（meta_dir/audit/*.jsonl，最新在前；支持过滤）。"""
    from ..permission.audit import recent_decisions

    settings = get_settings()
    decisions = recent_decisions(
        settings,
        limit=limit,
        decision=decision,
        tool=tool,
        policy_source=policy_source,
        conversation_id=conversation_id,
    )
    return {"decisions": decisions, "count": len(decisions)}


@router.get("/settings/secret-store")
def get_secret_store_status(db: Session = Depends(get_db)) -> dict:
    """密钥 OS 凭据库状态（不含密钥值）：后端可用性、模式、明文/引用计数。"""
    from .. import secret_store

    settings = get_settings()
    load_overrides(db)
    return secret_store.store_status(db, settings)


@router.post("/settings/secret-store/migrate")
def migrate_secret_store(request: Request = None, db: Session = Depends(get_db)) -> dict:
    """把数据库里的明文密钥迁移到 OS 凭据库（Windows DPAPI / 可选 keyring）。"""
    from .fs import require_local_or_token
    from .. import secret_store

    require_local_or_token(request)
    settings = get_settings()
    load_overrides(db)
    if not secret_store.backend_available():
        raise HTTPException(
            status_code=409,
            detail="当前平台没有可用的 OS 凭据库（Windows DPAPI 或已安装的 keyring）",
        )
    before = secret_store.store_status(db, settings)
    save_overrides(db, {"credential_store_mode": "os"}, settings=settings)
    secret_store.migrate_mcp_to_os(db)
    load_overrides(db)
    after = secret_store.store_status(db, settings)
    return {
        "ok": True,
        "migrated": {
            "overrides": before["plaintext"]["overrides"],
            "mcp_servers": before["plaintext"]["mcp_servers"],
        },
        "status": after,
    }


@router.post("/settings/secret-store/revert")
def revert_secret_store(request: Request = None, db: Session = Depends(get_db)) -> dict:
    """切回数据库明文存储（把引用解回明文写回 DB 并清空凭据库密文）。"""
    from .fs import require_local_or_token
    from .. import secret_store

    require_local_or_token(request)
    settings = get_settings()
    load_overrides(db)
    save_overrides(db, {"credential_store_mode": "db"}, settings=settings)
    load_overrides(db)
    return {"ok": True, "status": secret_store.store_status(db, settings)}


@router.post("/settings/command-allowlist/remove")
def remove_command_allowlist(
    payload: dict,
    db: Session = Depends(get_db),
) -> dict:
    """撤销「批准并永久记住」写入的命令白名单条目（撤销 toast 用）。"""
    command = str((payload or {}).get("command") or "").strip()
    if not command:
        raise HTTPException(status_code=422, detail="缺少 command")
    load_overrides(db)
    settings = get_settings()
    current = str(effective_or(settings, "command_allowlist", "") or "")
    prefixes = [p.strip() for p in current.split(",") if p.strip()]
    removed = command in prefixes
    remaining = [p for p in prefixes if p != command]
    save_overrides(
        db, {"command_allowlist": ", ".join(remaining)}, settings=settings
    )
    return {
        "ok": True,
        "removed": removed,
        "command": command,
        "command_allowlist": ", ".join(remaining),
    }


@router.post("/settings/chat-provider-thinking")
def switch_chat_provider_thinking(
    payload: dict,
    db: Session = Depends(get_db),
    agent: AgentService = Depends(get_agent_service),
    service: RAGService = Depends(get_service),
) -> dict:
    """聊天页快捷切换当前对话供应商的思考开关/强度（对后续消息生效）。"""
    payload = payload or {}
    has_enabled = "thinking_enabled" in payload
    effort = payload.get("thinking_effort")
    if effort is not None:
        effort = str(effort).strip().lower()
        if effort not in ("low", "medium", "high", "max"):
            raise HTTPException(status_code=422, detail="无效的思考强度")
    if not has_enabled and effort is None:
        raise HTTPException(
            status_code=422, detail="缺少 thinking_enabled 或 thinking_effort"
        )

    settings = get_settings()
    active_id = get_overrides().get("active_chat_provider") or (
        get_active_provider(settings, "chat") or {}
    ).get("id")
    providers = [dict(p) for p in get_providers(settings)]
    target = next(
        (
            p
            for p in providers
            if p.get("id") == active_id and p.get("type") == "chat"
        ),
        None,
    )
    if target is None:
        raise HTTPException(status_code=404, detail="当前对话供应商不存在")

    if effort is not None:
        # 选具体强度意味着开启思考（关闭走 thinking_enabled=false）
        target["thinking_effort"] = effort
        target["thinking_enabled"] = True
    if has_enabled:
        target["thinking_enabled"] = bool(payload.get("thinking_enabled"))

    save_overrides(db, {"providers": providers}, settings=settings)
    agent.refresh_chat_only()
    service.refresh_chat_only()
    return {
        "ok": True,
        "provider_id": active_id,
        "thinking_enabled": bool(target.get("thinking_enabled", True)),
        "thinking_effort": target.get("thinking_effort") or "high",
    }

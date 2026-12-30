"""FastAPI 应用入口。

启动方式（在 backend 目录下）：
    python -m uvicorn app.main:app --reload --port 8000
或直接运行：
    python run.py
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api.agent import router as agent_router
from .api.agent_types import router as agent_types_router
from .api.advanced import router as advanced_router
from .api.capabilities import router as capabilities_router
from .api.chat import router as chat_router
from .api.cognition import router as cognition_router
from .api.conversations import router as conversations_router
from .api.documents import router as documents_router
from .api.extensions import router as extensions_router
from .api.fs import router as fs_router
from .api.learning import router as learning_router
from .api.health import router as health_router
from .api.memories import router as memories_router
from .api.notes import router as notes_router
from .api.ops import router as ops_router
from .api.prompt_admin import router as prompt_admin_router
from .api.runs import router as runs_router
from .api.session_processes import router as session_processes_router
from .api.settings import router as settings_router
from .api.skills import router as skills_router
from .api.suggestions import router as suggestions_router
from .api.vision import router as vision_router
from .api.workspace import router as workspace_router
from .api_auth import (
    API_TOKEN_EXEMPT_PATHS,
    ApiTokenMiddleware,
    get_active_token,
    init_api_token,
)
from .config import get_settings
from .db.database import init_db
from .logging_config import RequestContextMiddleware, configure_logging
from .rag.service import IndexRebuildInProgress
from .runtime_config import load_overrides
from .single_instance import acquire_instance_lock

configure_logging()
logger = logging.getLogger(__name__)

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """应用生命周期：启动时准备目录，关闭时清理。"""
    settings.ensure_dirs()
    # 单实例契约（P0）：会话并发闸门 / 审批超时 watchdog / 挂起用量快照都在
    # 进程内存里，两个进程共享同一 meta_dir 会静默破坏"挂起期间拒绝新消息"
    # 与"超时自动拒绝"的语义。拿不到锁直接拒绝启动（见 app/single_instance.py）。
    instance_lock = acquire_instance_lock(settings.meta_dir)
    init_db()  # MySQL：连接失败会降级，不影响服务启动
    # 会话进程启动对账：上次后端退出时仍在 running 的 bash_bg 已随内存丢失，
    # 标记 interrupted/backend_restart 供 D 块通知回传（桌面终端由渲染层 reconcile）。
    try:
        from .session_processes import mark_stale_bash_bg_db

        mark_stale_bash_bg_db()
    except Exception as exc:  # noqa: BLE001 - 对账失败不阻断启动
        logger.warning("会话进程启动对账失败：%s", exc)
    # 加载用户运行时配置（模型/供应商覆盖）
    try:
        from .db.database import SessionLocal, db_ready

        if db_ready and SessionLocal is not None:
            with SessionLocal() as session:
                load_overrides(session)
    except Exception as exc:
        logger.warning("加载运行时配置失败：%s", exc)

    # 管理 API 令牌（C3：默认开启）：env 覆盖 > data_dir/.api_token 复用 > 首次生成写盘
    try:
        token_info = init_api_token(settings)
        if token_info.get("source") == "env":
            logger.info(
                "API Token 认证已启用（来源：环境变量 ZHIWEN_API_TOKEN；放行探针：%s）",
                ", ".join(sorted(API_TOKEN_EXEMPT_PATHS)),
            )
        elif token_info.get("generated"):
            logger.warning(
                "API Token 认证已启用：已生成临时访问令牌并写入 %s（收紧权限）。"
                "首次令牌（仅打印一次）：%s",
                token_info.get("file"),
                token_info.get("token"),
            )
        else:
            logger.info(
                "API Token 认证已启用（来源：%s；放行探针：%s）",
                token_info.get("file") or "data_dir/.api_token",
                ", ".join(sorted(API_TOKEN_EXEMPT_PATHS)),
            )
    except Exception as exc:
        logger.warning("初始化 API Token 失败（/api/* 将拒绝未认证请求）：%s", exc)

    # 扩展包安装/升级/卸载中断的残留清理（恢复被移走的旧版本、删除 staging/trash）
    try:
        from .extension_installer import cleanup_stale_artifacts

        cleaned = cleanup_stale_artifacts(settings=settings)
        if cleaned.get("restored") or cleaned.get("removed") or cleaned.get("errors"):
            logger.info("扩展目录残留清理：%s", cleaned)
    except Exception as exc:  # noqa: BLE001 - 清理失败不能阻止服务启动
        logger.warning("扩展目录残留清理失败：%s", exc)

    # 可选扩展服务编排：后端按能力开关统一拉起 / 停止 OpenSearch / OCR Worker。
    # 后台线程 reconcile，不阻塞 livez；ZHIWEN_SUPERVISE_EXTENSIONS=0 / 容器环境关闭。
    extension_supervisor = None
    try:
        from .extension_supervisor import start_supervisor

        extension_supervisor = start_supervisor(settings)
    except Exception as exc:  # noqa: BLE001 - 编排启动失败不能阻止服务启动
        logger.warning("启动扩展服务编排失败：%s", exc)

    # 可选扩展：默认核心轻量启动。知识库关闭时不连 OpenSearch、不对账索引、
    # 也不预热本地 BGE/reranker（开启后才按需加载）。
    from .capabilities import capability_enabled

    knowledge_base_on = capability_enabled("knowledge_base", settings)
    if knowledge_base_on:
        # 索引任务对账：上次进程被杀/重启时遗留的 running 作业标记为 interrupted，
        # 前端在索引健康面板能看到「中断」并重新发起（不自动重跑，避免意外烧 OCR 额度）。
        try:
            from .api.deps import get_service

            get_service().reconcile_jobs()
            if extension_supervisor is None:
                # 旧版单别名（zhiwen_kb_current）→ 按模型分账的 __slug 别名，幂等迁移
                get_service().migrate_legacy_alias()
            else:
                # Supervisor 可能正在后台拉起 OpenSearch：等它就绪后再迁移别名
                def _migrate_alias_when_ready() -> None:
                    if not extension_supervisor.wait_for_opensearch(120.0):
                        logger.warning("OpenSearch 未在等待时间内就绪，跳过启动期别名迁移")
                        return
                    try:
                        get_service().migrate_legacy_alias()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("索引别名迁移失败：%s", exc)

                threading.Thread(
                    target=_migrate_alias_when_ready,
                    name="kb-alias-migrate",
                    daemon=True,
                ).start()
        except Exception as exc:  # noqa: BLE001 - 对账/迁移失败不能阻止服务启动
            logger.warning("索引任务对账失败：%s", exc)

    rag_warmup_stop = threading.Event()

    def _warmup_rag_models() -> None:
        """分阶段后台预热（2026-12-17 启动优化）：界面先出 → 知识库 → 模型。

        1. 若由 Supervisor 管理 OpenSearch：先等它就绪（不抢 Java 冷启动的 CPU/磁盘）；
        2. 等本地模型运行时 HTTP 就绪（冻结核心的 BGE 走独立 Worker，避免冷启动竞态）；
        3. 先只预热 embedding（首问检索必需）；
        4. 索引兼容性检查（OpenSearch 就绪后）；
        5. 延迟一段（ZHIWEN_RERANKER_WARMUP_DELAY_S，默认 15s）再预热 reranker，
           让首屏与知识库页面加载完成后才加载较重的重排模型。
        """
        import time as _time

        def _env_delay() -> float:
            raw = str(
                os.environ.get("ZHIWEN_RERANKER_WARMUP_DELAY_S", "") or ""
            ).strip()
            try:
                value = float(raw) if raw else 15.0
                return max(0.0, value)
            except ValueError:
                return 15.0

        def _run() -> None:
            try:
                os_ready = True
                if extension_supervisor is not None and hasattr(
                    extension_supervisor, "wait_for_opensearch"
                ):
                    os_ready = bool(extension_supervisor.wait_for_opensearch(150.0))
                    if not os_ready:
                        logger.warning("OpenSearch 未就绪：模型预热继续，跳过启动期索引兼容性检查")
                if rag_warmup_stop.is_set():
                    return
                if extension_supervisor is not None and hasattr(
                    extension_supervisor, "wait_for_local_model_runtime"
                ):
                    try:
                        extension_supervisor.wait_for_local_model_runtime(90.0)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("等待本地模型运行时就绪失败：%s", exc)
                if rag_warmup_stop.is_set():
                    return

                from langchain_core.documents import Document

                from .api.deps import get_service

                service = get_service()
                # 预热也走 GPU 许可：release_gpu 会按空闲 TTL 安排卸载，
                # 否则重启后无请求时预热模型会永久占用显存。
                service.acquire_gpu()
                try:
                    t0 = _time.perf_counter()
                    service.embeddings.embed_query("预热")
                    logger.info(
                        "RAG 嵌入模型预热完成：%.1fs（设备 %s）",
                        _time.perf_counter() - t0,
                        service.embeddings.device,
                    )
                finally:
                    service.release_gpu()

                # 启动期索引兼容性检查：换模型/升级结构/恢复后未重建时给出明确日志
                if os_ready:
                    try:
                        health = service.index_health()
                        reasons = health.get("rebuild_reasons") or []
                        if reasons:
                            logger.warning("索引需要重建：%s", "；".join(reasons))
                        else:
                            logger.info(
                                "索引兼容性检查通过：schema v%s / 维度 %s / 解析器 %s",
                                health.get("schema_version"),
                                health.get("index_dimension"),
                                health.get("parse_version"),
                            )
                    except Exception as exc:  # noqa: BLE001 - 检查失败不阻断启动
                        logger.warning("索引兼容性检查失败（不阻断启动）：%s", exc)

                delay_s = _env_delay()
                if delay_s > 0 and rag_warmup_stop.wait(delay_s):
                    return
                if rag_warmup_stop.is_set():
                    return
                service.acquire_gpu()
                try:
                    t1 = _time.perf_counter()
                    service.reranker.rerank(
                        "预热", [Document(page_content="预热")], top_k=1
                    )
                    logger.info(
                        "RAG 重排模型预热完成：%.1fs（设备 %s，延迟 %.0fs）",
                        _time.perf_counter() - t1,
                        service.reranker.device,
                        delay_s,
                    )
                finally:
                    service.release_gpu()
            except Exception as exc:
                logger.warning("RAG 模型预热失败（首次检索时将懒加载）：%s", exc)

        threading.Thread(target=_run, name="rag-warmup", daemon=True).start()

    if knowledge_base_on:
        _warmup_rag_models()
    else:
        logger.info("知识库扩展未启用：跳过索引对账与 RAG 模型预热（核心轻量启动）")

    # 附件清理：上传时也会清一次；长期不上传的实例靠每小时后台清理兜底
    attachment_stop = threading.Event()

    def _attachment_cleanup_loop() -> None:
        from .attachments import cleanup_expired

        while not attachment_stop.is_set():
            try:
                cleanup_expired(settings)
            except Exception as exc:  # noqa: BLE001 - 清理失败不阻断服务
                logger.warning("附件定时清理失败：%s", exc)
            if attachment_stop.wait(3600):
                return

    threading.Thread(
        target=_attachment_cleanup_loop, name="attachment-cleanup", daemon=True
    ).start()

    # 保留策略：每日清理过期 traces / OCR 缓存 / 历史运行与会话（0=关闭）
    from .maintenance import start_retention_loop

    start_retention_loop(settings, attachment_stop)

    # 学习闭环后台 worker（反馈/复盘/工具提议统一队列；DB 未就绪时跳过启动）
    try:
        from .db.database import db_ready
        from .learning.worker import start_learning_loop

        if db_ready:
            start_learning_loop(settings, attachment_stop, rag=None)
            logger.info("学习闭环 worker 已启动")
    except Exception as exc:  # noqa: BLE001 - 启动失败不阻断服务
        logger.warning("启动学习 worker 失败：%s", exc)
    logger.info("启动 %s v%s", settings.app_name, settings.version)
    try:
        yield
    finally:
        attachment_stop.set()
        rag_warmup_stop.set()
        try:
            from .learning.worker import wake_learning_worker

            wake_learning_worker()
        except Exception:  # noqa: BLE001
            pass
        # 停止扩展服务编排（本进程拉起的 OCR Worker 随后端退出；OpenSearch 保留）
        try:
            from .extension_supervisor import stop_supervisor

            stop_supervisor()
        except Exception as exc:  # noqa: BLE001
            logger.warning("关闭扩展服务编排失败：%s", exc)
        # 清理 Docker 沙箱持久容器（后端退出不留运行中的沙箱容器）
        try:
            from .tools_extra.docker_sandbox import shutdown_all

            shutdown_all()
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理沙箱容器失败：%s", exc)
        try:
            from .api.deps import shutdown_agent_service

            shutdown_agent_service()
        except Exception as exc:  # noqa: BLE001 - 退出清理失败不阻断关闭
            logger.warning("关闭 Agent/MCP 会话失败：%s", exc)
        instance_lock.release()
        logger.info("服务已关闭")


app = FastAPI(
    title=settings.app_name,
    description=(
        "个人知识库 + 智能 Agent：本地 BGE Embedding / Reranker + OpenSearch + "
        "DeepSeek（ReAct 工具调用、联网搜索、MySQL 对话记忆、预设提示词模板）"
    ),
    version=settings.version,
    lifespan=lifespan,
    # 对外部署可设 EXPOSE_DOCS=0 关闭 /docs 与 /openapi.json
    docs_url="/docs" if settings.expose_docs else None,
    redoc_url="/redoc" if settings.expose_docs else None,
    openapi_url="/openapi.json" if settings.expose_docs else None,
)

# 全局鉴权（C3：默认开启）：必须在 CORSMiddleware 之前 add——
# add_middleware 后加者在外层，CORS 位于外层时浏览器预检 OPTIONS（不携带
# Authorization）才能由 CORS 直接应答，实际请求仍会被本中间件校验。
# token_provider 每次请求动态取令牌（支持运行时生成/环境变量覆盖）；
# 除 /api/livez、/api/readyz 外全部 /api/* 一律要求令牌。
app.add_middleware(
    ApiTokenMiddleware,
    exempt_paths=API_TOKEN_EXEMPT_PATHS,
    token_provider=get_active_token,
)
logger.info(
    "API Token 中间件已启用（默认开启；放行探针：%s）",
    ", ".join(sorted(API_TOKEN_EXEMPT_PATHS)),
)

# 前端（Vite 开发服务器）跨域配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestContextMiddleware)


@app.exception_handler(IndexRebuildInProgress)
async def index_rebuild_in_progress_handler(
    request: Request, exc: IndexRebuildInProgress
) -> JSONResponse:
    """后台重建/索引维护期间拒绝写操作（避免请求被重建锁挂死）。"""
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底异常处理：记录 traceback，返回带 request_id 的 500（不泄露细节）。"""
    request_id = getattr(request.state, "request_id", None)
    logger.exception(
        "未处理异常 request_id=%s %s %s", request_id, request.method, request.url.path
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误", "request_id": request_id},
    )

app.include_router(health_router, prefix="/api")
app.include_router(fs_router, prefix="/api")
app.include_router(chat_router, prefix="/api")
app.include_router(documents_router, prefix="/api")
app.include_router(agent_router, prefix="/api")
app.include_router(agent_types_router, prefix="/api")
app.include_router(learning_router, prefix="/api")
app.include_router(cognition_router, prefix="/api")
app.include_router(advanced_router, prefix="/api")
app.include_router(capabilities_router, prefix="/api")
app.include_router(extensions_router, prefix="/api")
app.include_router(conversations_router, prefix="/api")
app.include_router(prompt_admin_router, prefix="/api")
app.include_router(memories_router, prefix="/api")
app.include_router(notes_router, prefix="/api")
app.include_router(vision_router, prefix="/api")
app.include_router(settings_router, prefix="/api")
app.include_router(suggestions_router, prefix="/api")
app.include_router(runs_router, prefix="/api")
app.include_router(skills_router, prefix="/api")
app.include_router(ops_router, prefix="/api")
app.include_router(workspace_router, prefix="/api")
app.include_router(session_processes_router, prefix="/api")


@app.get("/")
def root() -> dict:
    """根路径：提示去 /docs 看接口文档。"""
    return {"message": settings.app_name, "docs": "/docs"}

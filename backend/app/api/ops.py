"""运维接口：运行自检、存储占用、保留策略清理。"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..config import get_settings
from ..cost import budget_status
from ..db import get_db_optional
from ..doctor import run_doctor
from ..maintenance import apply_retention, storage_report
from .deps import get_service
from .fs import require_local_or_token

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ops"])


class StorageCleanupRequest(BaseModel):
    dry_run: bool = False


class DiagnosticsRequest(BaseModel):
    """诊断包请求：桌面端可附带已读取的日志尾部（后端会再次脱敏）。"""

    desktop: dict | None = None


class OcrControlRequest(BaseModel):
    """OCR Worker 手动操作：start=启动；warm=启动并预热/已就绪时显式预热。"""

    action: str = "start"


@router.get("/doctor")
def doctor(
    service=Depends(get_service),
    db: Session | None = Depends(get_db_optional),
) -> dict:
    """运行自检：依赖/索引/OCR/模型/供应商/磁盘/认证/成本 + 存储快照。"""
    return run_doctor(get_settings(), service, db=db)


@router.post("/ocr/control")
def ocr_control(
    request: Request,
    payload: OcrControlRequest | None = None,
    service=Depends(get_service),
) -> dict:
    """OCR Worker 手动启动 / 预热（维护自检「启动 Worker / 启动并预热」）。"""
    require_local_or_token(request)
    action = str((payload.action if payload is not None else "start") or "").strip().lower()
    if action not in ("start", "warm"):
        raise HTTPException(status_code=422, detail="action 只能是 start 或 warm")
    from ..ocr_control import control_ocr_worker

    return control_ocr_worker(get_settings(), action=action, service=service)


@router.get("/ocr/status")
def ocr_status(service=Depends(get_service)) -> dict:
    """OCR Worker 实时状态（只读探活，不拉起进程）。"""
    from ..ocr_control import ocr_worker_status

    status = ocr_worker_status(get_settings(), service=service)
    return {"ok": True, "status": status}


@router.post("/diagnostics/export")
def diagnostics_export(
    request: Request,
    payload: DiagnosticsRequest | None = None,
    service=Depends(get_service),
    db: Session | None = Depends(get_db_optional),
) -> dict:
    """导出脱敏诊断包（版本 / 健康 / 自检 / 设置脱敏 / 最近运行摘要 / 日志尾部）。

    未配置 API Token 时仅允许本机访问；全局 Token 模式下沿用请求认证。
    """
    require_local_or_token(request)
    from ..diagnostics import build_diagnostics

    return build_diagnostics(
        db=db,
        service=service,
        desktop=payload.desktop if payload is not None else None,
    )


@router.get("/storage")
def storage() -> dict:
    """磁盘与分类占用（data / 版本 / meta / 日志 / 备份 / OpenSearch / MySQL）。"""
    return storage_report(get_settings())


@router.get("/cost/summary")
def cost_summary(db: Session | None = Depends(get_db_optional)) -> dict:
    """当月成本护栏状态：预算、已用估算、比例、动作与是否拦截。"""
    return budget_status(get_settings(), db)


@router.post("/storage/cleanup")
def cleanup(
    payload: StorageCleanupRequest | None = None,
    db: Session | None = Depends(get_db_optional),
) -> dict:
    """按保留策略清理；dry_run=true 只统计不删除。"""
    settings = get_settings()
    dry_run = bool(payload.dry_run) if payload else False
    result = apply_retention(settings, db=db, dry_run=dry_run)
    logger.info("存储清理（dry_run=%s）：%s", dry_run, result)
    return result

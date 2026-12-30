"""扩展包管理 API（阶段 3B）：列表 / 安装 / 升级 / 卸载 / 任务状态。

挂载在 ``/api/extensions``，沿用全局 API Token 中间件鉴权（非豁免路径）。
- 安装/升级/卸载为同步执行（FastAPI 同步路由运行在线程池，不阻塞事件循环），
  大包下载/解压期间可通过 ``GET /api/extensions/{id}/status`` 查看进度；
- 同一扩展并发安装/升级/卸载返回 409；
- 成功后返回最新 capabilities 快照（与 ``GET /api/capabilities`` 同口径）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import extension_attach
from .. import extension_installer as installer
from .. import extension_provisioning as provisioning
from ..capabilities import EXTENSION_SPECS, capabilities_snapshot, capability_enabled
from ..config import get_settings
from ..db import get_db
from ..extensions import (
    SUPPORTED_EXTENSION_IDS,
    catalog_entry_for,
    extension_metadata,
    extensions_dir,
    load_catalog,
)
from ..runtime_config import save_overrides
from .deps import get_agent_service, get_service

router = APIRouter(tags=["extensions"])


class ExtensionInstallIn(BaseModel):
    """安装/升级来源：official（内置官方源配方）/ catalog / local / url / upload。

    官方源可按需指定 ``include_models``（知识库本地模型是否随装）、
    ``index_url`` / ``paddle_index_url``（PyPI / Paddle 镜像）与
    ``paddle_model_source``（OCR 模型源：bos/modelscope/huggingface）。
    """

    source: str = ""
    path: str | None = None
    url: str | None = None
    sha256: str | None = None
    include_models: bool | None = None
    index_url: str | None = None
    paddle_index_url: str | None = None
    torch_index_url: str | None = None
    paddle_model_source: str | None = None


class ExtensionDiscoverIn(BaseModel):
    repo_root: str | None = None


class ExtensionAttachIn(ExtensionDiscoverIn):
    """接入已有服务：按资源覆盖检测结果，未提供的沿用本机探测结果。"""

    knowledge_base: bool = True
    ocr: bool = True
    local_models: bool = True
    force: bool = False
    opensearch_url: str | None = None
    opensearch_home: str | None = None
    ocr_url: str | None = None
    ocr_python: str | None = None
    ocr_script: str | None = None
    embedding_model_dir: str | None = None
    reranker_cache_dir: str | None = None
    local_model_runtime_python: str | None = None
    local_model_runtime_script: str | None = None
    data_dir: str | None = None
    meta_dir: str | None = None


def _require_id(extension_id: str) -> str:
    if extension_id not in SUPPORTED_EXTENSION_IDS:
        raise HTTPException(status_code=404, detail=f"未知扩展：{extension_id}")
    return extension_id


def _extension_item(
    extension_id: str, settings, *, probe: bool = False, snapshot: dict | None = None
) -> dict:
    snapshot = snapshot or capabilities_snapshot(settings, probe=probe)
    by_id = {e.get("id"): e for e in snapshot.get("extensions", [])}
    base = dict(by_id.get(extension_id) or {"id": extension_id})
    meta = extension_metadata(extension_id, settings)
    base["managed"] = bool(meta.get("managed"))
    base["extension_dir"] = meta.get("extension_dir")
    base["manifest_error"] = meta.get("manifest_error") or base.get("manifest_error") or ""
    base["entry_detail"] = meta.get("entry_detail") or base.get("entry_detail") or ""
    base["catalog_entry"] = catalog_entry_for(extension_id)
    base["job"] = installer.current_job(extension_id)
    base["config"] = meta.get("config") or {}
    base["components"] = meta.get("components") or {}
    base["official_recipe"] = provisioning.recipe_info(extension_id)
    base["official_update_available"] = (
        provisioning.official_update_available(extension_id, base.get("version"))
        if base.get("installed")
        else False
    )
    if extension_id == "knowledge_base":
        base["models_installed"] = provisioning.models_installed(base["components"])
    return base


def _snapshot_payload(
    extension_id: str, settings, *, extra: dict | None = None
) -> dict:
    snapshot = capabilities_snapshot(settings, probe=True)
    item = _extension_item(extension_id, settings, snapshot=snapshot)
    payload = dict(extra or {})
    payload["extension"] = item
    payload["capabilities"] = snapshot
    return payload


@router.get("/extensions")
def list_extensions() -> dict:
    """已安装扩展 + 扩展目录（catalog）+ 最近任务状态。"""
    settings = get_settings()
    snapshot = capabilities_snapshot(settings, probe=False)
    items = [
        _extension_item(ext_id, settings, snapshot=snapshot)
        for ext_id in SUPPORTED_EXTENSION_IDS
    ]
    return {
        "extensions_dir": str(extensions_dir(settings=settings)),
        "supported_ids": list(SUPPORTED_EXTENSION_IDS),
        "extensions": items,
        "catalog": load_catalog(settings=settings),
        "jobs": installer.list_jobs(),
    }


@router.get("/extensions/{extension_id}/status")
def extension_status(extension_id: str, probe: bool = Query(default=False)) -> dict:
    """查询扩展最近一次安装/升级/卸载任务状态（进度/错误）。"""
    _require_id(extension_id)
    settings = get_settings()
    snapshot = capabilities_snapshot(settings, probe=probe)
    return {
        "extension_id": extension_id,
        "job": installer.current_job(extension_id),
        "extension": _extension_item(extension_id, settings, snapshot=snapshot),
        "capabilities": snapshot,
    }


def _handle_error(exc: installer.ExtensionInstallError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _run_install_source(
    extension_id: str, payload: ExtensionInstallIn | None, *, upgrade: bool
) -> dict:
    data = payload.model_dump() if payload is not None else {}
    source = str(data.get("source") or "").strip().lower()
    settings = get_settings()
    if source == "official":
        include_models = (
            True if data.get("include_models") is None else bool(data.get("include_models"))
        )
        return provisioning.provision_extension(
            extension_id,
            upgrade=upgrade,
            include_models=include_models,
            index_url=(data.get("index_url") or "").strip() or None,
            paddle_index_url=(data.get("paddle_index_url") or "").strip() or None,
            torch_index_url=(data.get("torch_index_url") or "").strip() or None,
            paddle_model_source=(data.get("paddle_model_source") or "").strip() or None,
            settings=settings,
        )
    return installer.install_extension(
        extension_id, data, upgrade=upgrade, settings=settings
    )


@router.post("/extensions/{extension_id}/cancel")
def cancel_extension(extension_id: str) -> dict:
    """请求取消正在运行的扩展安装/升级/下载模型任务（下载/解压/pip/模型下载断点退出）。"""
    _require_id(extension_id)
    settings = get_settings()
    result = installer.cancel_job(extension_id)
    return {
        "ok": True,
        "extension_id": extension_id,
        "requested": bool(result.get("requested")),
        "job": result.get("job"),
        "extension": _extension_item(extension_id, settings, probe=False),
    }


@router.post("/extensions/discover")
def discover_extensions(payload: ExtensionDiscoverIn | None = None) -> dict:
    """探测本机已有服务/资源（OpenSearch、OCR Worker、conda 解释器、本地 BGE 模型）。"""
    settings = get_settings()
    repo_root = payload.repo_root if payload is not None else None
    return extension_attach.discover_existing_services(
        repo_root=repo_root, settings=settings
    )


@router.post("/extensions/attach-existing")
def attach_existing(
    payload: ExtensionAttachIn | None = None,
    service=Depends(get_service),
) -> dict:
    """把已有 OpenSearch / OCR / 本地模型资源接入为扩展（不重新下载大文件）。"""
    settings = get_settings()
    data = payload.model_dump() if payload is not None else {}
    try:
        result = extension_attach.attach_existing_extensions(data, settings=settings)
    except installer.ExtensionInstallError as exc:
        raise _handle_error(exc)
    attached = list(result.get("attached") or [])
    if attached and service is not None and hasattr(service, "refresh"):
        try:
            if "knowledge_base" in attached:
                service.refresh()
            elif hasattr(service, "refresh_chat_only"):
                service.refresh_chat_only()
            else:
                service.refresh()
        except Exception as exc:  # noqa: BLE001 - 刷新失败不撤销已写入的扩展
            import logging

            logging.getLogger(__name__).warning("接入已有服务后刷新失败：%s", exc)
    snapshot = capabilities_snapshot(settings, probe=True)
    items = {
        ext_id: _extension_item(ext_id, settings, snapshot=snapshot)
        for ext_id in SUPPORTED_EXTENSION_IDS
    }
    return {
        "ok": True,
        "attached": attached,
        "skipped": result.get("skipped") or {},
        "detected": result.get("detected") or {},
        "extensions": items,
        "capabilities": snapshot,
    }


@router.post("/extensions/{extension_id}/install")
def install_extension(
    extension_id: str, payload: ExtensionInstallIn | None = None
) -> dict:
    """安装扩展：official 官方源 / catalog / 本地路径 / URL 下载（后两者必做 sha256 校验）。"""
    _require_id(extension_id)
    try:
        result = _run_install_source(extension_id, payload, upgrade=False)
    except installer.ExtensionInstallError as exc:
        raise _handle_error(exc)
    return _snapshot_payload(extension_id, get_settings(), extra=result)


@router.post("/extensions/{extension_id}/upgrade")
def upgrade_extension(
    extension_id: str, payload: ExtensionInstallIn | None = None
) -> dict:
    """升级扩展：official 官方源 / 其他来源安装包；要求新版本更高，失败回滚旧版本。"""
    _require_id(extension_id)
    try:
        result = _run_install_source(extension_id, payload, upgrade=True)
    except installer.ExtensionInstallError as exc:
        raise _handle_error(exc)
    return _snapshot_payload(extension_id, get_settings(), extra=result)


@router.post("/extensions/knowledge_base/download-models")
def download_knowledge_base_models(
    payload: ExtensionInstallIn | None = None,
    service=Depends(get_service),
) -> dict:
    """补下知识库扩展的本地 BGE / reranker 模型（已安装扩展目录内，组件级复用）。"""
    _require_id("knowledge_base")
    index_url = ""
    if payload is not None:
        index_url = (payload.index_url or "").strip()
    try:
        result = provisioning.provision_knowledge_base_models(
            index_url=index_url or None,
            torch_index_url=(payload.torch_index_url or "").strip() or None
            if payload is not None
            else None,
            settings=get_settings(),
        )
    except installer.ExtensionInstallError as exc:
        raise _handle_error(exc)
    try:
        if service is not None and hasattr(service, "refresh"):
            service.refresh()
    except Exception as exc:  # noqa: BLE001 - 刷新失败不撤销已完成的扩展更新
        import logging

        logging.getLogger(__name__).warning("下载知识库模型后刷新检索服务失败：%s", exc)
    return _snapshot_payload("knowledge_base", get_settings(), extra=result)


def _upload_common(
    extension_id: str, file: UploadFile, sha256: str, *, upgrade: bool
) -> dict:
    try:
        result = installer.install_extension_upload(
            extension_id,
            file.file,
            file.filename or "",
            (sha256 or "").strip() or None,
            upgrade=upgrade,
            settings=get_settings(),
        )
    except installer.ExtensionInstallError as exc:
        raise _handle_error(exc)
    finally:
        try:
            file.file.close()
        except Exception:  # noqa: BLE001
            pass
    return _snapshot_payload(extension_id, get_settings(), extra=result)


@router.post("/extensions/{extension_id}/install-upload")
def install_extension_upload(
    extension_id: str,
    file: UploadFile = File(...),
    sha256: str = Form(default=""),
) -> dict:
    """Web 端上传安装包安装（需同时提供 sha256 校验值）。"""
    _require_id(extension_id)
    return _upload_common(extension_id, file, sha256, upgrade=False)


@router.post("/extensions/{extension_id}/upgrade-upload")
def upgrade_extension_upload(
    extension_id: str,
    file: UploadFile = File(...),
    sha256: str = Form(default=""),
) -> dict:
    """Web 端上传安装包升级。"""
    _require_id(extension_id)
    return _upload_common(extension_id, file, sha256, upgrade=True)


@router.delete("/extensions/{extension_id}")
def uninstall_extension(
    extension_id: str,
    db: Session = Depends(get_db),
    agent=Depends(get_agent_service),
    service=Depends(get_service),
) -> dict:
    """卸载扩展：先停自有服务再删除扩展目录；若扩展当时启用则同时关闭开关。"""
    _require_id(extension_id)
    try:
        result = installer.uninstall_extension(extension_id)
    except installer.ExtensionInstallError as exc:
        raise _handle_error(exc)
    settings = get_settings()
    disabled = False
    spec = EXTENSION_SPECS.get(extension_id)
    if spec and capability_enabled(extension_id, settings):
        try:
            save_overrides(db, {spec["setting"]: False}, settings=settings)
            disabled = True
            agent.refresh()
            if extension_id == "knowledge_base":
                service.refresh()
            else:
                service.refresh_chat_only()
        except Exception as exc:  # noqa: BLE001 - 开关写回失败不撤销已完成的卸载
            import logging

            logging.getLogger(__name__).warning(
                "卸载 %s 后写回开关失败：%s", extension_id, exc
            )
    payload = _snapshot_payload(extension_id, settings, extra=result)
    payload["disabled"] = disabled
    return payload

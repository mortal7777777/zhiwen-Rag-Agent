"""扩展能力 API：查询状态、启用 / 关闭可选扩展。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..capabilities import EXTENSION_SPECS, capabilities_snapshot
from ..config import get_settings
from ..db import get_db
from ..runtime_config import save_overrides
from .deps import get_agent_service, get_service

router = APIRouter(tags=["capabilities"])


class CapabilityToggleIn(BaseModel):
    enabled: bool


@router.get("/capabilities")
def list_capabilities(probe: bool = Query(default=False)) -> dict:
    """核心与扩展能力清单；probe=true 时实时探测依赖。"""
    return capabilities_snapshot(get_settings(), probe=probe)


@router.put("/capabilities/{capability_id}")
def update_capability(
    capability_id: str,
    payload: CapabilityToggleIn,
    db: Session = Depends(get_db),
    agent=Depends(get_agent_service),
    service=Depends(get_service),
) -> dict:
    """启用/关闭扩展：写入 runtime_overrides，并刷新对应缓存。"""
    spec = EXTENSION_SPECS.get(capability_id)
    if not spec:
        raise HTTPException(status_code=404, detail="未知扩展")

    settings = get_settings()
    current = capabilities_snapshot(settings, probe=False)
    item = next(
        (e for e in current.get("extensions", []) if e.get("id") == capability_id),
        None,
    )
    if payload.enabled and item is not None and not item.get("installed"):
        raise HTTPException(
            status_code=409,
            detail=f"{spec['name']}尚未安装，不能启用；请先安装依赖或改用外部 Worker",
        )

    save_overrides(db, {spec["setting"]: bool(payload.enabled)}, settings=settings)
    agent.refresh()
    if capability_id == "knowledge_base":
        service.refresh()
    else:
        service.refresh_chat_only()
    # 后端 Supervisor 按新开关即时拉起 / 停止本地扩展服务（不再依赖桌面端 UI 桥）
    from ..extension_supervisor import notify_capability_changed

    supervisor = notify_capability_changed(
        capability_id, bool(payload.enabled), settings=settings
    )
    return {
        "ok": True,
        "capabilities": capabilities_snapshot(settings, probe=True),
        "supervisor": supervisor,
    }

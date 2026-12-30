"""工作区接口：Git 信息 + 工作区内文件读写/列举（撤销改动、@ 工作区文件）。

文件读写仅允许本机（或已配置 API Token）请求，并严格限制在指定工作区
目录内（`_safe_path` 拒绝穿越/工作区外路径）。撤销改动只在工作区内生效。
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..tools_extra.common import _atomic_write, _safe_path
from ..db import get_db
from ..workspace_info import checkout_branch, list_branches, workspace_info
from .fs import require_local_or_token

logger = logging.getLogger(__name__)
router = APIRouter(tags=["workspace"])

_MAX_READ_BYTES = 2 * 1024 * 1024
_SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    "dist",
    "build",
    ".agent_trash",
    ".next",
    ".idea",
    ".vscode",
}


def _registered_workspace_keys() -> set[str]:
    """已登记工作区集合（C3：/api/workspace/* 只接受当前/已登记且已信任的工作区）。"""
    from ..config import get_settings
    from ..permission.paths import canonical_path, resolve_workspace
    from ..permission.trust import list_trusted_workspaces

    keys = set()
    try:
        keys.add(canonical_path(resolve_workspace(get_settings())))
    except Exception:  # noqa: BLE001
        pass
    try:
        for item in list_trusted_workspaces():
            if item.get("path"):
                keys.add(canonical_path(item["path"]))
    except Exception:  # noqa: BLE001
        pass
    return keys


def _ensure_registered(root: Path) -> None:
    from ..permission.paths import canonical_path
    from ..permission.profile import strict_mode_enabled

    try:
        from ..config import get_settings

        if not strict_mode_enabled(get_settings()):
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        key = canonical_path(root)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"工作区路径无效：{exc}")
    if key not in _registered_workspace_keys():
        raise HTTPException(
            status_code=403,
            detail=(
                "该工作区未登记或未受信任：请先信任此工作区"
                "（POST /api/workspace/trust）后再操作"
            ),
        )


def _workspace_root(raw: str) -> Path:
    text = str(raw or "").strip().strip('"')
    if not text:
        raise HTTPException(status_code=400, detail="缺少工作区路径（workspace）")
    root = Path(text).expanduser()
    try:
        root = root.resolve()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"工作区路径无效：{exc}")
    if not root.is_dir():
        raise HTTPException(status_code=404, detail=f"工作区目录不存在：{text}")
    _ensure_registered(root)
    return root


def _resolve_in_workspace(root: Path, raw_path: str) -> Path:
    try:
        return _safe_path(root, str(raw_path or "").strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _rel(root: Path, target: Path) -> str:
    try:
        return str(target.relative_to(root)).replace("\\", "/")
    except ValueError:
        return str(target)


class WorkspaceFileWrite(BaseModel):
    workspace: str = Field(default="", max_length=1000)
    path: str = Field(..., min_length=1, max_length=1000)
    content: str = Field(default="")


class WorkspaceFileDelete(BaseModel):
    workspace: str = Field(default="", max_length=1000)
    path: str = Field(..., min_length=1, max_length=1000)


class WorkspaceTrustRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1000)


class WorkspaceNameRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1000)
    name: str = Field(default="", max_length=100)


class WorkspaceCheckoutRequest(BaseModel):
    workspace: str = Field(..., min_length=1, max_length=1000)
    branch: str = Field(..., min_length=1, max_length=250)


def _db_session():
    """信任写入使用的独立短会话（DB 未就绪时返回 None，仅更新进程内缓存）。"""
    try:
        from ..db.database import SessionLocal, db_ready

        if db_ready and SessionLocal is not None:
            return SessionLocal()
    except Exception:  # noqa: BLE001
        pass
    return None


@router.get("/workspace/trust")
def list_workspace_trust(request: Request) -> dict:
    """已信任工作区列表（C5：未信任工作区只读；写入需先信任）。"""
    require_local_or_token(request)
    from ..permission.trust import list_trusted_workspaces

    return {"ok": True, "items": list_trusted_workspaces()}


@router.post("/workspace/trust")
def trust_workspace_endpoint(
    payload: WorkspaceTrustRequest,
    request: Request = None,
) -> dict:
    """信任一个工作区（记录真实路径与时间到 app_meta.workspace_trust）。"""
    require_local_or_token(request)
    from ..config import get_settings
    from ..permission.trust import trust_workspace

    session = _db_session()
    try:
        entry = trust_workspace(session, get_settings(), payload.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
    return {"ok": True, **entry}


@router.delete("/workspace/trust")
def untrust_workspace_endpoint(
    request: Request,
    path: str = Query(..., min_length=1, max_length=1000),
) -> dict:
    """撤销工作区信任。"""
    require_local_or_token(request)
    from ..permission.trust import untrust_workspace

    session = _db_session()
    try:
        removed = untrust_workspace(session, path)
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
    return {"ok": True, "removed": bool(removed)}


@router.get("/workspace/list")
def list_workspaces_endpoint(
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """已知工作区列表（会话 project_dir + 已信任 + 全局工作区 + 已保存名称）。"""
    require_local_or_token(request)
    from ..config import get_settings
    from ..permission.profile import strict_mode_enabled
    from ..workspace_names import workspace_entries

    settings = get_settings()
    return {
        "ok": True,
        "items": workspace_entries(db, settings),
        "strict_mode": strict_mode_enabled(settings),
    }


@router.put("/workspace/name")
def set_workspace_name_endpoint(
    payload: WorkspaceNameRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """设置工作区正式名称（空字符串清除自定义、恢复文件夹名）。"""
    require_local_or_token(request)
    from ..workspace_names import save_workspace_name

    try:
        info = save_workspace_name(db, payload.path, payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, **info}


@router.get("/workspace/info")
def workspace_info_endpoint(
    request: Request,
    path: str = Query(..., min_length=1, max_length=600, description="工作区目录"),
    refresh: bool = Query(False, description="true 时绕过短 TTL 缓存"),
) -> dict:
    """读取工作区 Git 信息（需令牌，且仅限已登记/已信任工作区）。"""
    require_local_or_token(request)
    root = Path(str(path or "").strip().strip('"')).expanduser()
    try:
        root = root.resolve()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"工作区路径无效：{exc}")
    _ensure_registered(root)
    return workspace_info(str(root), use_cache=not refresh)


@router.get("/workspace/branches")
def workspace_branches_endpoint(
    request: Request,
    path: str = Query(..., min_length=1, max_length=600, description="工作区目录"),
) -> dict:
    """工作区本地分支列表（供输入区分支选择器切换分支）。"""
    require_local_or_token(request)
    root = _workspace_root(path)
    return {"ok": True, **list_branches(str(root))}


@router.post("/workspace/checkout")
def workspace_checkout_endpoint(
    payload: WorkspaceCheckoutRequest,
    request: Request = None,
) -> dict:
    """切换工作区当前 Git 分支（仅本地已有分支；冲突时 409 并由 git 保留工作树）。"""
    require_local_or_token(request)
    root = _workspace_root(payload.workspace)
    try:
        result = checkout_branch(str(root), payload.branch)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, **result}


@router.get("/workspace/file")
def read_workspace_file(
    request: Request,
    workspace: str = Query(..., min_length=1, max_length=1000),
    path: str = Query(..., min_length=1, max_length=1000),
) -> dict:
    """读取工作区内单个文本文件（撤销改动前先取当前内容）。"""
    require_local_or_token(request)
    root = _workspace_root(workspace)
    target = _resolve_in_workspace(root, path)
    if not target.exists():
        return {
            "ok": True,
            "exists": False,
            "content": "",
            "resolved": str(target),
            "relative_path": _rel(root, target),
        }
    if not target.is_file():
        raise HTTPException(status_code=400, detail="目标不是文件")
    size = target.stat().st_size
    if size > _MAX_READ_BYTES:
        raise HTTPException(status_code=413, detail="文件过大（>2MB），无法在工作区接口读写")
    from ..rag.loader import decode_text_bytes

    try:
        content = decode_text_bytes(target.read_bytes())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"读取文件失败：{exc}")
    return {
        "ok": True,
        "exists": True,
        "content": content,
        "resolved": str(target),
        "relative_path": _rel(root, target),
        "size": size,
    }


@router.post("/workspace/file")
def write_workspace_file(
    payload: WorkspaceFileWrite,
    request: Request = None,
) -> dict:
    """写回工作区内文件（撤销改动）；路径必须落在工作区内。"""
    require_local_or_token(request)
    root = _workspace_root(payload.workspace)
    target = _resolve_in_workspace(root, payload.path)
    if target.exists() and target.is_dir():
        raise HTTPException(status_code=400, detail="目标是目录，不能写入")
    text = str(payload.content or "")
    if len(text.encode("utf-8")) > _MAX_READ_BYTES:
        raise HTTPException(status_code=413, detail="内容过大（>2MB），拒绝写入")
    try:
        _atomic_write(target, text)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"写入失败：{exc}")
    return {
        "ok": True,
        "resolved": str(target),
        "relative_path": _rel(root, target),
        "bytes": len(text.encode("utf-8")),
    }


@router.post("/workspace/file/delete")
def delete_workspace_file(
    payload: WorkspaceFileDelete,
    request: Request = None,
) -> dict:
    """删除工作区内文件（撤销新建文件的改动）。"""
    require_local_or_token(request)
    root = _workspace_root(payload.workspace)
    target = _resolve_in_workspace(root, payload.path)
    if target == root:
        raise HTTPException(status_code=400, detail="不能删除工作区根目录")
    if target.is_dir():
        raise HTTPException(status_code=400, detail="目标是目录，拒绝删除")
    removed = False
    if target.exists():
        try:
            target.unlink()
            removed = True
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"删除失败：{exc}")
    return {"ok": True, "removed": removed, "relative_path": _rel(root, target)}


@router.get("/workspace/files")
def list_workspace_files(
    request: Request,
    workspace: str = Query(..., min_length=1, max_length=1000),
    limit: int = Query(200, ge=1, le=500),
) -> dict:
    """列出工作区内文件（@ 候选「工作区文件」组用；跳过依赖/缓存目录）。"""
    import os

    require_local_or_token(request)
    root = _workspace_root(workspace)
    files: list[dict] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root):
        # 原地剪枝：依赖/缓存/隐藏目录不进入（避免在仓库根上递归统计巨量文件）
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in _SKIP_DIRS and not name.startswith(".")
        )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            full = Path(dirpath) / name
            try:
                rel = full.relative_to(root)
                size = full.stat().st_size
            except (OSError, ValueError):
                continue
            files.append(
                {
                    "path": str(rel).replace("\\", "/"),
                    "name": name,
                    "size": int(size),
                }
            )
            if len(files) >= limit:
                truncated = True
                break
        if truncated:
            break
    files.sort(key=lambda item: item["path"])
    return {
        "ok": True,
        "workspace": str(root),
        "files": files,
        "count": len(files),
        "truncated": truncated,
    }

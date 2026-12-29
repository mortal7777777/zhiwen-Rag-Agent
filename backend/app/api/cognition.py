"""认知库接口：索引预览、节点读写/确认、总览、技能消化任务。"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..cognition import digest as digest_mod
from ..cognition.digest import SkillDigestService
from ..cognition.render import render_cognition_blocks
from ..cognition.schema import (
    FILE_STATUSES,
    block_hash,
    canonical_block,
    canonical_node_file,
    normalize_date,
    today_str,
)
from ..cognition.store import (
    CognitionConflict,
    CognitionError,
    CognitionNotFound,
    get_store,
)
from ..config import get_settings
from ..db import get_db
from ..db.models import LearningAction
from ..learning import repository as lrepo
from ..learning.cleanup import action_revertible, action_within_revert_window
from ..learning.service import LearningService
from ..prompting import current_prompt_fragments
from ..runtime_config import effective_or

logger = logging.getLogger(__name__)

router = APIRouter(tags=["cognition"])


class DigestTriggerIn(BaseModel):
    mode: str = Field(default="changed", pattern="^(all|changed|one)$")
    name: str | None = Field(default=None, max_length=120)
    include_disabled: bool = False
    force: bool = False
    limit: int | None = Field(default=None, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)
    dry_run: bool = False


class ConfirmIn(BaseModel):
    validated_in_current_scope: bool = False
    project_dir: str | None = Field(default=None, max_length=500)


def _settings():
    return get_settings()


def _public_node(node: dict) -> dict:
    return {k: v for k, v in node.items() if not str(k).startswith("_")}


def _node_version(node: dict) -> str:
    clean = _public_node(node)
    if node.get("_kind") == "block":
        return block_hash(canonical_block(clean))
    return block_hash(canonical_node_file(clean))


def _review_after(settings, node_type: str) -> str:
    from ..runtime_config import effective_or

    days = 180
    try:
        if node_type == "preference":
            days = int(effective_or(settings, "learning_preference_review_days", 365) or 365)
        else:
            days = int(effective_or(settings, "learning_review_days", 180) or 180)
    except (TypeError, ValueError):
        pass
    return (datetime.now() + timedelta(days=max(0, days))).strftime("%Y-%m-%d")


def _version_or_409(payload: dict, *, node: dict) -> str:
    provided = payload.get("version")
    current = _node_version(node)
    if provided and str(provided) != current:
        raise HTTPException(
            status_code=409,
            detail="节点已被修改（版本不一致），请刷新后重试",
        )
    return current


@router.get("/cognition/overview")
def cognition_overview(db: Session = Depends(get_db)) -> dict:
    settings = _settings()
    store = get_store(settings)
    store.scan()
    overview = store.overview()
    # 索引预览统计（与 prepare 共用渲染器）
    index_chars = {"root_chars": 0, "methods_chars": 0, "truncated": False, "budget": 0}
    try:
        enabled_names: set[str] = set()
        enabled_skills: list[dict] = []
        try:
            from ..skills import load_prefs, scan_skills

            prefs = load_prefs(db)
            enabled_names = set(prefs.get("enabled") or [])
            scanned = list(scan_skills() or [])
            enabled_skills = [s for s in scanned if str(s.get("name") or "") in enabled_names]
        except Exception:  # noqa: BLE001
            pass
        rendered = render_cognition_blocks(
            settings,
            store,
            fragments=current_prompt_fragments(db),
            enabled_skill_names=enabled_names,
            enabled_skills=enabled_skills,
        )
        index_chars = {
            "root_chars": int(rendered.get("root_chars") or 0),
            "methods_chars": int(rendered.get("methods_chars") or 0),
            "truncated": bool(rendered.get("truncated")),
            "budget": int(rendered.get("budget") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("认知索引预览统计失败：%s", exc)
    digest_total = int(overview.get("digests") or 0)
    # P2-17：digests 统一为对象形态 {total, listed, hash_matches, enabled_skills}
    # B4：补 skill_disabled（停用技能仍 active 的 digest）与 proposed_principles 计数
    digest_info = {
        "total": digest_total,
        "listed": 0,
        "hash_matches": 0,
        "enabled_skills": 0,
        "skill_disabled": 0,
        "proposed_principles": 0,
    }
    try:
        listing = SkillDigestService(settings, store=store).list_digests(db=db)
        items = listing.get("items") or []
        health = listing.get("health") or {}
        digest_info = {
            "total": digest_total or len(items),
            "listed": len(items),
            "hash_matches": sum(1 for i in items if i.get("hash_matches")),
            "enabled_skills": sum(1 for i in items if i.get("skill_enabled")),
            "skill_disabled": int(health.get("skill_disabled") or 0),
            "proposed_principles": int(health.get("proposed_principles") or 0),
        }
    except Exception:  # noqa: BLE001
        try:
            digest_info["proposed_principles"] = lrepo.count_actions(
                db, trigger="digest", status="proposed"
            )
        except Exception:  # noqa: BLE001
            pass
    backups = {"dirs": 0, "latest": None}
    try:
        backup_root = store.meta_dir / "backups"
        if backup_root.is_dir():
            dirs = sorted([p.name for p in backup_root.iterdir() if p.is_dir()])
            backups = {"dirs": len(dirs), "latest": dirs[-1] if dirs else None}
    except OSError:
        pass
    overview.update(
        {
            "index": index_chars,
            "digests": digest_info,
            "backups": backups,
            "semantic_fallback": bool(
                effective_or(settings, "cognition_semantic_fallback", False)
            ),
            "enabled": bool(effective_or(settings, "cognition_enabled", True)),
        }
    )
    return overview


@router.get("/cognition/index")
def cognition_index(
    project_dir: str | None = Query(default=None, max_length=500),
    db: Session = Depends(get_db),
) -> dict:
    settings = _settings()
    store = get_store(settings)
    enabled_names: set[str] = set()
    enabled_skills: list[dict] = []
    try:
        from ..skills import load_prefs, scan_skills

        prefs = load_prefs(db)
        enabled_names = set(prefs.get("enabled") or [])
        scanned = list(scan_skills() or [])
        enabled_skills = [s for s in scanned if str(s.get("name") or "") in enabled_names]
    except Exception as exc:  # noqa: BLE001
        logger.debug("索引预览读取技能失败：%s", exc)
    rendered = render_cognition_blocks(
        settings,
        store,
        project_dir=project_dir,
        fragments=current_prompt_fragments(db),
        enabled_skill_names=enabled_names,
        enabled_skills=enabled_skills,
    )
    return {
        "root_text": rendered.get("root_text") or "",
        "methods_text": rendered.get("methods_text") or "",
        "methods_index": rendered.get("methods_index") or "",
        "root_chars": int(rendered.get("root_chars") or 0),
        "methods_chars": int(rendered.get("methods_chars") or 0),
        "truncated": bool(rendered.get("truncated")),
        "budget": int(rendered.get("budget") or 0),
        "version": str(rendered.get("version") or ""),
        "project_scope": str(rendered.get("project_scope") or ""),
        "injected_ids": list(rendered.get("injected_ids") or []),
        # P2-10：预览使用当前最新片段（会话锁定的旧片段版本可能不同）
        "fragments_source": "current",
    }


@router.get("/cognition/nodes")
def list_cognition_nodes(
    type: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    status: str | None = Query(default=None),
    provenance: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    settings = _settings()
    store = get_store(settings)
    return store.list_nodes(
        node_type=type,
        scope=scope,
        status=status,
        provenance=provenance,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.get("/cognition/nodes/{node_id}")
def get_cognition_node(node_id: str, db: Session = Depends(get_db)) -> dict:
    settings = _settings()
    store = get_store(settings)
    node = store.node_by_id(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="节点不存在")
    public = _public_node(node)
    version = _node_version(node)
    actions = (
        db.execute(
            select(LearningAction)
            .where(LearningAction.target_id == public["id"])
            .order_by(LearningAction.id.desc())
            .limit(20)
        )
        .scalars()
        .all()
    )
    return {
        **public,
        "content": public.get("content") or "",
        "file": node.get("_file"),
        "version": version,
        "revertible_actions": [
            lrepo.action_to_dict(a)
            for a in actions
            if a.status == "applied"
            and action_within_revert_window(a)
            and action_revertible(store, a)
        ],
        "actions": [lrepo.action_to_dict(a) for a in actions],
    }


@router.post("/cognition/nodes")
def create_cognition_node(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
) -> dict:
    settings = _settings()
    store = get_store(settings)
    raw = dict(payload or {})
    project_dir = raw.pop("project_dir", None)
    if not str(raw.get("type") or "").strip():
        raise HTTPException(status_code=400, detail="缺少节点类型 type")
    if not str(raw.get("title") or "").strip():
        raise HTTPException(status_code=400, detail="缺少 title")
    if not str(raw.get("content") or "").strip():
        raise HTTPException(status_code=400, detail="缺少正文 content")
    status = str(raw.get("status") or "active").strip()
    if status not in FILE_STATUSES:
        raise HTTPException(status_code=400, detail=f"不允许的状态：{status}")
    raw["status"] = status
    raw["origin"] = "manual"
    raw["provenance"] = str(raw.get("provenance") or "self").strip() or "self"
    raw["confidence"] = 1.0
    today = today_str()
    raw["created"] = normalize_date(raw.get("created")) or today
    raw["verified"] = today
    raw["review_after"] = _review_after(settings, str(raw.get("type") or "fact"))
    raw["source_refs"] = list(raw.get("source_refs") or []) + ["manual:ui"]
    # scope 归一（project/task 相对形式通过 LearningService 解析）
    service = LearningService(settings, store=store)
    raw["scope"] = service.resolve_scope(
        raw.get("scope"), raw.get("scope_note"), project_dir=project_dir
    )
    try:
        node, snapshot = store.add_node(raw)
    except CognitionConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except CognitionError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    action_id = None
    try:
        action_id = lrepo.insert_action(
            db,
            record_id=None,
            trigger="manual",
            action_type="node_add",
            status="applied",
            target_id=node["id"],
            payload_after=_public_node(node),
            before_snapshot=snapshot,
            reason="手动新增节点",
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("手动新增审计写入失败：%s", exc)
    current = store.node_by_id(node["id"]) or node
    return {
        "node": _public_node(node),
        "version": _node_version(current),
        "action_id": action_id,
    }


@router.patch("/cognition/nodes/{node_id}")
def update_cognition_node(
    node_id: str,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
) -> dict:
    settings = _settings()
    store = get_store(settings)
    node = store.node_by_id(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="节点不存在")
    raw = dict(payload or {})
    project_dir = raw.pop("project_dir", None)
    expected = _version_or_409(raw, node=node)
    raw.pop("version", None)
    allowed = {
        "title",
        "content",
        "context",
        "not_applicable",
        "when_to_use",
        "scope",
        "scope_note",
        "links",
        "status",
        "provenance",
        "source_refs",
    }
    changes = {k: v for k, v in raw.items() if k in allowed and v is not None}
    if "scope" in changes:
        service = LearningService(settings, store=store)
        changes["scope"] = service.resolve_scope(
            changes.get("scope"),
            changes.get("scope_note") or node.get("scope_note"),
            project_dir=project_dir,
        )
    if "status" in changes and str(changes["status"]) not in FILE_STATUSES:
        raise HTTPException(status_code=400, detail=f"不允许的状态：{changes['status']}")
    if str(changes.get("status") or "") == "active":
        changes["stale_reason"] = ""
    today = today_str()
    changes["confidence"] = 1.0
    changes["verified"] = today
    changes["review_after"] = _review_after(settings, str(node.get("type") or "fact"))
    source_refs = list(changes.get("source_refs") or node.get("source_refs") or [])
    if "manual:ui" not in source_refs:
        source_refs.append("manual:ui")
    changes["source_refs"] = source_refs
    try:
        written, snapshot, _old = store.replace_node(
            node_id, changes, expected_block_hash=expected
        )
    except CognitionConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except CognitionNotFound as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except CognitionError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    action_id = None
    try:
        action_id = lrepo.insert_action(
            db,
            record_id=None,
            trigger="manual",
            action_type="node_update",
            status="applied",
            target_id=node_id,
            payload_after=_public_node(written),
            before_snapshot=snapshot,
            reason="手动编辑节点",
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("手动编辑审计写入失败：%s", exc)
    current = store.node_by_id(node_id) or written
    return {
        "node": _public_node(written),
        "version": _node_version(current),
        "action_id": action_id,
    }


@router.post("/cognition/nodes/{node_id}/confirm")
def confirm_cognition_node(
    node_id: str,
    payload: ConfirmIn | None = None,
    db: Session = Depends(get_db),
) -> dict:
    settings = _settings()
    store = get_store(settings)
    node = store.node_by_id(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="节点不存在")
    if node.get("status") in ("archived", "superseded"):
        raise HTTPException(status_code=409, detail=f"节点状态 {node.get('status')} 不可确认")
    payload = payload or ConfirmIn()
    today = today_str()
    changes: dict = {
        "status": "active",
        "verified": today,
        "review_after": _review_after(settings, str(node.get("type") or "fact")),
        "stale_reason": "",
    }
    if payload.validated_in_current_scope:
        scope = node.get("scope") or "global"
        if payload.project_dir:
            # P2-8：确认时登记项目映射，避免 scope_for_project 临时生成的 slug 未入册
            try:
                slug = store.register_project(payload.project_dir)
            except Exception as exc:  # noqa: BLE001
                logger.debug("登记确认项目失败：%s", exc)
                slug = ""
            if slug and slug != "unspecified":
                scope = f"project:{slug}"
            else:
                scope = store.scope_for_project(payload.project_dir) or scope
        verified_in = list(node.get("verified_in") or [])
        verified_in = [v for v in verified_in if str(v.get("scope") or "") != scope]
        verified_in.append({"scope": scope, "date": today, "record_id": None})
        changes["verified_in"] = verified_in
    try:
        written, snapshot, _old = store.replace_node(node_id, changes)
    except CognitionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except CognitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    action_id = None
    try:
        action_id = lrepo.insert_action(
            db,
            record_id=None,
            trigger="manual",
            action_type="node_confirm",
            status="applied",
            target_id=node_id,
            payload_after=_public_node(written),
            before_snapshot=snapshot,
            reason="手动确认复核",
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("确认复核审计写入失败：%s", exc)
    current = store.node_by_id(node_id) or written
    return {
        "node": _public_node(written),
        "version": _node_version(current),
        "action_id": action_id,
    }


@router.post("/cognition/rebuild-index")
def rebuild_cognition_index() -> dict:
    settings = _settings()
    store = get_store(settings)
    try:
        result = store.rebuild_index()
    except CognitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, **(result or {})}


def _digest_thread(settings, *, mode, name, include_disabled, force, limit, offset, dry_run):
    try:
        store = get_store(settings)
        service = SkillDigestService(settings, store=store)
        from ..learning.repository import short_session

        with short_session() as bg_db:
            service.run(
                mode=mode,
                name=name,
                include_disabled=include_disabled,
                force=force,
                limit=limit,
                offset=offset,
                dry_run=dry_run,
                db=bg_db,
            )
    except digest_mod.DigestBusyError as exc:
        # 并发触发竞态：已有任务在跑，不覆盖正在运行的任务状态
        logger.info("技能消化任务已在运行（忽略重复触发）：%s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("后台技能消化任务失败：%s", exc)
        digest_mod.mark_job_failed(str(exc), mode=mode)


@router.post("/cognition/skills/digest")
def trigger_skill_digest(payload: DigestTriggerIn, db: Session = Depends(get_db)) -> dict:
    settings = _settings()
    if payload.mode == "one" and not str(payload.name or "").strip():
        raise HTTPException(status_code=400, detail="mode=one 需要提供技能名 name")
    if digest_mod.is_running():
        raise HTTPException(status_code=409, detail="已有技能消化任务在运行")
    job = {
        "mode": payload.mode,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "status": "starting",
    }
    thread = threading.Thread(
        target=_digest_thread,
        args=(settings,),
        kwargs={
            "mode": payload.mode,
            "name": payload.name,
            "include_disabled": payload.include_disabled,
            "force": payload.force,
            "limit": payload.limit,
            "offset": payload.offset,
            "dry_run": payload.dry_run,
        },
        name="skill-digest",
        daemon=True,
    )
    thread.start()
    return {"started": True, "job": job}


@router.get("/cognition/skills/digests")
def list_skill_digests(db: Session = Depends(get_db)) -> dict:
    settings = _settings()
    store = get_store(settings)
    service = SkillDigestService(settings, store=store)
    data = service.list_digests(db=db)
    return {
        **data,
        "running": digest_mod.is_running(),
        "report": service.last_report(),
    }

"""会话接口：列表、新建、重命名、删除、消息历史、消息级回退、导出。"""

from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .. import exporting
from ..agent import runtime_status
from ..db import get_db
from ..db import repository as repo
from ..schemas import (
    ConversationBatchIn,
    ConversationCreate,
    ConversationForkRequest,
    ConversationOut,
    ConversationSearchOut,
    ConversationUpdate,
    MessageFeedbackIn,
    MessageOut,
    RewindRequest,
)
from .agent import is_conversation_active
from .deps import get_agent_service

router = APIRouter(tags=["conversations"])


def _cognition_store():
    try:
        from ..cognition.store import get_store
        from ..config import get_settings

        return get_store(get_settings())
    except Exception:  # noqa: BLE001
        return None


@router.get("/conversations", response_model=list[ConversationOut])
def list_conversations(
    archived: int = Query(0, ge=0, le=1, description="1=只列已归档会话"),
    db: Session = Depends(get_db),
) -> list[dict]:
    """最近更新的会话列表（附带消息条数）；默认不含已归档，archived=1 看归档列表。"""
    return repo.list_conversations(db, archived=bool(archived))


@router.get("/conversations/search", response_model=list[ConversationSearchOut])
def search_conversations_endpoint(
    q: str = Query(..., min_length=1, max_length=100, description="搜索词"),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
) -> list[dict]:
    """按标题、工作区与消息正文搜索会话（最近更新优先，带命中数与片段）。"""
    return repo.search_conversations(db, q, limit=limit)


def _download(content: str, media_type: str, filename: str) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/conversations/export")
def export_all_conversations(
    format: str = Query("json", description="目前仅支持 json"),
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
) -> Response:
    """导出全部会话（JSON，含消息与来源；不含工具轨迹）。"""
    if format != "json":
        raise HTTPException(status_code=400, detail="全部会话导出仅支持 format=json")
    items = []
    for conv in repo.list_conversations(db, limit=limit):
        messages = repo.list_messages_for_export(db, conv["id"])
        items.append(exporting.conversation_payload(conv, messages))
    payload = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "conversations": items,
    }
    filename = f"zhiwen-conversations-{datetime.now():%Y%m%d-%H%M}.json"
    return _download(
        json.dumps(payload, ensure_ascii=False, indent=2),
        "application/json; charset=utf-8",
        filename,
    )


@router.get("/conversations/{conversation_id}/export")
def export_conversation(
    conversation_id: int,
    format: str = Query("md", description="md | json"),
    include_tool: int = Query(0, ge=0, le=1, description="1=包含工具/系统行与轨迹"),
    db: Session = Depends(get_db),
) -> Response:
    """导出单个会话（Markdown 或 JSON，附件下载）。"""
    conv = repo.get_conversation(db, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    messages = repo.list_messages_for_export(db, conversation_id)
    payload = exporting.conversation_payload(
        conv, messages, include_tool=bool(include_tool)
    )
    fmt = (format or "md").lower()
    if fmt == "md":
        return _download(
            exporting.conversation_markdown(payload),
            "text/markdown; charset=utf-8",
            f"conversation-{conversation_id}.md",
        )
    if fmt == "json":
        return _download(
            json.dumps(payload, ensure_ascii=False, indent=2),
            "application/json; charset=utf-8",
            f"conversation-{conversation_id}.json",
        )
    raise HTTPException(status_code=400, detail="format 仅支持 md 或 json")


@router.post("/conversations", response_model=ConversationOut)
def create_conversation(
    payload: ConversationCreate | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """新建一个空会话。"""
    title = (payload.title if payload else None) or "新对话"
    template_id = (payload.template_id if payload else None) or None
    project_dir = (payload.project_dir if payload else None) or None
    conv = repo.create_conversation(
        db, title=title, template_id=template_id, project_dir=project_dir
    )
    return {
        "id": conv.id,
        "title": conv.title,
        "template_id": conv.template_id,
        "project_dir": conv.project_dir,
        "system_prompt": conv.system_prompt,
        "prompt_bundle_hash": conv.prompt_bundle_hash,
        "prompt_locked_at": conv.prompt_locked_at,
        "forked_from_conversation_id": conv.forked_from_conversation_id,
        "forked_from_message_id": conv.forked_from_message_id,
        "parent_conversation_id": conv.parent_conversation_id,
        "handoff_kind": conv.handoff_kind,
        "handoff_status": conv.handoff_status,
        "handoff_depth": int(conv.handoff_depth or 0),
        "pinned": False,
        "archived": False,
        "archived_at": None,
        "created_at": conv.created_at,
        "updated_at": conv.updated_at,
        "message_count": 0,
    }


@router.post("/conversations/batch")
def batch_conversations(
    payload: ConversationBatchIn,
    db: Session = Depends(get_db),
    agent=Depends(get_agent_service),
) -> dict:
    """批量归档 / 取消归档 / 删除会话（二次确认在客户端；运行中的会话不删除）。"""
    ids = list(dict.fromkeys(int(i) for i in payload.ids if i is not None))
    results: list[dict] = []
    skipped_active: list[int] = []
    for cid in ids:
        conv = repo.get_conversation(db, cid)
        if conv is None:
            results.append({"id": cid, "ok": False, "error": "会话不存在"})
            continue
        if payload.action in ("archive", "unarchive"):
            repo.update_conversation(
                db, cid, archived=payload.action == "archive"
            )
            results.append({"id": cid, "ok": True})
            continue
        # delete：与单条删除一致，运行中的会话拒绝
        if is_conversation_active(cid):
            skipped_active.append(cid)
            results.append({"id": cid, "ok": False, "error": "会话正在运行"})
            continue
        try:
            from ..session_processes import interrupt_and_kill

            interrupt_and_kill(db, conv_id=cid, reason="app_quit")
        except Exception:
            pass
        if not repo.delete_conversation(db, cid, store=_cognition_store()):
            results.append({"id": cid, "ok": False, "error": "会话不存在"})
            continue
        try:
            from ..config import get_settings
            from ..conversation_reset import reset_conversation_context

            reset_conversation_context(
                db, cid, mode="delete", settings=get_settings()
            )
        except Exception:
            pass
        runtime_status.clear(cid)
        abandon = getattr(agent, "abandon_run", None)
        if callable(abandon):
            try:
                abandon(cid)
            except Exception:
                pass
        results.append({"id": cid, "ok": True})
    return {
        "ok": True,
        "action": payload.action,
        "results": results,
        "deleted": [r["id"] for r in results if r["ok"] and payload.action == "delete"],
        "skipped_active": skipped_active,
    }


@router.patch("/conversations/{conversation_id}", response_model=ConversationOut)
def update_conversation_endpoint(
    conversation_id: int,
    payload: ConversationUpdate,
    db: Session = Depends(get_db),
    agent=Depends(get_agent_service),
) -> dict:
    """更新会话：重命名 / 绑定提示词模板 / 置顶（只改传了的字段）。"""
    template_id = payload.template_id  # 0 = 切回默认模板，None = 不修改
    if template_id is not None:
        existing = repo.get_conversation(db, conversation_id)
        if existing is not None and (existing.template_id or None) != (
            template_id or None
        ):
            if template_id:
                target = repo.get_template(db, template_id)
                if target is not None and target.archived:
                    raise HTTPException(
                        status_code=409, detail="该模板已归档，不能切换过去"
                    )
            if is_conversation_active(conversation_id):
                raise HTTPException(
                    status_code=409, detail="会话正在运行，先停止后再切换模板"
                )
            try:
                pending = (
                    agent.pending_state(conversation_id)
                    if agent is not None
                    else {}
                )
            except Exception:
                pending = {}
            if pending.get("pending") or pending.get("interrupted"):
                raise HTTPException(
                    status_code=409,
                    detail="会话有挂起或未完成任务，先处理后再切换模板",
                )
    conv = repo.update_conversation(
        db,
        conversation_id,
        title=payload.title,
        template_id=template_id,
        project_dir=payload.project_dir,
        pinned=payload.pinned,
        archived=payload.archived,
    )
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {
        "id": conv.id,
        "title": conv.title,
        "template_id": conv.template_id,
        "project_dir": conv.project_dir,
        "system_prompt": conv.system_prompt,
        "prompt_bundle_hash": conv.prompt_bundle_hash,
        "prompt_locked_at": conv.prompt_locked_at,
        "forked_from_conversation_id": conv.forked_from_conversation_id,
        "forked_from_message_id": conv.forked_from_message_id,
        "parent_conversation_id": conv.parent_conversation_id,
        "handoff_kind": conv.handoff_kind,
        "handoff_status": conv.handoff_status,
        "handoff_depth": int(conv.handoff_depth or 0),
        "pinned": bool(conv.pinned),
        "archived": bool(conv.archived),
        "archived_at": conv.archived_at,
        "created_at": conv.created_at,
        "updated_at": conv.updated_at,
        "message_count": 0,
    }


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_conversation(
    conversation_id: int,
    db: Session = Depends(get_db),
    agent=Depends(get_agent_service),
) -> None:
    """删除会话及其全部消息 + 原生检查点线程（否则快照会在 sqlite 里越积越多）。"""
    if is_conversation_active(conversation_id):
        raise HTTPException(status_code=409, detail="会话正在运行，先停止后再删除")
    try:
        from ..session_processes import interrupt_and_kill

        interrupt_and_kill(db, conv_id=conversation_id, reason="app_quit")
    except Exception:
        pass
    if not repo.delete_conversation(db, conversation_id, store=_cognition_store()):
        raise HTTPException(status_code=404, detail="会话不存在")
    try:
        from ..config import get_settings
        from ..conversation_reset import reset_conversation_context

        reset_conversation_context(
            db, conversation_id, mode="delete", settings=get_settings()
        )
    except Exception:
        pass
    runtime_status.clear(conversation_id)
    abandon = getattr(agent, "abandon_run", None)
    if callable(abandon):
        try:
            abandon(conversation_id)
        except Exception:
            pass


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=list[MessageOut],
)
def list_messages(conversation_id: int, db: Session = Depends(get_db)) -> list[dict]:
    """加载某个会话的全部历史消息。"""
    if repo.get_conversation(db, conversation_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return repo.list_messages(db, conversation_id)


@router.post(
    "/conversations/{conversation_id}/fork",
    response_model=ConversationOut,
)
def fork_conversation_endpoint(
    conversation_id: int,
    payload: ConversationForkRequest,
    db: Session = Depends(get_db),
) -> dict:
    """会话级分支：复制目标消息（含）之前的消息到新会话（6.9）。

    保留模板/工作区/提示词锁，重置滚动摘要；不复制原生检查点。运行中的
    会话拒绝分支（本轮消息尚未落库，复制出来的前缀不完整）。
    """
    conv = repo.get_conversation(db, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if repo.get_message(db, conversation_id, payload.message_id) is None:
        raise HTTPException(status_code=404, detail="消息不存在或不属于该会话")
    if is_conversation_active(conversation_id):
        raise HTTPException(status_code=409, detail="会话正在运行，先停止后再分支")
    forked = repo.fork_conversation(db, conversation_id, payload.message_id)
    if forked is None:
        raise HTTPException(status_code=404, detail="消息不存在或不属于该会话")
    new_conv = forked["conversation"]
    try:
        from ..conversation_reset import reset_conversation_context

        # 新分支初始化也走统一入口（清残留派生状态；不复制源会话的
        # 滚动摘要/轨迹摘要/todos/挂起快照，前缀与源会话字节一致）
        reset_conversation_context(db, new_conv.id, mode="fork")
    except Exception as exc:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning("分支会话初始化清理失败：%s", exc)
    return {
        "id": new_conv.id,
        "title": new_conv.title,
        "template_id": new_conv.template_id,
        "project_dir": new_conv.project_dir,
        "system_prompt": new_conv.system_prompt,
        "prompt_bundle_hash": new_conv.prompt_bundle_hash,
        "prompt_locked_at": new_conv.prompt_locked_at,
        "forked_from_conversation_id": new_conv.forked_from_conversation_id,
        "forked_from_message_id": new_conv.forked_from_message_id,
        "parent_conversation_id": new_conv.parent_conversation_id,
        "handoff_kind": new_conv.handoff_kind,
        "handoff_status": new_conv.handoff_status,
        "handoff_depth": int(new_conv.handoff_depth or 0),
        "pinned": bool(new_conv.pinned),
        "archived": bool(new_conv.archived),
        "archived_at": new_conv.archived_at,
        "created_at": new_conv.created_at,
        "updated_at": new_conv.updated_at,
        "message_count": int(forked["message_count"]),
    }


@router.put("/messages/{message_id}/feedback")
def set_message_feedback_endpoint(
    message_id: int,
    payload: MessageFeedbackIn,
    db: Session = Depends(get_db),
) -> dict:
    """回答质量反馈（👍/👎 + 可选原因；rating=0 撤销）。"""
    from ..db.models import Message

    msg = db.get(Message, message_id)
    if msg is None:
        raise HTTPException(status_code=404, detail="消息不存在")
    if msg.role != "assistant":
        raise HTTPException(status_code=400, detail="只能对助手回答反馈")
    from ..learning.feedback import set_message_feedback_with_learning

    runs = repo.run_summaries_by_message(db, [message_id])
    run_id = (runs.get(message_id) or {}).get("id")
    result = set_message_feedback_with_learning(
        db,
        conversation_id=int(msg.conversation_id),
        message_id=int(message_id),
        rating=int(payload.rating),
        reason=payload.reason or "",
        run_id=run_id,
    )
    return {
        "ok": True,
        "feedback": result.get("feedback") if payload.rating else None,
        "learning": result.get("learning"),
        "cancelled": int(result.get("cancelled") or 0),
    }


@router.post("/conversations/{conversation_id}/rewind")
def rewind_conversation(
    conversation_id: int,
    payload: RewindRequest,
    db: Session = Depends(get_db),
    agent=Depends(get_agent_service),
) -> dict:
    """消息级回退：删除该消息及其之后的全部消息（类 Claude Code rewind）。

    同时清理附属状态，保证回退干净：
    - 滚动摘要若覆盖了被删消息 → 重置（防摘要残留旧内容）；
    - 该会话的任务清单（todos）清空；
    - 原生检查点线程删除（防止恢复到已回退的状态）。
    """
    conv = repo.get_conversation(db, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if is_conversation_active(conversation_id):
        raise HTTPException(status_code=409, detail="会话正在运行，先停止后再回退")
    target = repo.get_message(db, conversation_id, payload.message_id)
    if target is None:
        raise HTTPException(status_code=404, detail="消息不存在或不属于该会话")
    removed = repo.delete_messages_from(
        db, conversation_id, payload.message_id, store=_cognition_store()
    )
    # 统一清理入口（P2-13）：条件重置滚动摘要 + todos + 轨迹摘要 + 挂起快照
    # + 工具面基线 + 待投递进程通知 + 交接 recap（不再在各处手写子集）
    from ..conversation_reset import reset_conversation_context

    reset = reset_conversation_context(
        db, conversation_id, mode="rewind", ref_id=payload.message_id
    )
    summary_reset = bool(reset.get("summary_reset"))
    abandon = getattr(agent, "abandon_run", None)
    if callable(abandon):
        try:
            abandon(conversation_id)
        except Exception:
            pass
    return {
        "conversation_id": conversation_id,
        "message_id": payload.message_id,
        "removed": removed,
        "summary_reset": summary_reset,
        "rewound_content": target.get("content") or "",
    }

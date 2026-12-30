"""会话与消息数据访问。"""

from __future__ import annotations

import logging
import re
from datetime import datetime

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import Session

from ..models import (
    AgentRun,
    AppMeta,
    Conversation,
    LearningAction,
    LearningRecord,
    Message,
    MessageFeedback,
)
from ..sanitize import sanitize_sources, sanitize_token_usage, truncate_tool_trace
from .common import _json_dumps, _json_loads

logger = logging.getLogger(__name__)


def create_conversation(
    db: Session,
    title: str = "新对话",
    system_prompt: str | None = None,
    template_id: int | None = None,
    project_dir: str | None = None,
) -> Conversation:
    conv = Conversation(
        title=title,
        system_prompt=system_prompt,
        template_id=template_id,
        project_dir=project_dir,
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def _visible_message_condition():
    """与 list_messages 的展示过滤一致：只算用户/助手可见行。

    排除 tool/system 行与 assistant 的工具调用标记行（{"__tool_calls__"...}），
    否则会话列表的「消息数」会把 D 块注入和工具轮也算进去而明显偏大。
    """
    return and_(
        Message.role.notin_(("tool", "system")),
        func.coalesce(func.ltrim(Message.content), "").notlike(
            '{"__tool_calls__"%'
        ),
    )


def _visible_message_count_column():
    """按会话统计可见消息数的相关子查询列（list_conversations 用）。"""
    return (
        select(func.count(Message.id))
        .where(Message.conversation_id == Conversation.id)
        .where(_visible_message_condition())
        .correlate(Conversation)
        .scalar_subquery()
    )


def list_conversations(
    db: Session, limit: int = 200, archived: bool | None = False
) -> list[dict]:
    """置顶组最前，组内按最近更新排序，附带可见消息条数（不含工具/系统行）。

    archived=False（默认）只看未归档；True 只看归档；None 不过滤。
    """
    query = select(
        Conversation,
        _visible_message_count_column().label("message_count"),
    ).order_by(Conversation.pinned.desc(), Conversation.updated_at.desc())
    if archived is True:
        query = query.where(Conversation.archived.is_(True))
    elif archived is False:
        query = query.where(
            or_(Conversation.archived.is_(False), Conversation.archived.is_(None))
        )
    rows = db.execute(query.limit(limit)).all()
    return [
        {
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
            "message_count": int(count or 0),
        }
        for conv, count in rows
    ]


def get_conversation(db: Session, conversation_id: int) -> Conversation | None:
    return db.get(Conversation, conversation_id)


def _like_pattern(query: str) -> str:
    """转义 LIKE 通配符，搜索词按字面量匹配。"""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _snippet(text: str, query: str, radius: int = 40) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    if not flat:
        return ""
    index = flat.lower().find(query.lower())
    if index < 0:
        preview = flat[: radius * 2]
        return preview + ("…" if len(flat) > len(preview) else "")
    start = max(0, index - radius)
    end = min(len(flat), index + len(query) + radius)
    return (
        ("…" if start > 0 else "")
        + flat[start:end]
        + ("…" if end < len(flat) else "")
    )


def _workspace_name(path: str) -> str:
    trimmed = str(path or "").rstrip("\\/")
    index = max(trimmed.rfind("\\"), trimmed.rfind("/"))
    return trimmed[index + 1 :] if index >= 0 else trimmed


def _workspace_matches(path: str, text: str, names_map: dict | None = None) -> bool:
    """工作区搜索命中：默认文件夹名或用户设置的正式名称（大小写不敏感）。"""
    needle = str(text or "").strip().lower()
    if not needle:
        return False
    raw = str(path or "").strip()
    if not raw:
        return False
    if needle in _workspace_name(raw).lower():
        return True
    if names_map:
        try:
            from ...workspace_names import resolved_workspace_name

            if needle in resolved_workspace_name(raw, names_map).lower():
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def search_conversations(
    db: Session, query: str, limit: int = 20, include_archived: bool = False
) -> list[dict]:
    """按标题、工作区目录名、消息正文搜索会话（最近更新优先），带命中数与片段。"""
    text = (query or "").strip()
    if not text:
        return []
    pattern = _like_pattern(text)

    counts = (
        select(Message.conversation_id, func.count(Message.id).label("message_count"))
        .where(_visible_message_condition())
        .group_by(Message.conversation_id)
        .subquery()
    )
    hits = (
        select(
            Message.conversation_id.label("conversation_id"),
            func.count(Message.id).label("hit_count"),
            func.min(Message.id).label("first_hit_id"),
        )
        .where(Message.role.in_(("user", "assistant")))
        .where(Message.content.like(pattern, escape="\\"))
        .group_by(Message.conversation_id)
        .subquery()
    )
    # 只按目录名（basename）或自定义正式名称匹配工作区：整条路径里常含工程名，
    # 会把同工程所有会话都带出来（例如路径里的 Python 命中所有会话）。
    try:
        from ...workspace_names import load_names_map

        names_map = load_names_map(db)
    except Exception:  # noqa: BLE001
        names_map = {}
    workspace_paths = [
        path
        for path in db.execute(
            select(Conversation.project_dir)
            .where(Conversation.project_dir.is_not(None))
            .distinct()
        ).scalars()
        if _workspace_matches(path, text, names_map)
    ]
    conditions = [
        Conversation.title.like(pattern, escape="\\"),
        hits.c.conversation_id.is_not(None),
    ]
    if workspace_paths:
        conditions.append(Conversation.project_dir.in_(workspace_paths))
    query_stmt = select(
        Conversation,
        func.coalesce(counts.c.message_count, 0),
        func.coalesce(hits.c.hit_count, 0),
        hits.c.first_hit_id,
    ).outerjoin(counts, counts.c.conversation_id == Conversation.id).outerjoin(
        hits, hits.c.conversation_id == Conversation.id
    )
    if not include_archived:
        query_stmt = query_stmt.where(
            or_(Conversation.archived.is_(False), Conversation.archived.is_(None))
        )
    rows = db.execute(
        query_stmt.where(or_(*conditions))
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .limit(limit)
    ).all()

    out: list[dict] = []
    for conv, message_count, hit_count, first_hit_id in rows:
        snippet = ""
        if first_hit_id is not None:
            content = db.execute(
                select(Message.content).where(Message.id == first_hit_id)
            ).scalar_one_or_none()
            snippet = _snippet(content or "", text)
        out.append(
            {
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
                "message_count": int(message_count or 0),
                "match_count": int(hit_count or 0),
                "snippet": snippet,
            }
        )
    return out


def rename_conversation(db: Session, conversation_id: int, title: str) -> Conversation | None:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return None
    conv.title = title.strip()[:200] or "新对话"
    db.commit()
    db.refresh(conv)
    return conv


def update_conversation(
    db: Session,
    conversation_id: int,
    *,
    title: str | None = None,
    template_id: int | None = None,
    project_dir: str | None = None,
    pinned: bool | None = None,
    archived: bool | None = None,
) -> Conversation | None:
    """更新会话字段（标题 / 绑定的模板 / 工作目录 / 置顶 / 归档）。template_id=None 表示清空绑定。"""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return None
    if title is not None:
        conv.title = title.strip()[:200] or "新对话"
    if pinned is not None:
        conv.pinned = bool(pinned)
    if archived is not None:
        conv.archived = bool(archived)
        conv.archived_at = datetime.now() if conv.archived else None
    if template_id is not None:
        # 0 = 切回默认模板（清空绑定）；None = 不修改。换模板后清空旧锁，
        # 下一次运行由 resolver 重新锁定新模板的最新版本。
        new_template_id = template_id or None
        if new_template_id != conv.template_id:
            conv.template_id = new_template_id
            conv.prompt_bundle = None
            conv.prompt_bundle_hash = None
            conv.prompt_locked_at = None
    if project_dir is not None:
        conv.project_dir = project_dir.strip()[:500] or None
    db.commit()
    db.refresh(conv)
    return conv


def delete_conversation(db: Session, conversation_id: int, *, store=None) -> bool:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return False
    try:
        from ...learning.cleanup import cleanup_conversation_learning

        cleanup_conversation_learning(db, int(conversation_id), store=store)
    except Exception as exc:  # noqa: BLE001 - 清理失败不阻断删除
        logger.warning("清理会话学习数据失败：%s", exc)
    db.delete(conv)
    db.commit()
    return True


def list_messages(
    db: Session,
    conversation_id: int,
    limit: int = 200,
) -> list[dict]:
    # 展示过滤必须在 LIMIT 之前完成：工具轮密集的会话里，先取 200 行再过滤
    # 会让窗口内的可见消息越过滤越少，早期用户消息永久不可见。
    rows = (
        db.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .where(Message.role.notin_(("tool", "system")))
            .where(
                func.coalesce(func.ltrim(Message.content), "").notlike(
                    '{"__tool_calls__"%'
                )
            )
            .order_by(Message.id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    ids = [msg.id for msg in rows]
    runs: dict[int, dict] = {}
    feedback: dict[int, dict] = {}
    if ids:
        run_rows = (
            db.execute(
                select(AgentRun)
                .where(AgentRun.message_id.in_(ids))
                .order_by(AgentRun.id.asc())
            )
            .scalars()
            .all()
        )
        for run in run_rows:
            if run.message_id is not None:
                usage = _json_loads(run.token_usage)
                runs[int(run.message_id)] = {
                    "id": run.id,
                    "message_id": run.message_id,
                    "status": run.status,
                    "latency_ms": int(run.latency_ms or 0),
                    "created_at": run.created_at,
                    "token_usage": usage if isinstance(usage, dict) else {},
                }
        fb_rows = (
            db.execute(
                select(MessageFeedback).where(MessageFeedback.message_id.in_(ids))
            )
            .scalars()
            .all()
        )
        for fb in fb_rows:
            feedback[int(fb.message_id)] = {
                "rating": int(fb.rating or 0),
                "reason": fb.reason or "",
                "run_id": fb.run_id,
                "updated_at": fb.updated_at,
            }
    # 每条助手消息附最近一条学习记录摘要（一次 IN 查询，避免 N+1）
    learning: dict[int, dict] = {}
    if ids:
        try:
            rec_rows = (
                db.execute(
                    select(LearningRecord)
                    .where(LearningRecord.message_id.in_(ids))
                    .order_by(LearningRecord.id.asc())
                )
                .scalars()
                .all()
            )
            latest_by_msg: dict[int, LearningRecord] = {}
            for rec in rec_rows:
                if rec.message_id is not None:
                    latest_by_msg[int(rec.message_id)] = rec
            if latest_by_msg:
                rec_ids = [int(r.id) for r in latest_by_msg.values()]
                act_rows = (
                    db.execute(
                        select(LearningAction)
                        .where(LearningAction.record_id.in_(rec_ids))
                        .order_by(LearningAction.id.asc())
                    )
                    .scalars()
                    .all()
                )
                acts_by_rec: dict[int, list[LearningAction]] = {}
                for act in act_rows:
                    if act.record_id is not None:
                        acts_by_rec.setdefault(int(act.record_id), []).append(act)
                for mid, rec in latest_by_msg.items():
                    acts = acts_by_rec.get(int(rec.id), [])
                    learning[mid] = {
                        "record_id": int(rec.id),
                        "id": int(rec.id),
                        "status": rec.status,
                        "trigger": rec.trigger,
                        "question": rec.question,
                        "answer": rec.answer,
                        "summary": rec.summary,
                        "epoch": int(rec.epoch or 1),
                        "rating": rec.rating,
                        "reason": rec.reason,
                        "applied_count": sum(1 for a in acts if a.status == "applied"),
                        "actions": [
                            {
                                "id": int(a.id),
                                "action_type": a.action_type,
                                "status": a.status,
                                "target_id": a.target_id,
                                "reason": a.reason,
                                "trigger": a.trigger,
                                "error": a.error,
                            }
                            for a in acts
                        ],
                    }
        except Exception as exc:  # noqa: BLE001 - 学习表缺失不影响消息加载
            logger.debug("加载消息学习摘要失败：%s", exc)
            learning = {}
    ordered = list(reversed(rows))
    return [
        {
            "id": msg.id,
            "conversation_id": msg.conversation_id,
            "role": msg.role,
            "content": msg.content,
            # user 行的 tool_trace 可能是内部图片引用元数据（_user_images），
            # 不向前端消息列表暴露
            "tool_trace": (
                None if msg.role == "user" else _json_loads(msg.tool_trace)
            ),
            "sources": _json_loads(msg.sources),
            "run": runs.get(msg.id),
            "feedback": feedback.get(msg.id),
            "learning": learning.get(msg.id),
            "created_at": msg.created_at,
        }
        for msg in ordered
    ]


def list_assistant_sources(
    db: Session,
    conversation_id: int,
    limit: int = 100,
) -> list[list[dict]]:
    """按时间顺序返回最近 limit 条带来源的 assistant 消息的 sources。

    finalize 用它把正文引用到、但本轮没有产出的历史来源补进消息来源列表：
    引用编号跨轮持续递增后，历史回答里的 [n] 仍指向同一来源，但上一轮的
    sources 不在本 run 的 state["sources"] 里（该字段每轮只存本轮来源）。
    只取 sources 列，避免把工具行/正文一起读出来。
    """
    rows = (
        db.execute(
            select(Message.sources)
            .where(Message.conversation_id == conversation_id)
            .where(Message.role == "assistant")
            .where(Message.sources.isnot(None))
            .order_by(Message.id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    out: list[list[dict]] = []
    for raw in reversed(rows):
        data = _json_loads(raw)
        if isinstance(data, list):
            out.append(data)
    return out


def max_source_index(
    db: Session,
    conversation_id: int,
    limit: int = 100,
) -> int:
    """会话历史里已用过的最大引用编号（fork / 检查点丢失后编号接续用）。

    新分支复制历史消息（含 sources），检查点却是空的；若编号从 0 重来，
    模型沿用历史回答里的 [n] 会再次撞号。prepare 在 state 缺 counter 时
    用它把编号器直接续到历史最大值之后。
    """
    best = 0
    for items in list_assistant_sources(db, conversation_id, limit=limit):
        for item in items:
            try:
                best = max(best, int(item.get("index") or 0))
            except (TypeError, ValueError):
                continue
    return best


def get_message(db: Session, conversation_id: int, message_id: int) -> dict | None:
    """按 (会话, 消息 id) 直接取一条消息（rewind 用，不再拉时间窗口）。"""
    msg = db.get(Message, message_id)
    if msg is None or msg.conversation_id != conversation_id:
        return None
    return {
        "id": msg.id,
        "role": msg.role,
        "content": msg.content,
    }


def add_message(
    db: Session,
    conversation_id: int,
    role: str,
    content: str,
    tool_trace: list | None = None,
    sources: list | None = None,
) -> Message:
    msg = Message(
        conversation_id=conversation_id,
        role=role,
        content=content,
        tool_trace=_json_dumps(truncate_tool_trace(tool_trace)),
        sources=_json_dumps(sanitize_sources(sources)),
    )
    db.add(msg)
    # 顺手刷新会话排序
    conv = db.get(Conversation, conversation_id)
    if conv is not None:
        conv.updated_at = datetime.now()
    db.commit()
    db.refresh(msg)
    return msg


def update_message_contents(db: Session, updates: dict[int, str]) -> None:
    """批量改写消息正文（上下文折叠用；单事务提交，空输入直接返回）。"""
    if not updates:
        return
    for message_id, content in updates.items():
        db.execute(
            update(Message)
            .where(Message.id == int(message_id))
            .values(content=str(content))
        )
    db.commit()


def load_history_messages(
    db: Session,
    conversation_id: int,
    limit: int = 20,
) -> list[dict]:
    """加载最近 N 条消息（按时间正序），供 Agent 作为上下文。"""
    rows = (
        db.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [
        {"role": msg.role, "content": msg.content}
        for msg in reversed(rows)
    ]


def list_messages_with_id(
    db: Session,
    conversation_id: int,
    limit: int = 500,
) -> list[dict]:
    """按时间正序返回消息（含 id），用于滚动摘要等场景。"""
    rows = (
        db.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.id.asc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "tool_trace": msg.tool_trace,
        }
        for msg in rows
    ]


def list_messages_for_export(
    db: Session,
    conversation_id: int,
    limit: int = 5000,
) -> list[dict]:
    """导出用：按 id 升序返回全部角色消息（含时间、来源与工具轨迹）。"""
    rows = (
        db.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.id.asc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "tool_trace": msg.tool_trace,
            "sources": msg.sources,
            "created_at": msg.created_at,
        }
        for msg in rows
    ]


def get_messages_by_ids(db: Session, message_ids: list[int]) -> list[dict]:
    """按 id 批量取消息（时间线/回滚重建历史前缀用），保持 id 升序。"""
    if not message_ids:
        return []
    rows = (
        db.execute(
            select(Message)
            .where(Message.id.in_(message_ids))
            .order_by(Message.id.asc())
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "tool_trace": msg.tool_trace,
        }
        for msg in rows
    ]


def get_summary_state(db: Session, conversation_id: int) -> tuple[str | None, int]:
    """返回 (会话滚动摘要, 已纳入摘要的最大消息 id)。"""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return None, 0
    return conv.summary, conv.summary_up_to_id or 0


def save_summary(
    db: Session,
    conversation_id: int,
    summary: str,
    up_to_id: int,
) -> None:
    """保存滚动摘要并记录进度。"""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return
    conv.summary = summary
    conv.summary_up_to_id = up_to_id
    db.commit()


def clear_messages(db: Session, conversation_id: int) -> None:
    """清空某个会话的全部消息（用于 LangChain 记忆的 clear()）。"""
    db.execute(
        delete(Message).where(Message.conversation_id == conversation_id)
    )
    db.commit()


def clear_summary(db: Session, conversation_id: int) -> None:
    """清空滚动摘要与进度（时间线回滚后旧摘要覆盖的是已删除的消息）。"""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return
    conv.summary = None
    conv.summary_up_to_id = 0
    db.commit()


def list_message_rows_up_to(
    db: Session,
    conversation_id: int,
    message_id: int,
    limit: int = 5000,
) -> list[Message]:
    """会话中 id <= message_id 的全部消息行（含 tool/system 行，按 id 升序）。

    fork 专用：必须包含工具轮（assistant tool_calls 行与 tool 行），否则新
    会话从 MySQL 重建历史时缺行，与源会话实际发送的消息链不再逐字节一致。
    """
    return list(
        db.execute(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.id <= message_id,
            )
            .order_by(Message.id.asc())
            .limit(limit)
        ).scalars()
    )


def fork_conversation(
    db: Session,
    conversation_id: int,
    message_id: int,
    title_suffix: str = "（分支）",
) -> dict | None:
    """从指定消息（含）之前复制出一个新会话。

    保留模板/工作区/提示词锁（提示词字节一致才可能继续命中 provider 前缀
    缓存）；滚动摘要因消息 id 全部变化而失效，重置为空。不复制原生检查点：
    检查点线程与 conv id 绑定，新会话下一轮由 MySQL 重建历史。
    """
    source = db.get(Conversation, conversation_id)
    if source is None:
        return None
    target = db.get(Message, message_id)
    if target is None or target.conversation_id != conversation_id:
        return None
    rows = list_message_rows_up_to(db, conversation_id, message_id)
    if not rows:
        return None
    suffix = title_suffix or ""
    base = (source.title or "新对话").strip() or "新对话"
    title = (base[: max(0, 200 - len(suffix))] + suffix)[:200]
    conv = Conversation(
        title=title,
        system_prompt=source.system_prompt,
        template_id=source.template_id,
        project_dir=source.project_dir,
        prompt_bundle=source.prompt_bundle,
        prompt_bundle_hash=source.prompt_bundle_hash,
        prompt_locked_at=source.prompt_locked_at,
        # 只记直接来源（fork 的 fork 指向上一个分支，不追溯根）
        forked_from_conversation_id=source.id,
        forked_from_message_id=message_id,
        # 会话树：fork 与 handoff 共用 parent 字段；fork 不参与活跃交接计数
        parent_conversation_id=source.id,
        handoff_kind="fork",
        handoff_depth=int(source.handoff_depth or 0) + 1,
    )
    db.add(conv)
    db.flush()
    # 原样复制 JSON 列（不再 sanitize/truncate）：源行入库时已处理过，
    # 二次序列化会改变字节，破坏"与源会话前缀一致"的前提。
    db.add_all(
        [
            Message(
                conversation_id=conv.id,
                role=row.role,
                content=row.content,
                tool_trace=row.tool_trace,
                sources=row.sources,
            )
            for row in rows
        ]
    )
    db.commit()
    db.refresh(conv)
    return {"conversation": conv, "message_count": len(rows)}


def delete_messages_from(
    db: Session,
    conversation_id: int,
    message_id: int,
    inclusive: bool = True,
    *,
    store=None,
) -> int:
    """删除会话中 id >=（inclusive=True）或 > 该 id 的全部消息（消息级回退）。

    返回删除条数；顺带刷新会话 updated_at 保持列表排序正确。
    """
    cond = Message.id >= message_id if inclusive else Message.id > message_id
    boundary = int(message_id) if inclusive else int(message_id) + 1
    try:
        from ...learning.cleanup import cleanup_rewind_learning

        cleanup_rewind_learning(db, int(conversation_id), boundary, store=store)
    except Exception as exc:  # noqa: BLE001 - 清理失败不阻断回退
        logger.warning("清理回退学习数据失败：%s", exc)
    result = db.execute(
        delete(Message).where(Message.conversation_id == conversation_id, cond)
    )
    conv = db.get(Conversation, conversation_id)
    if conv is not None:
        conv.updated_at = datetime.now()
    db.commit()
    return int(result.rowcount or 0)


def reset_summary_if_stale(
    db: Session, conversation_id: int, boundary_id: int
) -> bool:
    """回退边界早于摘要进度时重置滚动摘要（防止摘要残留已删除消息的内容）。

    摘要覆盖到 summary_up_to_id，若该进度超过回退边界，说明摘要里
    含有被删除消息的内容——直接清空，下次压缩时重新生成。
    """
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return False
    if (conv.summary_up_to_id or 0) >= boundary_id and conv.summary:
        conv.summary = None
        conv.summary_up_to_id = 0
        db.commit()
        return True
    return False


# ---------------- 会话交接（handoff） ----------------

HANDOFF_ACTIVE_STATUSES = ("queued", "running", "waiting_approval")
HANDOFF_FINAL_STATUSES = ("done", "failed", "cancelled")
HANDOFF_RECAP_LIMIT = 4000


def create_handoff_child(
    db: Session,
    parent: Conversation,
    title: str,
    brief: str,
    *,
    kind: str = "task",
    depth: int | None = None,
) -> Conversation:
    """创建交接子会话：继承父会话的模板/工作区/提示词锁，不复制消息与检查点。"""
    conv = Conversation(
        title=(title or "交接任务").strip()[:200] or "交接任务",
        system_prompt=parent.system_prompt,
        template_id=parent.template_id,
        project_dir=parent.project_dir,
        prompt_bundle=parent.prompt_bundle,
        prompt_bundle_hash=parent.prompt_bundle_hash,
        prompt_locked_at=parent.prompt_locked_at,
        parent_conversation_id=parent.id,
        handoff_kind=kind,
        handoff_status="queued",
        handoff_brief=(brief or "")[:8000],
        handoff_depth=int(depth if depth is not None else (parent.handoff_depth or 0) + 1),
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


def attach_handoff_to_conversation(
    db: Session,
    conv_id: int,
    parent: Conversation,
    brief: str,
    *,
    depth: int | None = None,
) -> Conversation | None:
    """把已 fork 出的会话标记为交接子会话（carry_history=true 的路径）。"""
    conv = db.get(Conversation, conv_id)
    if conv is None:
        return None
    conv.parent_conversation_id = parent.id
    conv.handoff_kind = "task"
    conv.handoff_status = "queued"
    conv.handoff_brief = (brief or "")[:8000]
    conv.handoff_depth = int(
        depth if depth is not None else (parent.handoff_depth or 0) + 1
    )
    db.commit()
    db.refresh(conv)
    return conv


def latest_message_id(db: Session, conversation_id: int) -> int | None:
    """会话最后一条消息 id（carry_history 交接用最后一条做 fork 边界）。"""
    return db.execute(
        select(func.max(Message.id)).where(
            Message.conversation_id == conversation_id
        )
    ).scalar_one_or_none()


def get_handoff_child(db: Session, conv_id: int) -> Conversation | None:
    conv = db.get(Conversation, conv_id)
    if conv is None or conv.handoff_kind != "task":
        return None
    return conv


def list_handoff_children(db: Session, parent_id: int) -> list[Conversation]:
    return list(
        db.execute(
            select(Conversation)
            .where(
                Conversation.parent_conversation_id == parent_id,
                Conversation.handoff_kind == "task",
            )
            .order_by(Conversation.created_at.asc())
        )
        .scalars()
        .all()
    )


def list_handoff_status(db: Session, parent_id: int) -> list[dict]:
    return [
        {
            "conversation_id": conv.id,
            "title": conv.title,
            "status": conv.handoff_status,
            "depth": int(conv.handoff_depth or 0),
            "brief": conv.handoff_brief or "",
            "recap": conv.handoff_recap or "",
            "collected_at": conv.handoff_collected_at,
            "completed_at": conv.handoff_completed_at,
        }
        for conv in list_handoff_children(db, parent_id)
    ]


def count_active_children(db: Session, parent_id: int) -> int:
    return int(
        db.execute(
            select(func.count())
            .select_from(Conversation)
            .where(
                Conversation.parent_conversation_id == parent_id,
                Conversation.handoff_kind == "task",
                Conversation.handoff_status.in_(HANDOFF_ACTIVE_STATUSES),
            )
        ).scalar_one()
        or 0
    )


def root_conversation_id(db: Session, conv_id: int) -> int:
    """沿 parent_conversation_id 上溯到根（防脏数据成环）。"""
    seen: set[int] = set()
    current: int | None = conv_id
    while current is not None and current not in seen:
        seen.add(current)
        conv = db.get(Conversation, current)
        if conv is None or conv.parent_conversation_id is None:
            return current
        current = conv.parent_conversation_id
    return int(current if current is not None else conv_id)


def count_active_in_root(db: Session, root_id: int) -> int:
    """统计一棵会话树里所有活跃交接（跨层），用于每根活跃总数上限。"""
    rows = db.execute(
        select(
            Conversation.id,
            Conversation.parent_conversation_id,
            Conversation.handoff_status,
            Conversation.handoff_kind,
        )
    ).all()
    children: dict[int, list[tuple[int, str | None, str | None]]] = {}
    for conv_id, parent_id, status, kind in rows:
        if parent_id is not None:
            children.setdefault(parent_id, []).append((conv_id, status, kind))
    total = 0
    stack = [root_id]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        for child_id, status, kind in children.get(current, []):
            if kind == "task" and status in HANDOFF_ACTIVE_STATUSES:
                total += 1
            stack.append(child_id)
    return total


def set_handoff_status(
    db: Session,
    conv_id: int,
    status: str,
    *,
    recap: str | None = None,
    run_id: int | None = None,
) -> bool:
    conv = db.get(Conversation, conv_id)
    if conv is None or conv.handoff_kind != "task":
        return False
    conv.handoff_status = status
    if recap is not None:
        conv.handoff_recap = (recap or "")[:HANDOFF_RECAP_LIMIT]
    if run_id is not None:
        conv.handoff_run_id = run_id
    if status in HANDOFF_FINAL_STATUSES:
        conv.handoff_completed_at = datetime.now()
    elif status in HANDOFF_ACTIVE_STATUSES:
        conv.handoff_completed_at = None
    db.commit()
    return True


def clear_handoff_recap(db: Session, conversation_id: int) -> bool:
    """清除交接回执（rewind / 回滚后旧 recap 与已回退消息矛盾）。"""
    conv = db.get(Conversation, conversation_id)
    if conv is None or conv.handoff_kind != "task" or not conv.handoff_recap:
        return False
    conv.handoff_recap = None
    db.commit()
    return True


def mark_handoff_collected(db: Session, conv_id: int) -> bool:
    conv = db.get(Conversation, conv_id)
    if conv is None or conv.handoff_kind != "task":
        return False
    conv.handoff_collected_at = datetime.now()
    db.commit()
    return True


# ---------------- 回答质量反馈（2026-12-18） ----------------


def get_message_feedback(db: Session, message_id: int) -> dict | None:
    row = db.execute(
        select(MessageFeedback).where(MessageFeedback.message_id == int(message_id))
    ).scalar_one_or_none()
    if row is None:
        return None
    return {
        "message_id": row.message_id,
        "conversation_id": row.conversation_id,
        "run_id": row.run_id,
        "rating": int(row.rating or 0),
        "reason": row.reason or "",
        "updated_at": row.updated_at,
    }


def feedback_by_run_ids(db: Session, run_ids: list[int] | set[int]) -> dict[int, dict]:
    """按 run_id 批量取回答质量反馈（运行记录/回放展示用）。"""
    ids = [int(i) for i in (run_ids or []) if i is not None]
    if not ids:
        return {}
    rows = (
        db.execute(select(MessageFeedback).where(MessageFeedback.run_id.in_(ids)))
        .scalars()
        .all()
    )
    out: dict[int, dict] = {}
    for row in rows:
        if row.run_id is None:
            continue
        out[int(row.run_id)] = {
            "message_id": row.message_id,
            "rating": int(row.rating or 0),
            "reason": row.reason or "",
            "updated_at": row.updated_at,
        }
    return out


def save_message_feedback(
    db: Session,
    *,
    conversation_id: int,
    message_id: int,
    rating: int,
    reason: str | None = None,
    run_id: int | None = None,
) -> dict:
    """新建/更新一条消息反馈；rating=0 表示撤销反馈（删除行）。"""
    row = db.execute(
        select(MessageFeedback).where(MessageFeedback.message_id == int(message_id))
    ).scalar_one_or_none()
    if int(rating) == 0:
        if row is not None:
            db.delete(row)
            db.commit()
        return {"message_id": int(message_id), "rating": 0, "reason": ""}
    if row is None:
        row = MessageFeedback(
            conversation_id=int(conversation_id),
            message_id=int(message_id),
            run_id=run_id,
            rating=int(rating),
            reason=(reason or "").strip()[:500] or None,
        )
        db.add(row)
    else:
        row.rating = int(rating)
        row.reason = (reason or "").strip()[:500] or None
        if run_id is not None:
            row.run_id = run_id
    db.commit()
    db.refresh(row)
    return {
        "message_id": row.message_id,
        "conversation_id": row.conversation_id,
        "run_id": row.run_id,
        "rating": int(row.rating or 0),
        "reason": row.reason or "",
        "updated_at": row.updated_at,
    }

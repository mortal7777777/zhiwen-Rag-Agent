"""save_memory 提议工具：只写 learning_records(pending)，不写文件、不挂起。

- 归 ``capabilities.FLOW_TOOLS``：任意权限模式（manual/auto/readonly/plan_only）
  allow，无外部副作用、不触发 ask/interrupt；
- 时序（P1-11.2）：只写 pending 不唤醒 worker；finalize 在助手消息落库后回填
  ``message_id`` 并唤醒，worker 只处理 ``message_id IS NOT NULL`` 的工具提议；
- 关闭 ``cognition_enabled``/``learning_enabled`` 时返回可读说明、不写库；
- 单会话工具提议 ≤10/日；内容/类型/长度在入口先做轻量校验。
"""

from __future__ import annotations

import logging
from datetime import datetime

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from ...runtime_config import effective_or

logger = logging.getLogger(__name__)

SAVE_MEMORY_TOOL_NAME = "save_memory"
MAX_CONTENT_CHARS = 600
MAX_TOOL_RECORDS_PER_DAY = 10

_DESCRIPTION = (
    "记录值得长期记住的信息（仅用户明确要求/纠正事实/稳定偏好或任务结束可复用经验；须写语境和范围；临时/一次性/可从文件查到的不记）。"
    "只写待生效候选，可撤销。"
)


class SaveMemoryArgs(BaseModel):
    content: str
    type: str = Field(description="fact|preference|experience")
    scope: str = Field(description="global|project|task")
    scope_note: str = Field(default="")
    context: str = Field(default="", description="preference/experience 必填")
    not_applicable: str = Field(default="")
    replaces_id: str = Field(default="")


def _count_tool_records_today(db, conversation_id: int) -> int:
    from sqlalchemy import func, select

    from ...db.models import LearningRecord

    day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(
        db.execute(
            select(func.count())
            .select_from(LearningRecord)
            .where(LearningRecord.conversation_id == int(conversation_id))
            .where(LearningRecord.trigger == "tool")
            .where(LearningRecord.created_at >= day_start)
        ).scalar()
        or 0
    )


def make_save_memory_tool(settings, conv_id: int | None = None) -> BaseTool:
    def _invoke(
        content: str,
        type: str,
        scope: str,
        scope_note: str = "",
        context: str = "",
        not_applicable: str = "",
        replaces_id: str = "",
    ) -> dict:
        if not bool(effective_or(settings, "cognition_enabled", True)):
            return {
                "ok": False,
                "summary": "认知库功能已关闭（cognition_enabled=false），未记录",
                "content": "个人认知库已在设置中关闭，本次提议未记录。",
            }
        if not bool(effective_or(settings, "learning_enabled", True)):
            return {
                "ok": False,
                "summary": "学习功能已关闭（learning_enabled=false），未记录",
                "content": "学习闭环已在设置中关闭，本次提议未记录。",
            }
        clean_content = str(content or "").strip()
        node_type = str(type or "").strip().lower()
        scope_value = str(scope or "").strip().lower()
        if not clean_content:
            return {"ok": False, "summary": "content 不能为空", "content": "需要提供要记录的 content。"}
        if len(clean_content) > MAX_CONTENT_CHARS:
            return {
                "ok": False,
                "summary": f"content 超过 {MAX_CONTENT_CHARS} 字",
                "content": f"内容过长（{len(clean_content)} 字），请压缩为 ≤{MAX_CONTENT_CHARS} 字的认识。",
            }
        if node_type not in ("fact", "preference", "experience"):
            return {
                "ok": False,
                "summary": "type 必须是 fact/preference/experience",
                "content": "type 仅允许 fact、preference、experience。",
            }
        if scope_value not in ("global", "project", "task"):
            return {
                "ok": False,
                "summary": "scope 必须是 global/project/task",
                "content": "scope 仅允许 global、project、task。",
            }
        ctx = str(context or "").strip()[:300]
        if node_type in ("preference", "experience") and not ctx:
            return {
                "ok": False,
                "summary": f"{node_type} 必须提供 context",
                "content": "偏好/经验必须写清 context（何时/何地/对谁/为什么适用），否则不记录。",
            }
        if conv_id is None:
            return {
                "ok": False,
                "summary": "缺少会话上下文，无法记录学习候选",
                "content": "当前没有会话 id，无法写学习候选。",
            }
        payload = {
            "content": clean_content,
            "type": node_type,
            "scope": scope_value,
            "scope_note": str(scope_note or "").strip()[:200],
            "context": ctx,
            "not_applicable": str(not_applicable or "").strip()[:200],
            "replaces_id": str(replaces_id or "").strip()[:64],
        }
        try:
            from ...learning import repository as lrepo

            with lrepo.short_session() as db:
                if _count_tool_records_today(db, conv_id) >= MAX_TOOL_RECORDS_PER_DAY:
                    return {
                        "ok": False,
                        "summary": "本会话今日工具提议已达上限（10 条），未记录",
                        "content": "今日学习候选提议已达上限，未记录新候选。",
                    }
                record = lrepo.create_record(
                    db,
                    conversation_id=int(conv_id),
                    trigger="tool",
                    status="pending",
                    message_id=None,
                    input_payload=payload,
                )
                record_id = int(record.id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 save_memory 学习候选失败：%s", exc)
            return {
                "ok": False,
                "summary": f"记录学习候选失败：{exc}",
                "content": "学习候选暂存失败，请稍后再试。",
            }
        return {
            "ok": True,
            "record_id": record_id,
            "summary": (
                f"已记录为待生效学习候选 #{record_id}"
                "（后台核对后在后续会话的认知库中可见，可在学习记录中撤销）"
            ),
            "content": (
                f"已记录为待生效学习候选 #{record_id}；后台核对去重后在后续会话的认知库中可见，"
                "可在设置 → 学习记录中查看或撤销。"
            ),
        }

    return StructuredTool.from_function(
        func=_invoke,
        name=SAVE_MEMORY_TOOL_NAME,
        description=_DESCRIPTION,
        args_schema=SaveMemoryArgs,
    )

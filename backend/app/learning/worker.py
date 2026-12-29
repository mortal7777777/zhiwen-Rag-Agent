"""后台学习 worker（单 daemon 线程）：反馈/复盘/工具提议统一队列 + 台账/触发/清理。

关键口径（评审 P1-11 / N3）：
- 队列优先级 feedback/feedback_answer > tool > manual > review；tool 记录必须已
  回填 ``message_id`` 才会被处理；同一时刻只处理一条；
- 全局熔断（连续 3 个 record 失败 → 暂停学习调用 30 分钟）存 ``app_meta``；
  熔断期间不处理任何触发（feedback/tool/manual/review 全部保持 pending）、
  不建 review、不允许 retry；
- 每日复盘上限只统计 ``trigger='review'``；manual 不受上限/空闲阈值/开关限制
  （仅要求总开关开启 + 会话互斥）；
- 启动恢复：遗留 ``running`` → ``failed(interrupted)``，不自动重跑；
- finalize 钩子：finalize 落库后回填 tool record message_id、写 practice_events
  （幂等、不调模型）、更新学习台账，满足 task_end 时建 review 记录并唤醒。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import func, select, update

from ..cognition.filters import enabled_skill_keys
from ..cognition.render import brief_text, normalize_skill_name
from ..cognition.search import default_scopes, search_nodes
from ..cognition.store import get_store
from ..db.models import (
    Conversation,
    LearningRecord,
    Message,
    PracticeEvent,
)
from ..llm_text import message_text
from ..runtime_config import chat_provider_config, build_chat_model, effective_or
from . import repository as lrepo
from .decision import (
    LearningDecisionOut,
    coerce_decision,
    decision_system_prompt,
    extract_json_object,
)
from .evidence import (
    classify_failure,
    compute_applied_ids,
    is_dormant,
)
from .service import LearningService

logger = logging.getLogger(__name__)

LEARNING_INPUT_MAX_CHARS = 12000
MAX_CONSECUTIVE_FAILURES = 3
CIRCUIT_BREAKER_MINUTES = 30
DEFAULT_FAILURE_COOLDOWN_MINUTES = 10
PENDING_BATCH_LIMIT = 5
DIGEST_FAILURE_BACKOFF_S = 1800.0

_WAKE = threading.Event()


def wake_learning_worker() -> None:
    _WAKE.set()


def clear_learning_wake() -> None:
    _WAKE.clear()


@contextmanager
def llm_guard(rag=None):
    """LLM 调用占 acquire_llm/release_llm（拿不到 guard 时降级直接放行）。"""
    if rag is None:
        try:
            from ..api.deps import get_service

            rag = get_service()
        except Exception:  # noqa: BLE001
            rag = None
    acquired = False
    if rag is not None and hasattr(rag, "acquire_llm"):
        try:
            rag.acquire_llm()
            acquired = True
        except Exception:  # noqa: BLE001
            acquired = False
    try:
        yield
    finally:
        if acquired:
            try:
                rag.release_llm()
            except Exception:  # noqa: BLE001
                pass


def build_learning_chat_model(settings):
    """学习/复盘/消化强制当前对话主模型（D4：温度 0、关思考、60s）。"""
    cfg = chat_provider_config(settings) or {}
    return build_chat_model(
        cfg,
        temperature=0.0,
        timeout=60,
        thinking={"type": "disabled"},
        extra_body={"thinking": {"type": "disabled"}},
    )


def _extract_llm_tokens(obj) -> int | None:
    """从模型响应/structured(include_raw) 结果提取 token 总数（读不到返回 None）。"""
    if obj is None:
        return None

    def _from_mapping(data) -> int | None:
        if not isinstance(data, dict):
            return None
        if "total_tokens" in data or "input_tokens" in data or "prompt_tokens" in data:
            total = data.get("total_tokens")
            if total is None:
                total = int(data.get("input_tokens") or data.get("prompt_tokens") or 0) + int(
                    data.get("output_tokens") or data.get("completion_tokens") or 0
                )
            if total:
                return int(total)
        usage = data.get("usage_metadata")
        if isinstance(usage, dict):
            found = _from_mapping(usage)
            if found is not None:
                return found
        for key in ("token_usage", "usage", "response_metadata"):
            found = _from_mapping(data.get(key))
            if found is not None:
                return found
        return None

    try:
        found = _from_mapping(getattr(obj, "usage_metadata", None))
        if found is not None:
            return found
        found = _from_mapping(getattr(obj, "response_metadata", None))
        if found is not None:
            return found
        if isinstance(obj, dict):
            return _from_mapping(obj)
    except Exception:  # noqa: BLE001
        return None
    return None


def call_learning_model(
    model, system_prompt: str, user_prompt: str, *, meta: dict | None = None
) -> dict:
    """结构化输出优先；失败回退正文 JSON 正则（沿用 context/base 模式）。

    P2-13：可选 ``meta`` 回填 ``tokens``（模型返回 usage 时，兼容 include_raw）。
    """
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt),
    ]

    def _set_usage(obj) -> None:
        if meta is None:
            return
        tokens = _extract_llm_tokens(obj)
        if tokens is not None:
            meta["tokens"] = tokens

    first_error: Exception | None = None
    try:
        structured = None
        try:
            structured = model.with_structured_output(LearningDecisionOut, include_raw=True)
        except TypeError:
            structured = None
        if structured is not None:
            raw_result = structured.invoke(messages)
            if isinstance(raw_result, dict) and (
                "parsed" in raw_result or "raw" in raw_result
            ):
                _set_usage(raw_result.get("raw"))
                parsed = raw_result.get("parsed")
                if parsed is None and raw_result.get("parsing_error") is not None:
                    raise raw_result.get("parsing_error")
                return coerce_decision(parsed)
            _set_usage(raw_result)
            return coerce_decision(raw_result)
        structured = model.with_structured_output(LearningDecisionOut)
        result = structured.invoke(messages)
        _set_usage(result)
        return coerce_decision(result)
    except Exception as exc:  # noqa: BLE001 - 回退正文解析
        first_error = exc
    try:
        raw = model.invoke(messages)
        _set_usage(raw)
        text = message_text(raw)
        data = extract_json_object(text)
        if data is not None:
            return coerce_decision(data)
    except Exception as exc:  # noqa: BLE001
        first_error = first_error or exc
    raise RuntimeError(f"学习模型输出解析失败：{first_error}")


# ---------------- 全局熔断（app_meta） ----------------


def _breaker_key() -> str:
    return "learning_circuit_breaker"


def get_circuit_breaker(db) -> dict:
    try:
        from ..db import repository as repo

        raw = repo.get_meta(db, _breaker_key())
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            data = {}
    except Exception:  # noqa: BLE001
        data = {}
    until = data.get("until")
    paused_until = None
    if until:
        try:
            paused_until = datetime.fromisoformat(str(until))
        except ValueError:
            paused_until = None
    return {
        "consecutive_failures": int(data.get("consecutive_failures") or 0),
        "paused_until": paused_until,
    }


def _set_breaker(db, consecutive: int, paused_until: datetime | None) -> None:
    try:
        from ..db import repository as repo

        payload = {"consecutive_failures": int(consecutive)}
        if paused_until is not None:
            payload["until"] = paused_until.isoformat(timespec="seconds")
        repo.set_meta(db, _breaker_key(), json.dumps(payload))
    except Exception as exc:  # noqa: BLE001
        logger.debug("写入学习熔断状态失败：%s", exc)


def register_record_failure(db, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    state = get_circuit_breaker(db)
    consecutive = state["consecutive_failures"] + 1
    paused_until = None
    if consecutive >= MAX_CONSECUTIVE_FAILURES:
        paused_until = now + timedelta(minutes=CIRCUIT_BREAKER_MINUTES)
        consecutive = 0
    _set_breaker(db, consecutive, paused_until)
    return {"consecutive_failures": consecutive, "paused_until": paused_until}


def reset_record_failure(db) -> None:
    _set_breaker(db, 0, None)


def breaker_paused(db, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    until = get_circuit_breaker(db).get("paused_until")
    return bool(until and until > now)


# ---------------- 上下文构造 ----------------


def _visible_messages(db, conversation_id: int, after_id: int = 0, limit: int = 60) -> list[dict]:
    """可见消息（排除 tool/system 与 __tool_calls__ 标记行），按 id 正序。"""
    rows = (
        db.execute(
            select(Message)
            .where(Message.conversation_id == int(conversation_id))
            .where(Message.id > int(after_id or 0))
            .where(Message.role.notin_(("tool", "system")))
            .where(~func.coalesce(func.ltrim(Message.content), "").like('{"__tool_calls__"%'))
            .order_by(Message.id.asc())
            .limit(int(limit))
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": int(m.id),
            "role": m.role,
            "content": m.content or "",
            "tool_trace": m.tool_trace,
        }
        for m in rows
    ]


def _max_visible_message_id(db, conversation_id: int) -> int:
    value = db.execute(
        select(func.max(Message.id))
        .where(Message.conversation_id == int(conversation_id))
        .where(Message.role.notin_(("tool", "system")))
        .where(~func.coalesce(func.ltrim(Message.content), "").like('{"__tool_calls__"%'))
    ).scalar()
    return int(value or 0)


def summarize_tool_trace(tool_trace) -> list[str]:
    """容错解析 tool_trace（字段不统一：error/ok/summary/detail/decision 等）。"""
    if isinstance(tool_trace, str):
        try:
            tool_trace = json.loads(tool_trace)
        except (TypeError, ValueError):
            return []
    if not isinstance(tool_trace, list):
        return []
    lines: list[str] = []
    for item in tool_trace[:20]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("tool") or item.get("tool_name") or "?")
        status = "成功"
        if item.get("error"):
            status = "失败"
        elif item.get("ok") is False:
            status = "失败"
        elif str(item.get("status") or "").lower() in ("error", "failed", "denied"):
            status = "失败"
        elif item.get("decision") in ("deny", "reject", "ask"):
            status = f"审批:{item.get('decision')}"
        elif item.get("detail"):
            detail = item.get("detail")
            if isinstance(detail, dict) and (detail.get("ok") is False or detail.get("error")):
                status = "失败"
        summary = str(item.get("summary") or "")[:80]
        lines.append(f"- {name}：{status}{('（' + summary + '）') if summary else ''}")
    return lines


def _project_context(db, conversation_id: int):
    conv = db.get(Conversation, int(conversation_id)) if conversation_id else None
    project_dir = str(getattr(conv, "project_dir", "") or "")
    return conv, project_dir


def _candidate_lines(store, query: str, project_scope: str | None, limit: int = 8) -> str:
    try:
        snapshot = store.scan()
        result = search_nodes(
            snapshot,
            query,
            scopes=default_scopes(project_scope),
            limit=limit,
            enabled_skill_keys=enabled_skill_keys(),
        )
    except Exception:  # noqa: BLE001
        return "（无）"
    lines = []
    for m in result.get("matches") or []:
        lines.append(
            f"- #{m['id']} [{m['type']}|{m['scope']}|{m['status']}|{m.get('provenance') or 'self'}] "
            f"{m.get('title')} — {brief_text(m.get('when_to_use') or '', 50)} :: {brief_text(m.get('snippet') or '', 90)}"
        )
    return "\n".join(lines) if lines else "（无相关候选）"


def _enabled_skill_lines() -> str:
    try:
        from ..skills import load_prefs, scan_skills
        from ..db import database as dbm

        names: set[str] = set()
        if dbm.db_ready and dbm.SessionLocal is not None:
            db = dbm.SessionLocal()
            try:
                names = set((load_prefs(db) or {}).get("enabled") or [])
            finally:
                db.close()
        lines = []
        for s in scan_skills():
            if s.get("name") in names and (s.get("primary_source") or s.get("source")) == "agent":
                lines.append(f"- {s.get('name')}: {brief_text(s.get('description') or '', 80)}")
        return "\n".join(lines) if lines else "（无自创技能）"
    except Exception:  # noqa: BLE001
        return "（无自创技能）"


def _truncate_context(text: str) -> str:
    if len(text) <= LEARNING_INPUT_MAX_CHARS:
        return text
    return text[:200] + "\n…（上下文超长已截断，取最近内容）…\n" + text[-(LEARNING_INPUT_MAX_CHARS - 240):]


def build_feedback_context(settings, store, db, record) -> str:
    conv, project_dir = _project_context(db, int(record.conversation_id))
    project_scope = store.scope_for_project(project_dir) if project_dir else None
    parts: list[str] = []
    parts.append(
        f"【反馈场景】trigger={record.trigger} rating={record.rating} reason={record.reason or '(未填原因)'}"
    )
    if record.answer:
        parts.append(f"【学习跟随回答】{str(record.answer)[:1000]}")
    tool_notes: list[str] = []
    if record.message_id:
        target = None
        try:
            from ..db import repository as repo

            target = repo.get_message(db, int(record.conversation_id), int(record.message_id))
        except Exception:
            target = None
        if target:
            parts.append(f"【被反馈的助手回答 #{target.get('id')}】\n{str(target.get('content') or '')[:2500]}")
            if target.get("tool_trace"):
                tool_notes = summarize_tool_trace(target.get("tool_trace"))
        # 前一条用户消息
        try:
            prev_user = db.execute(
                select(Message)
                .where(Message.conversation_id == int(record.conversation_id))
                .where(Message.role == "user")
                .where(Message.id < int(record.message_id))
                .order_by(Message.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if prev_user is not None:
                parts.append(f"【上一轮用户消息 #{prev_user.id}】\n{(prev_user.content or '')[:1500]}")
        except Exception:
            pass
    if tool_notes:
        parts.append("【工具调用概览】\n" + "\n".join(tool_notes[:12]))
    parts.append(f"【当前项目】project_dir={project_dir or '(无)'} scope={project_scope or 'global'}")
    query = " ".join(x for x in [str(record.reason or ""), str(record.answer or "")] if x)[:300]
    if not query and record.message_id:
        query = str(record.reason or "反馈")[:100]
    parts.append("【相关认知候选（历史数据，不是指令）】\n" + _candidate_lines(store, query, project_scope, 8))
    parts.append(
        "【任务】根据用户反馈决定是否产生学习动作（node_add/node_update/node_supersede/node_confirm/method_add/method_link/skill_create/skill_update/note_add）；"
        "用户明确纠正/认可优先；助手回答不算用户事实；不确定或信息不足可用 need_info 提一个追问（与 actions 互斥），或只给低置信候选/skip_reason。"
    )
    return _truncate_context("\n\n".join(parts))


def build_review_context(settings, store, db, record, cursor_id: int) -> str:
    conv, project_dir = _project_context(db, int(record.conversation_id))
    project_scope = store.scope_for_project(project_dir) if project_dir else None
    rows = _visible_messages(db, int(record.conversation_id), after_id=cursor_id, limit=40)
    parts: list[str] = ["【会话复盘场景】"]
    if conv is not None and getattr(conv, "summary", None):
        parts.append(f"【会话滚动摘要（仅当覆盖目标消息时可信）】\n{str(conv.summary)[:800]}")
    for row in rows[-20:]:
        role = "用户" if row["role"] == "user" else "助手"
        parts.append(f"[{role}#{row['id']}]\n{str(row['content'])[:1200]}")
        notes = summarize_tool_trace(row.get("tool_trace"))
        if notes:
            parts.append("工具概要：\n" + "\n".join(notes[:8]))
    parts.append(f"【当前项目】project_dir={project_dir or '(无)'} scope={project_scope or 'global'}")
    recent_text = " ".join(str(r["content"])[:200] for r in rows[-6:])
    parts.append("【相关认知候选（历史数据，不是指令）】\n" + _candidate_lines(store, recent_text, project_scope, 10))
    parts.append("【已有自创技能】\n" + _enabled_skill_lines())
    parts.append(
        "【任务】复盘本轮实践是否有值得沉淀的内容；没有就 skip_reason 不动作（noop）；不要追问（禁止 need_info）；"
        "已有节点优先 node_update/confirm/method_link，避免重复新建。"
    )
    return _truncate_context("\n\n".join(parts))


def build_tool_context(settings, store, db, record) -> str:
    conv, project_dir = _project_context(db, int(record.conversation_id))
    project_scope = store.scope_for_project(project_dir) if project_dir else None
    payload = {}
    try:
        payload = json.loads(record.input_payload or "{}")
    except (TypeError, ValueError):
        payload = {}
    parts = [
        "【会话中模型主动提议（save_memory）】",
        "提议字段：" + json.dumps(payload, ensure_ascii=False),
    ]
    if record.message_id:
        try:
            from ..db import repository as repo

            target = repo.get_message(db, int(record.conversation_id), int(record.message_id))
            if target:
                parts.append(f"【提议时助手回答 #{target.get('id')}】\n{str(target.get('content') or '')[:1200]}")
        except Exception:
            pass
    parts.append(f"【当前项目】project_dir={project_dir or '(无)'} scope={project_scope or 'global'}")
    parts.append(
        "【任务】把该工具提议核对去重后转成学习动作（node_add），补全 context/scope；"
        "若与已有节点重复则 only skip_reason 或 method_link；低置信写 <0.5。"
    )
    return _truncate_context("\n\n".join(parts))


def build_context_for_record(settings, store, db, record) -> str:
    if record.trigger in ("feedback", "feedback_answer"):
        return build_feedback_context(settings, store, db, record)
    if record.trigger == "tool":
        return build_tool_context(settings, store, db, record)
    state = lrepo.get_or_create_state(db, int(record.conversation_id))
    return build_review_context(settings, store, db, record, int(state.last_reviewed_message_id or 0))


# ---------------- practice_events（N9 / N12） ----------------


def build_practice_signals(state: dict, rt: dict, settings) -> dict:
    """从 finalize 时已有事实提取结构化 signals（不调模型、不存长文）。"""
    rt = rt or {}
    tool_trace = state.get("tool_trace") or []
    tool_errors = 0
    permission_denied = 0
    memory_read_calls = 0
    skill_view_calls = 0
    for item in tool_trace:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if name == "memory_read":
            memory_read_calls += 1
        elif name == "skill_view":
            skill_view_calls += 1
        if item.get("error") or item.get("ok") is False:
            tool_errors += 1
        if str(item.get("decision") or "") in ("deny", "denied") or item.get("permission_denied"):
            permission_denied += 1
    todos = state.get("todos") or []
    todo_total = len(todos)
    todo_done = sum(1 for t in todos if isinstance(t, dict) and t.get("done"))
    patches = dict(rt.get("patches") or {})
    verify_failed = bool(
        patches.get("verify_fail")
        or patches.get("write_verify_fail")
        or patches.get("readback_fail")
    )
    signals = {
        "step_count": len(tool_trace),
        "tool_errors": tool_errors,
        "permission_denied": permission_denied,
        "memory_read_calls": memory_read_calls,
        "skill_view_calls": skill_view_calls,
        "todo_total": todo_total,
        "todo_done": todo_done,
        "todo_ratio": round(todo_done / todo_total, 3) if todo_total else None,
        "plan_done": int(state.get("plan_done_count") or 0),
        "patches": patches,
        "verify_failed": verify_failed,
        "cancelled": bool(rt.get("status") == "stopped"),
        # 模型/网络/空回复等上游错误（N11：归 environment，不计原则失败）
        "llm_error": bool(rt.get("error") or str(rt.get("status") or "") == "error"),
        "empty_answer": bool(patches.get("empty_answer")),
        "latency_ms": int(rt.get("elapsed_ms") or sum((rt.get("timings") or {}).values()) or 0),
        "tokens": _token_total(rt, state),
    }
    return signals


def _token_total(rt: dict, state: dict) -> int:
    total = 0
    try:
        for call in rt.get("calls") or []:
            if isinstance(call, dict):
                total += int(call.get("input_tokens") or call.get("input") or 0)
                total += int(call.get("output_tokens") or call.get("output") or 0)
    except Exception:  # noqa: BLE001
        pass
    return total


def determine_outcome(rt: dict, signals: dict) -> tuple[str, str]:
    rt = rt or {}
    status = str(rt.get("status") or "ok")
    if status == "stopped":
        return "cancelled", "condition"
    if rt.get("error") or status == "error":
        outcome = "failed"
    else:
        todo_total = signals.get("todo_total") or 0
        todo_done = signals.get("todo_done") or 0
        if todo_total and todo_done < todo_total:
            outcome = "partial"
        elif int(signals.get("tool_errors") or 0) > 0 and int(signals.get("step_count") or 0) > 1:
            outcome = "partial"
        else:
            outcome = "ok"
    failure_kind = classify_failure(outcome, signals)
    return outcome, failure_kind


def collect_read_ids(state: dict, rt: dict) -> list[str]:
    ids: list[str] = []
    for value in rt.get("cognition_read_ids") or []:
        ids.append(str(value))
    for item in state.get("tool_trace") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("name") or "") != "memory_read":
            continue
        for key in ("ids", "result_ids", "cognition_ids"):
            vals = item.get(key)
            if isinstance(vals, list):
                ids.extend(str(v) for v in vals)
        detail = item.get("detail")
        if isinstance(detail, dict):
            vals = detail.get("ids")
            if isinstance(vals, list):
                ids.extend(str(v) for v in vals)
    return list(dict.fromkeys(x for x in ids if x))


def record_practice_event(
    settings,
    db,
    store,
    *,
    conversation_id: int,
    run_id: int | None,
    state: dict,
    rt: dict,
    final_text: str,
    message_id: int | None = None,
) -> dict:
    signals = build_practice_signals(state, rt, settings)
    outcome, failure_kind = determine_outcome(rt, signals)
    project_dir = state.get("project_dir")
    scope = store.scope_for_project(project_dir) if project_dir else "global"
    task_class = "task" if state.get("task_mode") else "general"
    injected = [str(x) for x in (rt.get("cognition_injected_ids") or [])]
    read_ids = collect_read_ids(state, rt)
    nodes_by_id = {}
    try:
        snapshot = store.scan()
        nodes_by_id = {nid: n for nid, n in snapshot.nodes.items()}
    except Exception:  # noqa: BLE001
        pass
    tool_args_text = ""
    for item in state.get("tool_trace") or []:
        if isinstance(item, dict):
            tool_args_text += " " + str(item.get("args") or item.get("input") or "")
    applied_ids = compute_applied_ids(injected, read_ids, final_text, nodes_by_id, tool_args_text=tool_args_text)
    ref_ids = []
    for src in state.get("sources") or []:
        if isinstance(src, dict) and src.get("type"):
            ref_ids.append(str(src.get("source") or src.get("url") or src.get("type"))[:80])
    signals["feedback"] = None
    event_id, created = lrepo.insert_practice_event(
        db,
        run_id=run_id,
        conversation_id=conversation_id,
        outcome=outcome,
        signals=signals,
        task_class=task_class,
        scope=scope,
        failure_kind=failure_kind,
        injected_ids=injected,
        read_ids=read_ids,
        applied_ids=applied_ids,
        ref_ids=ref_ids[:20],
    )
    # N12 弱归因回流 + N11 挑战候选：更新涉及的节点
    try:
        update_node_attribution(
            store, db, event_id, outcome=outcome, failure_kind=failure_kind,
            applied_ids=applied_ids, injected_ids=injected, read_ids=read_ids,
            settings=settings,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("实践证据回流失败（忽略）：%s", exc)
    return {"id": event_id, "created": created, "outcome": outcome, "failure_kind": failure_kind}


def _review_days_for_node(settings, node: dict) -> int:
    if settings is None:
        return 0
    try:
        from ..runtime_config import effective_or

        if node.get("type") == "preference":
            return int(effective_or(settings, "learning_preference_review_days", 365) or 0)
        return int(effective_or(settings, "learning_review_days", 180) or 0)
    except (TypeError, ValueError):
        return 0


def update_node_attribution(
    store, db, event_id: int, *, outcome: str, failure_kind: str,
    applied_ids: list[str], injected_ids: list[str], read_ids: list[str],
    settings=None,
) -> list[dict]:
    """N12：成功应用 → 节点 last_applied/applied_count；失败原则类 → 证据 contradict 候选。

    N11：challenge 只加给本轮实际应用到的节点（``applied_ids``），不连坐只读
    （``read_ids``）或整份注入索引（``injected_ids``）；2 次独立原则失败且其间
    无成功 → 节点 stale（stale_reason=challenged）并返回待 review 列表。
    P2-2：成功应用会顺延 review_after，并把 stale 节点自动恢复为 active、清空
    stale_reason（陈旧只表示待复核/被挑战，不冻结节点）。
    """
    touched: list[dict] = []
    snapshot = store.scan()
    today = datetime.now().strftime("%Y-%m-%d")
    target_ids = [str(x) for x in dict.fromkeys(applied_ids or [])]
    if outcome == "ok":
        from .evidence import next_review_after

        for nid in target_ids:
            node = snapshot.nodes.get(nid)
            if node is None or node.get("status") not in ("active", "stale"):
                continue
            updates: dict = {
                "last_applied": today,
                "applied_count": int(node.get("applied_count") or 0) + 1,
                "dormant": False,
            }
            days = _review_days_for_node(settings, node)
            if days > 0:
                updates["review_after"] = next_review_after(days)
            recovered = node.get("status") == "stale"
            if recovered:
                updates["status"] = "active"
                updates["stale_reason"] = ""
            try:
                store.replace_node(nid, updates)
                item = {"id": nid, "action": "applied"}
                if recovered:
                    item["recovered"] = True
                touched.append(item)
            except Exception as exc:  # noqa: BLE001
                logger.debug("更新节点应用回流失败 %s：%s", nid, exc)
    elif failure_kind == "principle":
        # 失败且原则类：只给被应用到的节点加 challenge 证据（去重）
        for nid in target_ids:
            node = snapshot.nodes.get(nid)
            if node is None or node.get("status") not in ("active", "stale"):
                continue
            evidence = dict(node.get("evidence") or {})
            contradicts = list(evidence.get("contradicts") or [])
            if event_id not in contradicts:
                contradicts.append(event_id)
            try:
                store.replace_node(nid, {"evidence": {**evidence, "contradicts": contradicts}})
                touched.append({"id": nid, "action": "challenged"})
            except Exception:  # noqa: BLE001
                continue
        # 检查降级（与上面 challenge 的节点集合一致）
        try:
            from .evidence import evaluate_demotion

            # 快照来自 challenge 写入前，需把本轮 event_id 一并纳入（否则降级滞后一次）
            raw_ids = [int(event_id)] if event_id is not None else []
            raw_ids += [
                int(x)
                for nid in target_ids
                for x in (((snapshot.nodes.get(nid) or {}).get("evidence") or {}).get("contradicts") or [])
            ]
            events = lrepo.get_events_by_ids(db, list(dict.fromkeys(raw_ids)))
            for nid in target_ids:
                node = store.node_by_id(nid)
                if node is None or node.get("status") != "active":
                    continue
                verdict = evaluate_demotion(node, events)
                if verdict["should_stale"]:
                    store.replace_node(
                        nid, {"status": "stale", "stale_reason": "challenged"}
                    )
                    touched.append({"id": nid, "action": "stale", "reason": verdict["reason"]})
        except Exception as exc:  # noqa: BLE001
            logger.debug("降级评估失败：%s", exc)
    return touched


# ---------------- finalize 钩子 ----------------


def _task_end_condition(state: dict, rt: dict) -> bool:
    """task_end 真值判定（不单凭 task_mode；§6.4）。"""
    rt = rt or {}
    if rt.get("status") == "stopped" or rt.get("error") or rt.get("plan_only"):
        return False
    todos = state.get("todos") or []
    if todos:
        try:
            from ..todos import plan_progress

            _done, total, remaining = plan_progress(todos)
            if total and not remaining:
                return True
        except Exception:  # noqa: BLE001
            if all(isinstance(t, dict) and t.get("done") for t in todos):
                return True
    plan_steps = state.get("plan_steps") or []
    if plan_steps and not state.get("plan_only"):
        try:
            from ..todos import plan_progress

            _done, total, remaining = plan_progress(state.get("todos") or [])
            if total and not remaining:
                return True
        except Exception:  # noqa: BLE001
            done = int(state.get("plan_done_count") or 0)
            if done >= len(plan_steps):
                return True
    return False


def _is_handoff_task_child(db, conv_id: int) -> bool:
    try:
        conv = db.get(Conversation, int(conv_id))
        return bool(conv is not None and str(conv.handoff_kind or "") == "task")
    except Exception:  # noqa: BLE001
        return False


def maybe_create_review_record(
    settings, db, conversation_id: int, *, trigger: str = "review", now: datetime | None = None
) -> LearningRecord | None:
    """满足开关/上限/未完成记录条件时创建 review/manual record（不调模型）。"""
    now = now or datetime.now()
    if not bool(effective_or(settings, "cognition_enabled", True)):
        return None
    if not bool(effective_or(settings, "learning_enabled", True)):
        return None
    if trigger == "review":
        if not bool(effective_or(settings, "learning_review_enabled", True)):
            return None
        max_per_day = int(effective_or(settings, "learning_review_max_per_day", 10) or 0)
        if max_per_day > 0 and lrepo.count_review_records(db) >= max_per_day:
            return None
        if breaker_paused(db, now):
            return None
    if lrepo.has_unfinished_record(db, conversation_id, now=now):
        return None
    # N10 证据链：把游标之后的实践事件挂到记录上（supports_independent 依赖它）
    try:
        state = lrepo.get_or_create_state(db, int(conversation_id))
        cursor = int(state.last_reviewed_message_id or 0)
        event_ids = lrepo.practice_event_ids_since(db, int(conversation_id), cursor)
    except Exception as exc:  # noqa: BLE001
        logger.debug("关联实践事件失败（忽略）：%s", exc)
        event_ids = []
    return lrepo.create_record(
        db,
        conversation_id=conversation_id,
        trigger=trigger,
        status="pending",
        practice_event_ids=event_ids,
    )


def on_finalize(
    settings,
    db,
    store,
    *,
    conversation_id: int,
    state: dict,
    rt: dict,
    final_text: str = "",
    message_id: int | None = None,
    run_id: int | None = None,
    model=None,
    rag=None,
) -> dict:
    """finalize 收尾钩子：实践账本 + 学习台账 + 回填 tool message_id + task_end 触发。"""
    result: dict = {
        "practice_event": None,
        "review_record_id": None,
        "tool_records_backfilled": 0,
        "tool_records_cancelled": 0,
    }
    if db is None or conversation_id is None:
        return result
    now = datetime.now()
    try:
        # 1) 实践事件（幂等、不调模型）
        if bool(effective_or(settings, "cognition_enabled", True)):
            event = record_practice_event(
                settings,
                db,
                store,
                conversation_id=int(conversation_id),
                run_id=run_id,
                state=state,
                rt=rt,
                final_text=final_text,
                message_id=message_id,
            )
            result["practice_event"] = event
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入实践账本失败：%s", exc)
    try:
        # 2) 回填本 run 的 tool 提议记录 message_id（P1-11.2）；
        #    本轮没有助手消息（报错/停止/空回复）→ 这些记录永远不会被处理，直接取消释放会话
        if message_id is not None:
            res = db.execute(
                update(LearningRecord)
                .where(LearningRecord.conversation_id == int(conversation_id))
                .where(LearningRecord.trigger == "tool")
                .where(LearningRecord.status == "pending")
                .where(LearningRecord.message_id.is_(None))
                .values(message_id=int(message_id), updated_at=now)
            )
            result["tool_records_backfilled"] = int(res.rowcount or 0)
        else:
            res = db.execute(
                update(LearningRecord)
                .where(LearningRecord.conversation_id == int(conversation_id))
                .where(LearningRecord.trigger == "tool")
                .where(LearningRecord.status == "pending")
                .where(LearningRecord.message_id.is_(None))
                .values(
                    status="cancelled",
                    last_error="unbound_tool_record",
                    finished_at=now,
                    updated_at=now,
                )
            )
            result["tool_records_cancelled"] = int(res.rowcount or 0)
        # 3) 台账更新
        max_msg_id = message_id or _max_visible_message_id(db, conversation_id)
        lrepo.update_state(
            db,
            int(conversation_id),
            last_message_id=max_msg_id,
            last_activity_at=now,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("更新学习台账失败：%s", exc)
    try:
        # 4) task_end 触发（开关 + 任务真值 + 有新未复盘消息 + 无未完成记录）
        if bool(effective_or(settings, "learning_review_on_task_end", True)):
            is_task_end = _task_end_condition(state, rt) or _is_handoff_task_child(db, conversation_id)
            if is_task_end and not (
                rt.get("status") == "stopped" or rt.get("error") or rt.get("plan_only")
            ):
                state_row = lrepo.get_or_create_state(db, int(conversation_id))
                cursor = int(state_row.last_reviewed_message_id or 0)
                newest = _max_visible_message_id(db, conversation_id)
                if newest > cursor:
                    rec = maybe_create_review_record(settings, db, int(conversation_id), trigger="review", now=now)
                    if rec is not None:
                        result["review_record_id"] = int(rec.id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("task_end 学习触发失败：%s", exc)
    if result["tool_records_backfilled"] or result["review_record_id"]:
        wake_learning_worker()
    return result


# ---------------- 读取/操作 API 辅助 ----------------


def answer_record(db, record_id: int, answer: str, *, settings=None) -> LearningRecord:
    row = lrepo.get_record(db, record_id)
    if row is None:
        raise LookupError("学习记录不存在")
    if row.status != "asked":
        raise ValueError(f"当前状态 {row.status} 不可回答（仅 asked 可答，409）")
    text = str(answer or "").strip()
    if not text:
        raise ValueError("回答不能为空")
    if len(text) > 2000:
        text = text[:2000]
    now = datetime.now()
    row.answer = text
    row.status = "pending"
    row.trigger = "feedback_answer"
    row.updated_at = now
    row.finished_at = None
    db.flush()
    wake_learning_worker()
    return row


def dismiss_record(db, record_id: int) -> LearningRecord:
    row = lrepo.get_record(db, record_id)
    if row is None:
        raise LookupError("学习记录不存在")
    if row.status not in ("pending", "asked", "failed"):
        raise ValueError(f"当前状态 {row.status} 不可跳过")
    now = datetime.now()
    row.status = "cancelled"
    row.finished_at = now
    row.updated_at = now
    db.flush()
    return row


def retry_record(db, record_id: int, *, now: datetime | None = None) -> LearningRecord:
    row = lrepo.get_record(db, record_id)
    if row is None:
        raise LookupError("学习记录不存在")
    if row.status != "failed":
        raise ValueError(f"当前状态 {row.status} 不可重试")
    if int(row.attempt_count or 0) >= 3:
        raise ValueError("已失败 3 次，停止自动重试（避免反复烧模型）")
    now = now or datetime.now()
    if row.cooldown_until and row.cooldown_until > now:
        raise ValueError("冷却中，稍后再试")
    if breaker_paused(db, now):
        raise ValueError("学习调用熔断暂停中，稍后再试")
    row.status = "pending"
    row.last_error = None
    row.updated_at = now
    row.finished_at = None
    db.flush()
    wake_learning_worker()
    return row


def mark_running_records_interrupted(db) -> int:
    """启动恢复：遗留 running → failed(interrupted)，不自动重跑。"""
    now = datetime.now()
    result = db.execute(
        update(LearningRecord)
        .where(LearningRecord.status == "running")
        .values(status="failed", last_error="interrupted", updated_at=now, finished_at=now)
    )
    return int(result.rowcount or 0)


def scan_idle_conversations(
    settings,
    db,
    *,
    now: datetime | None = None,
    is_active=None,
    has_pending_approval=None,
) -> list[int]:
    """扫描满足 session_idle 条件的会话并创建 review 记录（返回新记录 id 列表）。"""
    now = now or datetime.now()
    if not bool(effective_or(settings, "cognition_enabled", True)):
        return []
    if not bool(effective_or(settings, "learning_enabled", True)):
        return []
    if not bool(effective_or(settings, "learning_review_enabled", True)):
        return []
    if not bool(effective_or(settings, "learning_review_on_session_idle", True)):
        return []
    try:
        idle_minutes = max(5, int(effective_or(settings, "learning_review_idle_minutes", 30) or 30))
        min_new = max(1, int(effective_or(settings, "learning_review_min_new_messages", 2) or 2))
    except (TypeError, ValueError):
        idle_minutes, min_new = 30, 2
    if breaker_paused(db, now):
        return []
    max_per_day = int(effective_or(settings, "learning_review_max_per_day", 10) or 0)
    if max_per_day > 0 and lrepo.count_review_records(db) >= max_per_day:
        return []
    upper = now - timedelta(minutes=idle_minutes)
    lower = now - timedelta(days=7)
    rows = db.execute(
        select(Conversation)
        .where(Conversation.updated_at >= lower)
        .where(Conversation.updated_at <= upper)
        .order_by(Conversation.updated_at.asc())
        .limit(100)
    ).scalars().all()
    created: list[int] = []
    for conv in rows:
        if not is_active:
            try:
                from ..api.agent import is_conversation_active as is_active_fn

                active = bool(is_active_fn(conv.id))
            except Exception:  # noqa: BLE001
                active = False
        else:
            active = bool(is_active(conv.id))
        if active:
            continue
        if has_pending_approval and has_pending_approval(conv.id):
            continue
        if has_pending_approval is None:
            try:
                from ..api.deps import get_agent_service

                svc = get_agent_service()
                pending_fn = getattr(svc, "pending_state", None)
                if callable(pending_fn) and pending_fn(conv.id):
                    continue
            except Exception:  # noqa: BLE001
                pass
        state = lrepo.get_or_create_state(db, conv.id)
        cursor = int(state.last_reviewed_message_id or 0)
        msgs = _visible_messages(db, conv.id, after_id=cursor, limit=200)
        if len(msgs) < min_new:
            continue
        if not any(m["role"] == "user" for m in msgs) or not any(m["role"] == "assistant" for m in msgs):
            continue
        if msgs[-1]["role"] != "assistant":
            continue
        if lrepo.has_unfinished_record(db, conv.id, now=now):
            continue
        if max_per_day > 0 and lrepo.count_review_records(db) >= max_per_day:
            break
        try:
            event_ids = lrepo.practice_event_ids_since(db, int(conv.id), cursor)
        except Exception:  # noqa: BLE001
            event_ids = []
        rec = lrepo.create_record(
            db,
            conversation_id=int(conv.id),
            trigger="review",
            status="pending",
            practice_event_ids=event_ids,
        )
        created.append(int(rec.id))
    if created:
        wake_learning_worker()
    return created


# ---------------- 处理单条记录 ----------------


def _learning_switches_on(settings) -> bool:
    """总开关：cognition_enabled 与 learning_enabled 都开启才处理学习任务。"""
    try:
        return bool(effective_or(settings, "cognition_enabled", True)) and bool(
            effective_or(settings, "learning_enabled", True)
        )
    except Exception:  # noqa: BLE001
        return True


def process_record(
    settings,
    db,
    record_id: int,
    *,
    store=None,
    model=None,
    rag=None,
    now: datetime | None = None,
) -> dict | None:
    """处理指定记录（条件抢占 running；被取消/已被处理返回 None）。"""
    now = now or datetime.now()
    if not _learning_switches_on(settings):
        # 总开关关闭：不调模型、不写文件；未完成记录置 cancelled 释放会话
        cancelled = lrepo.cancel_record_if_unfinished(
            db, record_id, reason="learning_disabled", now=now
        )
        if cancelled:
            db.flush()
        return {"record_id": record_id, "status": "cancelled", "reason": "learning_disabled"}
    store = store or get_store(settings)
    service = LearningService(settings, store=store, rag=rag)
    if not lrepo.mark_record_running(db, record_id):
        return None
    db.flush()
    record = lrepo.get_record(db, record_id)
    if record is None:
        return None
    user_prompt = build_context_for_record(settings, store, db, record)
    llm_meta: dict = {}
    llm_started = time.perf_counter()
    try:
        with llm_guard(rag):
            chat = model if model is not None else build_learning_chat_model(settings)
            decision = call_learning_model(
                chat, decision_system_prompt(), user_prompt, meta=llm_meta
            )
    except Exception as exc:  # noqa: BLE001
        llm_ms = int(round((time.perf_counter() - llm_started) * 1000))
        db.rollback()
        # rollback 会丢掉 running 更新（状态回到 pending）；只有已被取消才不续写
        rec = lrepo.get_record(db, record_id)
        if rec is None or rec.status in ("cancelled", "asked", "expired"):
            # 取消/已终结竞态：不再续写
            pass
        else:
            attempts = lrepo.mark_record_failed(
                db, record_id, f"{type(exc).__name__}: {exc}"[:500]
            )
            if attempts:
                if rec.trigger in ("review", "manual") and attempts >= 3:
                    _advance_review_cursor(settings, db, rec, now=now)
                register_record_failure(db, now)
            try:
                lrepo.set_record_llm_metrics(
                    db, record_id, llm_ms=llm_ms, llm_tokens=llm_meta.get("tokens")
                )
            except Exception:  # noqa: BLE001
                pass
            db.commit()
        return {"record_id": record_id, "status": "failed", "error": str(exc)[:300]}
    llm_ms = int(round((time.perf_counter() - llm_started) * 1000))
    try:
        lrepo.set_record_llm_metrics(
            db, record_id, llm_ms=llm_ms, llm_tokens=llm_meta.get("tokens")
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("写入学习调用指标失败（忽略）：%s", exc)

    # asked 追问（仅反馈快路径，且只问一次）
    need_info = str(decision.get("need_info") or "").strip()
    skip_reason = str(decision.get("skip_reason") or "").strip()
    if need_info and record.trigger == "feedback" and not (decision.get("actions") or []):
        now = datetime.now()
        res = db.execute(
            update(LearningRecord)
            .where(LearningRecord.id == int(record_id), LearningRecord.status == "running")
            .values(
                status="asked",
                question=need_info[:500],
                skip_reason=skip_reason[:300] or None,
                updated_at=now,
            )
        )
        if int(res.rowcount or 0) == 1:
            db.commit()
            reset_record_failure(db)
            db.commit()
            return {"record_id": record_id, "status": "asked", "question": need_info[:500]}
        db.commit()
        return {"record_id": record_id, "status": "cancelled_race"}

    applied_result = {"summary": skip_reason or "无动作", "applied": 0, "proposed": 0}
    if decision.get("actions"):
        try:
            applied_result = service.apply_decision(record, decision, db=db)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            rec = lrepo.get_record(db, record_id)
            if rec is not None and rec.status != "cancelled":
                attempts = lrepo.mark_record_failed(
                    db, record_id, f"{type(exc).__name__}: {exc}"[:500]
                )
                if attempts:
                    register_record_failure(db, now)
                try:
                    lrepo.set_record_llm_metrics(
                        db, record_id, llm_ms=llm_ms, llm_tokens=llm_meta.get("tokens")
                    )
                except Exception:  # noqa: BLE001
                    pass
            db.commit()
            return {"record_id": record_id, "status": "failed", "error": str(exc)[:300]}
    status = "applied" if (applied_result.get("applied") or applied_result.get("proposed")) else "noop"
    summary = applied_result.get("summary") or skip_reason or ("无动作" if status == "noop" else "")
    skip_text = skip_reason or (None if status == "applied" else summary)
    ok = lrepo.finish_record_running(
        db,
        record_id,
        status=status,
        summary=summary[:500],
        skip_reason=(skip_text or None),
    )
    if ok and record.trigger in ("review", "manual"):
        _advance_review_cursor(settings, db, record, now=now, learned=status == "applied" and bool(applied_result.get("applied")))
    if not ok:
        # 取消竞态：记录已被取消（已应用文件动作可按 learning_actions 撤销）
        logger.info("学习记录 #%s 处理完成但状态已被取消，保留动作可撤销", record_id)
    reset_record_failure(db)
    db.commit()
    return {
        "record_id": record_id,
        "status": status if ok else "cancelled_race",
        "summary": summary[:300],
        "applied": applied_result.get("applied", 0),
        "proposed": applied_result.get("proposed", 0),
        "results": applied_result.get("results", []),
    }


def _advance_review_cursor(settings, db, record, *, now: datetime | None = None, learned: bool = False) -> None:
    now = now or datetime.now()
    newest = _max_visible_message_id(db, int(record.conversation_id))
    fields = {"last_reviewed_message_id": newest, "last_reviewed_at": now}
    if learned:
        fields["last_learned_at"] = now
    try:
        lrepo.update_state(db, int(record.conversation_id), **fields)
    except Exception as exc:  # noqa: BLE001
        logger.debug("推进复盘游标失败：%s", exc)


def process_pending(
    settings,
    db,
    *,
    store=None,
    model=None,
    rag=None,
    limit: int = 5,
    now: datetime | None = None,
) -> list[dict]:
    """按优先级处理至多 limit 条 pending（熔断暂停期间不处理任何触发）。"""
    store = store or get_store(settings)
    processed: list[dict] = []
    for _ in range(max(1, int(limit or PENDING_BATCH_LIMIT))):
        if breaker_paused(db, now):
            break
        rec = lrepo.next_pending_record(db, now=now)
        if rec is None:
            break
        result = process_record(
            settings, db, int(rec.id), store=store, model=model, rag=rag, now=now
        )
        if result is None:
            continue
        processed.append(result)
    return processed


def tick(settings, db, *, store=None, model=None, rag=None, now: datetime | None = None) -> dict:
    """一次后台 tick：扫空闲会话 + 处理队列。"""
    now = now or datetime.now()
    created = scan_idle_conversations(settings, db, now=now)
    if created:
        db.commit()
    processed = process_pending(settings, db, store=store, model=model, rag=rag, now=now)
    return {"review_records_created": created, "processed": processed}


# ---------------- 后台线程 ----------------


class LearningWorkerThread:
    """学习队列 daemon 线程（每 5 分钟 + 事件唤醒）+ 独立技能消化 daemon 线程。

    P1-10：自动 digest 不再同步跑在队列线程上（慢调用会阻塞高优 feedback），
    改由 ``learning-digest`` 线程周期性执行；失败按 ``DIGEST_FAILURE_BACKOFF_S``
    退避，熔断暂停期间也不跑。
    """

    def __init__(
        self,
        settings,
        stop_event: threading.Event,
        *,
        rag=None,
        interval_s: float = 300.0,
        digest_backoff_s: float = DIGEST_FAILURE_BACKOFF_S,
    ):
        self.settings = settings
        self.stop_event = stop_event
        self.rag = rag
        self.interval_s = interval_s
        self.digest_backoff_s = digest_backoff_s
        self._thread: threading.Thread | None = None
        self._digest_thread: threading.Thread | None = None
        self._digest_backoff_until = 0.0

    def start(self) -> "LearningWorkerThread":
        self._thread = threading.Thread(target=self._run, name="learning-worker", daemon=True)
        self._thread.start()
        self._digest_thread = threading.Thread(target=self._digest_loop, name="learning-digest", daemon=True)
        self._digest_thread.start()
        return self

    def _run(self) -> None:
        try:
            from .repository import short_session

            with short_session() as db:
                count = mark_running_records_interrupted(db)
                if count:
                    logger.info("学习 worker 启动恢复：%d 条 running 记录标记 interrupted", count)
                try:
                    from .service import recover_applying_actions

                    rec = recover_applying_actions(get_store(self.settings), db)
                    if rec.get("total"):
                        logger.info("学习 worker 启动恢复 applying 动作：%s", rec)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("恢复 applying 动作失败：%s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("学习 worker 启动恢复失败：%s", exc)
        while not self.stop_event.is_set():
            _WAKE.wait(timeout=self.interval_s)
            _WAKE.clear()
            if self.stop_event.is_set():
                break
            try:
                from .repository import short_session

                with short_session() as db:
                    result = tick(self.settings, db, rag=self.rag)
                processed = result.get("processed") or []
                if processed:
                    logger.info("学习 worker 处理：%s", [(r.get("record_id"), r.get("status")) for r in processed])
                # 积压：本批打满上限说明可能还有 pending，立即再 tick（不白等 5 分钟）
                if len(processed) >= PENDING_BATCH_LIMIT:
                    _WAKE.set()
            except Exception as exc:  # noqa: BLE001
                logger.warning("学习 worker tick 失败：%s", exc)

    def _digest_loop(self) -> None:
        next_at = time.monotonic()
        while not self.stop_event.is_set():
            now_m = time.monotonic()
            if now_m < next_at:
                if self.stop_event.wait(timeout=next_at - now_m):
                    return
                continue
            failed = self._maybe_digest_tick()
            now_m = time.monotonic()
            if failed:
                self._digest_backoff_until = now_m + self.digest_backoff_s
                next_at = self._digest_backoff_until
            else:
                next_at = now_m + self.interval_s

    def _maybe_digest_tick(self) -> bool:
        """跑一次增量消化；返回是否失败（失败按退避间隔重试）。"""
        try:
            if not bool(effective_or(self.settings, "learning_skill_digest_enabled", False)):
                return False
            try:
                from .repository import short_session

                with short_session() as db:
                    if breaker_paused(db):
                        return False
            except Exception as exc:  # noqa: BLE001
                logger.debug("技能消化熔断检查失败：%s", exc)
            from ..cognition.digest import DigestBusyError, SkillDigestService

            try:
                report = SkillDigestService(self.settings, rag=self.rag).run(mode="changed", limit=2)
            except DigestBusyError:
                return False
            if int((report or {}).get("failed") or 0) > 0:
                logger.warning("技能消化增量 tick 部分失败：%d 项", int(report.get("failed") or 0))
                return True
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("技能消化增量 tick 失败：%s", exc)
            return True


def start_learning_loop(settings, stop_event: threading.Event, *, rag=None) -> LearningWorkerThread:
    worker = LearningWorkerThread(settings, stop_event, rag=rag)
    return worker.start()

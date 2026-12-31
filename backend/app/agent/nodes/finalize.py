"""finalize 节点：来源去重/联网附录/消息持久化/运行记录与 trace/标题后置（自 langgraph_agent.py 拆分）。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from sqlalchemy.orm import Session

from ...config import Settings
from ...db import repository as repo
from ...runtime_config import (
    chat_model_supports_vision,
    chat_provider_config,
    effective,
    effective_or,
)

logger = logging.getLogger(__name__)
from ..state import AgentState, EventBus
from .common import _bump_patch, _plan_hint
from ..utils import _strip_xml_tool_tags
from ..user_images import (
    KB_VISION_PATHS_KEY,
    USER_IMAGE_META_KEY,
    kb_vision_marker_json,
    persist_user_images,
)

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ..langgraph_agent import LangGraphAgentService  # 仅类型注解
from ...tracing import usage_summary, usage_summary_with_aux, write_trace

# 来源条数上限：只防病态超长列表。counter 是整轮对话的全局引用编号器
# （多轮 kb_search 持续递增），一个答案可能合法引用到 [100]+；因此上限放宽到
# 200，且**正文实际引用到的条目一律保留**（见 dedupe_sources / _fit_sources_bytes）。
MAX_SOURCES = 200
# messages.sources 是 MySQL TEXT（64KB），给 JSON 留余量；超出时优先缩正文、不丢被引用条目
SOURCES_MAX_BYTES = 58_000

# 引用编号识别：模型偶发用全角方括号写引用（［1］，实测 2026-12-04 会话 668
# 整篇如此）。识别口径必须与前端 citations.js 一致，否则会误判"正文没有引用"
# 而重复附录"参考来源"，被引用条目也失去保留豁免。
_CITE_DETECT_RE = re.compile(r"[［\[](\d{1,4})[］\]]")


def citation_indices(text: str) -> set[int]:
    """正文里出现的引用编号（全角/半角方括号都算），供来源保留与附录判定。"""
    return {int(m) for m in _CITE_DETECT_RE.findall(text or "")}


def _fill_cited_from_history(
    db: Session | None,
    conv_id: int | None,
    sources: list[dict],
    cited: set[int],
) -> list[dict]:
    """补齐正文引用到、本轮却没有产出的历史来源。

    引用编号已改为跨轮持续递增（counter / source_index_map 随检查点保留），
    历史回答里的 [n] 仍指向同一来源；但 state["sources"] 每轮只存本轮产出，
    所以历史来源要按需从会话历史补回，否则角标在本轮点不到来源卡片。
    同一编号在历史里出现多次（升级前的旧会话每轮重排）时取最早一次，与
    assign_source_index 的"首次分配"语义一致；本轮已有的编号优先（不做覆盖）。
    """
    if db is None or conv_id is None or not cited:
        return sources
    have: set[int] = set()
    for item in sources or []:
        try:
            have.add(int(item.get("index")))
        except (TypeError, ValueError):
            continue
    missing = cited - have
    if not missing:
        return sources
    try:
        history = repo.list_assistant_sources(db, conv_id)
    except Exception as exc:  # noqa: BLE001 - 补齐失败不能影响回答收尾
        logger.warning("历史来源补齐失败：%s", exc)
        return sources
    found: dict[int, dict] = {}
    for items in history:  # 旧→新：首次出现即首次分配，先到先得
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            if idx in missing and idx not in found:
                found[idx] = item
    if not found:
        return sources
    return [*(sources or []), *(found[i] for i in sorted(found))]


def _midturn_summary_boundary(
    history_row_ids: list[int],
    prefix_len: int,
    up_to: int,
    turn_row_ids: dict[int, int],
) -> int | None:
    """轮内压缩折叠边界（body 前 up_to 条）→ 对应的落库消息 id。

    body = [历史前缀消息] + [本轮 chain[persist_start:] 消息]；历史段按
    history_row_ids 一一对应（长度不一致时不猜，返回 None 走兜底压缩），
    本轮段按 turn_row_ids（chain 相对下标 → 行 id）定位。
    """
    if up_to <= 0:
        return None
    if up_to <= prefix_len:
        if len(history_row_ids) == prefix_len:
            return history_row_ids[up_to - 1]
        return None
    return turn_row_ids.get(up_to - prefix_len - 1)


def _dispatch_summary(state: AgentState, rt: dict | None) -> dict:
    """本轮派发汇总：轮数、子任务数、模式分布、错误与降级数。

    只做观测，不影响回答；结果从 reducer 保留的 subagent_results 派生，
    不新增 AgentState 字段（状态契约测试要求每个返回键都声明）。
    """
    results = [
        item
        for item in (state.get("subagent_results") or [])
        if isinstance(item, dict) and item.get("name")
    ]
    modes: dict[str, int] = {}
    models: dict[str, int] = {}
    profiles: dict[str, int] = {}
    errors = 0
    cancelled = 0
    for item in results:
        mode = str(item.get("mode") or "research")
        modes[mode] = modes.get(mode, 0) + 1
        model = str(item.get("model") or "").strip()
        if model:
            models[model] = models.get(model, 0) + 1
        profile = str(item.get("profile") or "").strip()
        if profile:
            profiles[profile] = profiles.get(profile, 0) + 1
        if item.get("error"):
            errors += 1
        if item.get("cancelled"):
            cancelled += 1
    return {
        "rounds": int(state.get("dispatch_rounds") or 0),
        "subtasks": len(results),
        "modes": modes,
        "models": models,
        "profiles": profiles,
        "errors": errors,
        "cancelled": cancelled,
        "downgraded": int((rt or {}).get("dispatch_downgraded") or 0),
    }


def _fit_sources_bytes(items: list[dict], cited: set[int]) -> list[dict]:
    """把来源 JSON 压到 TEXT 列可存的大小：优先缩正文，绝不丢被引用条目。"""

    def size(seq: list[dict]) -> int:
        try:
            return len(json.dumps(seq, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError):
            return 0

    if size(items) <= SOURCES_MAX_BYTES:
        return items
    trimmed = [dict(item) for item in items]
    for item in trimmed:
        content = item.get("content")
        if isinstance(content, str) and len(content) > 200:
            item["content"] = content[:200] + "…"
    if size(trimmed) <= SOURCES_MAX_BYTES:
        return trimmed
    for item in trimmed:
        content = item.get("content")
        if isinstance(content, str) and len(content) > 80:
            item["content"] = content[:80] + "…"
    if size(trimmed) <= SOURCES_MAX_BYTES:
        return trimmed
    # 仍超限：丢未引用条目，被引用条目永远保留
    keep = []
    for item in trimmed:
        try:
            idx = int(item.get("index"))
        except (TypeError, ValueError):
            idx = None
        if idx is not None and idx in cited:
            keep.append(item)
    if keep and size(keep) <= SOURCES_MAX_BYTES:
        return keep
    # 极端情况：被引用条目本身超限，清空正文只留元数据（角标仍可定位）
    minimal = []
    for item in keep or trimmed:
        slim = dict(item)
        slim["content"] = ""
        minimal.append(slim)
    return minimal


def dedupe_sources(
    sources: list[dict],
    limit: int = MAX_SOURCES,
    cited: set[int] | None = None,
) -> list[dict]:
    """来源去重、按引用编号排序，并保证正文 [n] 引用的条目全部保留。

    并行/混合工具调用时来源按完成顺序入账（实测出现过 [6,7,8,9,10,1,2,3]），
    不排序会让编号看起来乱序；按 index 去重后，cited 集合中的条目一律保留，
    上限只约束未被引用的其余条目（TEXT 列体积由 _fit_sources_bytes 兜底）。
    """
    deduped: list[dict] = []
    seen: set[str] = set()
    for item in sources or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("index") or item.get("content", ""))
        if key and key not in seen:
            seen.add(key)
            deduped.append(item)

    def _order(item: dict) -> tuple[int, int]:
        try:
            return (0, int(item.get("index")))
        except (TypeError, ValueError):
            return (1, 0)

    def _idx(item: dict) -> int | None:
        try:
            return int(item.get("index"))
        except (TypeError, ValueError):
            return None

    deduped.sort(key=_order)
    cited_set = cited or set()
    if cited_set:
        cited_items = [item for item in deduped if _idx(item) in cited_set]
        rest = [item for item in deduped if _idx(item) not in cited_set]
        if len(cited_items) >= limit:
            out = cited_items
        else:
            out = cited_items + rest[: limit - len(cited_items)]
        out.sort(key=_order)
        return _fit_sources_bytes(out, cited_set)
    return _fit_sources_bytes(deduped[:limit], cited_set)


def _scope_meta(state: AgentState) -> dict:
    """本轮限定范围的溯源信息（回放面板展示；空范围不落库）。"""
    paths = [str(p) for p in (state.get("kb_scope_paths") or [])]
    if not paths:
        return {}
    return {
        "label": state.get("kb_scope_label") or "",
        "files": paths[:20],
        "count": len(paths),
    }


def _quote_meta(state: AgentState) -> dict:
    """划选原文的溯源信息（只存元数据，不重复存全文）。"""
    quote = state.get("quote") or {}
    text = str(quote.get("text") or "")
    if not text:
        return {}
    return {
        "source": str(quote.get("source") or ""),
        "page": quote.get("page"),
        "chars": len(text),
        "context_chars": len(str(quote.get("context") or "")),
        "sha1": hashlib.sha1(text.encode("utf-8")).hexdigest()[:12],
    }


def _compute_latency_ms(deps, rt: dict) -> int:
    """本段实际执行耗时 + 挂起前累计；不含人工审批等待。

    段起点只存在于请求级 Deps（不进检查点）：跨进程恢复时不会拿到另一个
    进程的 perf_counter 基准，因此不会产生负数或异常巨值。
    """
    base = int(getattr(deps, "elapsed_ms", 0) or (rt or {}).get("elapsed_ms") or 0)
    started = float(getattr(deps, "started", 0.0) or 0.0)
    segment = (
        max(0, round((time.perf_counter() - started) * 1000))
        if started
        else 0
    )
    return base + segment


# ==== 函数体（原文）====
def _finalize_node(state: AgentState, runtime) -> dict:
    """第二参数是 LangGraph 按名注入的 Runtime；图外兜底直调时传 `runtime_of(deps)`。"""
    deps = runtime.context
    service: LangGraphAgentService = deps.service
    bus: EventBus = deps.bus
    db: Session | None = deps.db
    settings: Settings = service.settings
    rt: dict = state["runtime"]

    # 收尾阶段状态：客户端据此显示「正在核对来源与引用… / 快好了…」
    if bus is not None:
        bus.emit("status", {"phase": "finalizing", "text": "正在整理回答与来源…"})

    final_text = rt.get("final_text") or ""
    # 收尾清理：完整文本上再清一次 XML 工具标记 + strip（分片清理可能漏跨片标签）
    cleaned_final = _strip_xml_tool_tags(final_text).strip()
    if cleaned_final != final_text:
        final_text = cleaned_final
        rt["final_text"] = cleaned_final
    sources = state.get("sources") or []
    tool_trace = state.get("tool_trace") or []
    conv_id = rt.get("conv_id")

    # 空正文兜底：输出预算被思考吃光或上游卡死时可能一个字都没有。
    # 静默返回空回答且 status=ok 会让用户完全不知道发生了什么
    # （2026-09-24 实测 answer_len=0 / status=ok / 前端"没有回答"），
    # 这里降级为明确错误并推送 error 事件。
    if not final_text and rt.get("status") == "ok":
        rt["status"] = "error"
        _bump_patch(rt, "empty_answer")
        rt["error"] = rt.get("error") or (
            "本轮未产出正文（输出预算可能被思考耗尽，或上游流中断）。请重试；"
            "若反复出现，检查供应商状态或调高 max_tokens。"
        )
        bus.emit(
            "error",
            {
                "message": rt["error"],
                "phase": "finalize",
                "code": "empty_answer",
            },
        )

    # 收尾同步任务清单：纯推理/总结类步骤视为被最终回答覆盖，自动补完成；
    # 工具型步骤若仍未完成则保留未勾选状态（审计留痕，不假装完成）
    if db is not None and conv_id is not None and rt.get("status") == "ok":
        try:
            from ...todos import complete_steps_by_text, load_todos, plan_progress

            plan_steps = state.get("plan_steps") or []
            final_steps = [
                s for s in plan_steps if not _plan_hint(s).get("tool_hint")
            ]
            todos = load_todos(db, conv_id)
            if final_steps:
                todos = complete_steps_by_text(db, conv_id, final_steps) or todos
            if todos:
                state["todos"] = todos
                done, total, remaining = plan_progress(todos)
                state["plan_done_count"] = done
                bus.emit("todos", {"todos": todos})
                if total:
                    # 收尾也要发最终进度，否则右上角计数停留在上一次 plan_progress
                    bus.emit(
                        "plan_progress",
                        {
                            "done": done,
                            "total": total,
                            "current": (
                                remaining[0].get("text") if remaining else None
                            ),
                            "text": f"计划进度：已完成 {done}/{total} 步。",
                        },
                    )
        except Exception as exc:
            logger.warning("收尾任务清单同步失败：%s", exc)

    # 来源去重 + 按编号排序；正文引用到的 [n] 一律保留（编号跨轮持续递增，
    # 一轮答案可能引用到历史轮次的 [n]，按需从会话历史补回对应来源）
    cited_indices = citation_indices(final_text)
    sources = _fill_cited_from_history(db, conv_id, sources, cited_indices)
    deduped = dedupe_sources(sources, cited=cited_indices)

    # 联网来源自动附录：模型未标注 [n] 时补"参考来源"链接
    appendix = ""
    if final_text and not cited_indices:
        web_sources = [s for s in deduped if s.get("type") == "web" and s.get("url")]
        if web_sources:
            refs = "\n".join(
                f"{s.get('index')}. [{s.get('title', '来源')}]({s.get('url')})"
                for s in web_sources
            )
            appendix = f"\n\n**参考来源**\n{refs}"
            final_text += appendix
            rt["final_text"] = final_text

    # 答复核对：mutation ledger 里的关键事实（ID/金额/状态）若未出现在最终答复，
    # 追加一段系统核对块。只补结构化事实，不改写模型原文；必须在持久化之前，
    # 让落库文本与用户看到的文本一致。
    lint_appended = ""
    if final_text and rt.get("mutation_ledger"):
        try:
            if effective_or(settings, "agent_answer_lint", True):
                from ..answer_lint import apply_lint

                final_text, lint_appended, missing = apply_lint(
                    final_text, rt.get("mutation_ledger") or []
                )
                rt["final_text"] = final_text
                if lint_appended:
                    _bump_patch(rt, "answer_lint")
                    rt["answer_lint_missing"] = len(missing)
        except Exception as exc:
            logger.warning("答复核对失败：%s", exc)

    # ---- 崩溃续跑幂等（P1-12）----
    # 进程在 finalize 落库中途被杀，/agent/continue 会重跑 finalize：用本轮
    # turn_id 作守护标记（app_meta），消息已落库就跳过消息块、运行记录已写
    # 就跳过运行记录/学习钩子，避免 MySQL 重复行。
    finalize_digest = ""
    already_saved_messages = False
    already_finalized = False
    if db is not None and conv_id is not None:
        finalize_digest = str(rt.get("turn_id") or "")
        if not finalize_digest:
            finalize_digest = hashlib.sha1(
                f"{state.get('question') or ''}|{final_text}".encode("utf-8")
            ).hexdigest()[:16]
        try:
            already_saved_messages = (
                repo.get_meta(db, f"turn_saved:{conv_id}") == finalize_digest
            )
            already_finalized = (
                repo.get_meta(db, f"finalize_done:{conv_id}") == finalize_digest
            )
        except Exception as exc:  # noqa: BLE001 - 读不到标记按首次收尾
            logger.debug("读取 finalize 幂等标记失败：%s", exc)
            try:
                db.rollback()
            except Exception:
                pass

    # 持久化 user 消息 + assistant 消息
    assistant_msg = None
    messages_saved_ok = already_saved_messages
    # 本轮新增消息在 chain[persist_start:] 中的下标 → 落库行 id（轮内自动压缩
    # 摘要推进边界时要定位被折叠的最后一条消息）
    turn_row_ids: dict[int, int] = {}

    def _remember_turn_row(index: int, row) -> None:
        row_id = getattr(row, "id", None)
        if row_id is not None:
            try:
                turn_row_ids[index] = int(row_id)
            except (TypeError, ValueError):
                pass

    if db is not None and conv_id is not None and not already_saved_messages:
        try:
            # 工具轮消息持久化（缓存前缀保真 + 跨轮工具记忆）：
            # AIMessage(带 tool_calls) -> role='assistant'，content 为
            # {"__tool_calls__": [...]} 标记 JSON；
            # ToolMessage -> role='tool'，content 原样（slim 版），
            # tool_trace 存 [{"tool_call_id","name"}] 供重建配对。
            # 否则下一 run 从 DB 重建历史时缺少工具轮，前缀与上一 run
            # 末次调用不一致 → DeepSeek 缓存整体失效（实测编码任务
            # 命中率仅 21-59%，简单问答 92%）。
            # 纯追加链落库：从 persist_start（本轮 D 块起点）开始按链顺序
            # 持久化 system（D 块/轮内提示）、tool、工具轮 assistant 行，
            # 用户问题行插在链中的对应位置——下一轮从 DB 重建的历史与
            # 上一轮实际发送的消息逐字节一致（DeepSeek 缓存前缀保真）。
            chain = state.get("messages") or []
            persist_start = state.get("persist_start")
            if persist_start is None:
                # 兜底（异常路径）：最后一个 HumanMessage 之后
                persist_start = 0
                for idx in range(len(chain) - 1, -1, -1):
                    if isinstance(chain[idx], HumanMessage):
                        persist_start = idx + 1
                        break
            def _save_user_row():
                # 带图问题：图片引用记在 user 行 tool_trace 的内部元数据里，
                # 历史重建时按引用还原多模态 HumanMessage（前缀缓存保真）
                images = state.get("images") or []
                user_trace = None
                if images and chat_model_supports_vision(settings):
                    refs = persist_user_images(settings, images)
                    if refs:
                        user_trace = [{USER_IMAGE_META_KEY: refs}]
                return repo.add_message(
                    db,
                    conv_id,
                    "user",
                    state["question"],
                    tool_trace=user_trace,
                )

            q_inserted = False
            for j, m in enumerate(chain[persist_start:]):
                if isinstance(m, HumanMessage):
                    kb_paths = (getattr(m, "additional_kwargs", None) or {}).get(
                        KB_VISION_PATHS_KEY
                    )
                    if isinstance(kb_paths, list) and kb_paths:
                        # 知识库检索图注入消息：只存文本 + 图片路径标记（不存
                        # base64），重建时由 agent 节点按路径加载后展开
                        row = repo.add_message(
                            db,
                            conv_id,
                            "system",
                            kb_vision_marker_json(str(m.content or ""), kb_paths),
                        )
                        _remember_turn_row(j, row)
                        continue
                    if not q_inserted:
                        row = _save_user_row()
                        _remember_turn_row(j, row)
                        q_inserted = True
                    continue
                if isinstance(m, SystemMessage):
                    row = repo.add_message(db, conv_id, "system", m.content)
                    _remember_turn_row(j, row)
                elif isinstance(m, ToolMessage):
                    row = repo.add_message(
                        db,
                        conv_id,
                        "tool",
                        m.content if isinstance(m.content, str) else str(m.content),
                        tool_trace=[
                            {
                                "tool_call_id": m.tool_call_id or "",
                                "name": m.name or "",
                            }
                        ],
                    )
                    _remember_turn_row(j, row)
                elif isinstance(m, AIMessage) and getattr(m, "tool_calls", None):
                    marker = {"__tool_calls__": list(m.tool_calls)}
                    # DeepSeek 思考模式的 reasoning_content 需随消息原样传回，
                    # **空字符串也必须回传空串**（否则下次请求 400）——
                    # 无条件写入 marker（模型未输出时存空串）
                    reasoning = (getattr(m, "additional_kwargs", {}) or {}).get(
                        "reasoning_content"
                    )
                    marker["__reasoning__"] = (
                        reasoning if reasoning is not None else ""
                    )
                    # Anthropic 格式的思考块（含 signature）也要落库：下一轮从
                    # DB 重建历史时若不带上，工具轮同样会 400（回传要求跨轮成立）
                    thinking_blocks = (
                        getattr(m, "additional_kwargs", {}) or {}
                    ).get("anthropic_thinking")
                    if thinking_blocks:
                        marker["__thinking__"] = list(thinking_blocks)
                    row = repo.add_message(
                        db,
                        conv_id,
                        "assistant",
                        json.dumps(marker, ensure_ascii=False),
                    )
                    _remember_turn_row(j, row)
                # 无 tool_calls 的 AIMessage（最终回答）单独落库，这里跳过
            if not q_inserted:
                _save_user_row()
            if rt.get("status") != "stopped" and final_text:
                assistant_msg = repo.add_message(
                    db,
                    conv_id,
                    "assistant",
                    final_text,
                    tool_trace=tool_trace,
                    sources=deduped,
                )
            messages_saved_ok = True
            try:
                repo.set_meta(db, f"turn_saved:{conv_id}", finalize_digest)
            except Exception as exc:  # noqa: BLE001 - 标记写失败只影响幂等
                logger.debug("写入 turn_saved 标记失败：%s", exc)
                try:
                    db.rollback()
                except Exception:
                    pass
        except Exception as exc:
            # 单条落库失败会让 Session 处于 failed 事务，后续写入全部连带失败
            # （2026-09-24 实测：tool_trace 溢出后 agent_runs 与轨迹压缩一起丢）
            db.rollback()
            logger.warning("保存对话消息失败：%s", exc)

    # 轮内自动压缩摘要落库：把本轮工具循环中途生成的摘要与折叠边界写入会话，
    # 上下文面板立即反映压缩结果，下一轮 prepare 直接用新摘要不再重复压缩。
    if (
        db is not None
        and conv_id is not None
        and messages_saved_ok
        and not already_saved_messages
        and isinstance(getattr(deps, "turn_compact", None), dict)
    ):
        try:
            tc = deps.turn_compact or {}
            summary = str(tc.get("summary") or "").strip()
            up_to = int(tc.get("up_to") or 0)
            boundary_id = None
            if summary and up_to > 0 and not tc.get("failed"):
                prefix_len = len(getattr(deps, "prefix_messages", None) or [])
                hist_ids: list[int] = []
                for item in state.get("history_row_ids") or []:
                    try:
                        hist_ids.append(int(item))
                    except (TypeError, ValueError):
                        continue
                boundary_id = _midturn_summary_boundary(
                    hist_ids, prefix_len, up_to, turn_row_ids
                )
            if boundary_id:
                repo.save_summary(db, conv_id, summary, int(boundary_id))
                rt["midturn_summary_saved"] = int(boundary_id)
                logger.info(
                    "轮内自动压缩摘要落库：conv=%s 边界消息=%s 摘要=%d 字",
                    conv_id,
                    boundary_id,
                    len(summary),
                )
            elif summary or tc.get("failed"):
                # 映射不到边界（续跑重建前缀/消息未落库等）：按 DB 窗口兜底压缩
                saved, _window = service.context.compact_conversation(db, conv_id)
                if saved:
                    rt["midturn_summary_saved"] = True
                    logger.info(
                        "轮内自动压缩摘要兜底落库：conv=%s 摘要=%d 字",
                        conv_id,
                        len(saved),
                    )
        except Exception as exc:
            logger.warning("轮内自动压缩摘要落库失败：%s", exc)
            try:
                db.rollback()
            except Exception:
                pass

    # 会话进程通知已随 D 块进入本轮模型输入且消息已落库 → 标记 delivered
    process_notice_ids = rt.get("process_notice_ids") or []
    if (
        db is not None
        and conv_id is not None
        and process_notice_ids
        and messages_saved_ok
        and not already_saved_messages
        and (bool(rt.get("calls")) or not rt.get("error"))
    ):
        try:
            from ...session_processes import deliver_process_notices

            deliver_process_notices(db, [str(i) for i in process_notice_ids])
        except Exception as exc:
            logger.warning("标记进程通知已投递失败：%s", exc)

    # 决策运行记录 + 结构化 trace（可观测性）
    run_record = None
    run_summary_payload = None
    if db is not None and not already_finalized:
        try:
            run_status = (
                "stopped"
                if rt.get("status") == "stopped"
                else "error"
                if rt.get("error")
                else "ok"
            )
            # 记录本次运行实际使用的模型：用量面板按模型/峰谷价估算成本
            try:
                chat_model = (chat_provider_config(settings) or {}).get("model")
            except Exception:
                chat_model = None
            dispatch_meta = _dispatch_summary(state, rt)
            run_usage = {
                **usage_summary_with_aux(),
                "model": chat_model,
                    "last_call": rt.get("token_usage"),
                    # 逐调用遥测：input/output/cache_read，定位轮内断链
                    "calls": rt.get("calls") or [],
                    # 分阶段耗时：prepare/dispatch/subagent/merge/agent/tools/finalize + TTFT
                    "timings": dict(rt.get("timings") or {}),
                    # 工具定义哈希（缓存前缀监测）：与上一 run 对比，
                    # 变化说明前缀被破坏，命中率可能下降
                    "tools_hash": rt.get("tools_hash"),
                    # 工具语义哈希（按名称排序，忽略顺序）：与 tools_hash 不同
                    # 但此项相同 = 仅顺序变化（同样断缓存）；两项都变 = 集合变化
                    "tools_hash_canonical": rt.get("tools_hash_canonical"),
                    # 分层缓存指纹（P1-11/P2-17）：系统核 / 工具面顺序 / D 块键
                    # 版本，配合 chain_hashes 定位失配发生在哪一层
                    "core_hash": rt.get("core_hash"),
                    "tools_ordered_hash": rt.get("tools_ordered_hash"),
                    "dblock_hashes": rt.get("dblock_hashes"),
                    # 会话级工具面漂移（基准来自 app_meta tool_surface:<conv>）
                    "tools_surface_drift": rt.get("tools_surface_drift"),
                    # 工具面体积（字符数）：每次调用都在输入里（缓存命中时也计费），
                    # 用于验收"工具瘦身"并防止无意识膨胀
                    "tools_chars": rt.get("tools_chars"),
                    # 提示词/静态动态段的字符遥测（会话面板上下文组成细分）：
                    # system_core_chars=模板+工具规则+全局约束，skills_catalog_chars /
                    # kb_inventory_chars 把技能目录与文档清单拆开；只做展示与统计。
                    "system_core_chars": rt.get("system_core_chars"),
                    "static_dynamic_chars": rt.get("static_dynamic_chars"),
                    "skills_catalog_chars": rt.get("skills_catalog_chars"),
                    "kb_inventory_chars": rt.get("kb_inventory_chars"),
                    "kb_inventory": rt.get("kb_inventory"),
                    # 工具面分项（core vs MCP）：定位体积来源，防止 MCP 静默膨胀
                    "tools_breakdown": rt.get("tools_breakdown"),
                    # 技能索引统计（可见数/names-only/字符数/签名）：验证不再静默截断
                    "skills_index": rt.get("skills_index"),
                    # 记忆索引统计（生效/展示条数、token、版本）：验收常驻目录体积
                    "memory_index": rt.get("memory_index"),
                    # 本轮实际使用的提示词模板/片段版本（只做溯源，不进消息）
                    "prompt": rt.get("prompt") or {},
                    # 子代理 LLM 调用数（并行分支共享预算）：与父级 token 用量分开看
                    "subagent_llm_calls": int(
                        getattr(deps, "subagent_llm_calls", 0) or 0
                    ),
                    # 轮内纠偏补丁触发次数（P1-3）：按数据淘汰补丁，而不是只增不减
                    "patches": dict(rt.get("patches") or {}),
                    # 轮内自动压缩次数与摘要字数（工具循环中途上下文超水位触发）
                    "midturn_compactions": int(rt.get("midturn_compactions") or 0),
                    "midturn_summary_chars": int(
                        rt.get("midturn_summary_chars") or 0
                    ),
                    # 写后回读/答复核对的观测值：mutation 数 + 缺口事实数
                    "mutation_count": len(rt.get("mutation_ledger") or []),
                    "answer_lint_missing": rt.get("answer_lint_missing"),
                    # 消息链指纹（缓存前缀监测）：下一轮与本轮做前缀比对，
                    # 首个分歧位置即前缀命中断点。chain_hashes 取本轮最后一次
                    # 模型调用实际发送的完整链（含工具轮与视觉展开内容）；
                    # prep_chain_len 保留 prepare 初始链长度便于定位
                    "chain_len": (
                        rt.get("last_sent_chain_len")
                        if rt.get("last_sent_chain_len") is not None
                        else rt.get("chain_len")
                    ),
                    "prep_chain_len": rt.get("chain_len"),
                    "last_call_chain_len": (
                        rt.get("last_sent_chain_len")
                        if rt.get("last_sent_chain_len") is not None
                        else rt.get("chain_len")
                    ),
                    # prepare 阶段与上一 run 的链指纹首个分歧位置（None=纯追加命中）
                    "chain_divergence": rt.get("chain_divergence"),
                    # 续跑历史前缀诊断（P2-16）：memory_cache=复用挂起前缀；
                    # db_rebuild=进程重启后从 DB 重建（可能断一次缓存）
                    "resume_prefix": (
                        getattr(deps, "prefix_diagnostics", None) or None
                    ),
                    "chain_hashes": (
                        rt.get("last_sent_chain_hashes")
                        or rt.get("chain_hashes")
                        or []
                    ),
                    # 本轮范围/划选溯源（回放面板展示；只存元数据）
                    "kb_scope": _scope_meta(state),
                    "quote": _quote_meta(state),
                # 子代理派发汇总：轮数/子任务数/模式/错误/降级
                "dispatch": dispatch_meta,
            }
            run = repo.create_agent_run(
                db,
                conversation_id=conv_id,
                question=state["question"],
                plan=state.get("plan_steps") or [],
                tool_trace=tool_trace,
                answer_len=len(final_text),
                latency_ms=_compute_latency_ms(deps, rt),
                status=run_status,
                error=rt.get("error"),
                token_usage=run_usage,
                message_id=getattr(assistant_msg, "id", None),
            )
            run_record = run
            try:
                run_summary_payload = repo.run_summary(run)
            except Exception:
                run_summary_payload = None
            try:
                repo.set_meta(db, f"finalize_done:{conv_id}", finalize_digest)
            except Exception as exc:  # noqa: BLE001
                logger.debug("写入 finalize_done 标记失败：%s", exc)
                try:
                    db.rollback()
                except Exception:
                    pass
            write_trace(
                settings,
                run.id,
                {
                    "conversation_id": conv_id,
                    "question": state["question"][:1000],
                    "plan": state.get("plan_steps") or [],
                    "tool_trace": tool_trace,
                    "answer_len": len(final_text),
                    "latency_ms": _compute_latency_ms(deps, rt),
                    "status": run_status,
                    "error": rt.get("error"),
                    "memory_hits": (state.get("memory_hits") or [])[:5],
                    "memory_index": rt.get("memory_index"),
                    "todos": state.get("todos") or [],
                    "plan_done_count": state.get("plan_done_count", 0),
                    "subagents": int(state.get("subagent_round_count") or 0),
                    "subagent_llm_calls": int(
                        getattr(deps, "subagent_llm_calls", 0) or 0
                    ),
                    "usage": usage_summary(),
                    "calls": rt.get("calls") or [],
                    "timings": dict(rt.get("timings") or {}),
                    "prompt": rt.get("prompt") or {},
                    # mutation 账本（只留前 20 条）：排查回读/答复核对问题
                    "mutation_ledger": (rt.get("mutation_ledger") or [])[:20],
                    "answer_lint_missing": rt.get("answer_lint_missing"),
                    "kb_scope": _scope_meta(state),
                    "quote": _quote_meta(state),
                    "dispatch": dispatch_meta,
                },
            )
        except Exception as exc:
            db.rollback()
            logger.warning("写入 Agent 运行记录失败：%s", exc)

    # 学习闭环 V2 finalize 钩子（实践账本 + 学习台账 + tool 记录回填 + task_end 触发）
    if db is not None and conv_id is not None and not already_finalized:
        try:
            from ...cognition.store import get_store
            from ...learning.worker import on_finalize as learning_on_finalize

            learning_on_finalize(
                settings,
                db,
                get_store(settings),
                conversation_id=int(conv_id),
                state=state,
                rt=rt,
                final_text=final_text,
                message_id=getattr(assistant_msg, "id", None),
                run_id=getattr(run_record, "id", None),
                rag=getattr(service, "rag", None),
            )
        except Exception as exc:
            logger.warning("学习闭环收尾钩子失败：%s", exc)

    # 会话交接：本会话若是交接子会话，收尾时回写最终状态与有界 recap
    # 用请求级 db 同一会话写（repo.set_handoff_status 自带 commit）。不要另开短会话：
    # SQLite 单写者，本会话此时通常还有未提交写事务（学习闭环 flush-only 等），
    # 独立连接会等满 30s busy_timeout 后 database is locked，交接被兜底误标 failed。
    if db is not None and conv_id is not None and not already_finalized:
        try:
            if repo.get_handoff_child(db, conv_id) is not None:
                handoff_status = (
                    "cancelled"
                    if rt.get("status") == "stopped"
                    else "failed"
                    if rt.get("error")
                    else "done"
                )
                repo.set_handoff_status(
                    db,
                    conv_id,
                    handoff_status,
                    recap=final_text or "",
                    run_id=getattr(run_record, "id", None),
                )
        except Exception as exc:
            logger.warning("回写交接状态失败：%s", exc)
            try:
                db.rollback()
            except Exception:
                pass

    # 原生检查点裁剪：每线程只留最近 N 条快照
    # （每 superstep 一条含完整 messages 的快照，长会话会让 checkpoints.sqlite 单调增长；
    #   实测曾到 700MB+。收尾时无未完成任务，裁剪不会碰挂起中的线程。）
    if conv_id is not None:
        # 本轮已正常收尾：历史前缀缓存不再需要（挂起路径不会走到 finalize）
        try:
            getattr(service, "_pending_prefix", {}).pop(conv_id, None)
        except Exception:
            pass
        # 工具执行台账清理（仅在本轮消息已落库时清；落库失败保留台账供
        # continue 回放，避免重复副作用）
        if db is not None and (messages_saved_ok or already_saved_messages or already_finalized):
            try:
                repo.delete_meta_by_prefix(db, f"tool_exec:{conv_id}:")
            except Exception as exc:  # noqa: BLE001
                logger.debug("清理工具执行台账失败：%s", exc)
        try:
            saver = deps.service.checkpoint_saver
            if saver is not None:
                from ...native_checkpoint import prune_thread

                keep = int(effective(settings, "checkpoint_keep_per_thread") or 20)
                prune_thread(saver, f"conv:{conv_id}", keep=keep)
        except Exception as exc:
            logger.warning("裁剪原生检查点失败：%s", exc)

    # 标题后置：后台已生成则推送给前端更新（未完成则由会话刷新兜底）
    title_thread = deps.title_thread
    if title_thread is not None and title_thread.is_alive():
        title_thread.join(timeout=1.0)
    if deps.title_holder:
        # 带上会话号：流式期间用户可能已切走，前端必须按 id 更新而不是当前会话
        bus.emit(
            "title",
            {"title": deps.title_holder[0], "conversation_id": conv_id},
        )

    # 附录作为 token 补发 + done
    extra_text = appendix + lint_appended
    if extra_text:
        bus.emit("token", extra_text)
    bus.emit(
        "done",
        {
            "ok": True,
            "stopped": rt.get("status") == "stopped",
            "sources": deduped,
            "tool_trace": tool_trace,
            # 每轮用量折叠行即时展示（历史由消息接口的 run 字段带回）
            "run": run_summary_payload,
        },
    )

    # 长任务轨迹压缩（P1）：工具调用 >= 3 次时生成过程摘要，下次提问注入。
    # 放在 done **之后**，并且放到独立后台线程 + 独立短会话：它是一次 LLM
    # 调用，不能拖住生成器退出（生成器不退 → API 不释放会话锁 → 立即追问 409）。
    if (
        effective(settings, "trajectory_compress_enabled")
        and conv_id is not None
        and len(tool_trace) >= 3
    ):
        # 快照数据再起线程：节点返回后 state 可能被 LangGraph 复用，不能持有引用
        question_snapshot = state["question"]
        plan_snapshot = list(state.get("plan_steps") or [])
        trace_snapshot = list(tool_trace)

        def _compress_in_background() -> None:
            bg_db = None
            try:
                from ...db.database import SessionLocal, db_ready

                if not db_ready or SessionLocal is None:
                    return
                bg_db = SessionLocal()
                from ...trajectory import compress_trajectory

                service.rag.acquire_llm()
                try:
                    compress_trajectory(
                        service.context._invoke,
                        bg_db,
                        conv_id,
                        question_snapshot,
                        plan_snapshot,
                        trace_snapshot,
                    )
                finally:
                    service.rag.release_llm()
            except Exception as exc:
                logger.warning("轨迹压缩失败：%s", exc)
                if bg_db is not None:
                    try:
                        bg_db.rollback()
                    except Exception:
                        pass
            finally:
                if bg_db is not None:
                    try:
                        bg_db.close()
                    except Exception:
                        pass

        threading.Thread(
            target=_compress_in_background,
            daemon=True,
            name=f"trajectory-{conv_id}",
        ).start()
    return {}


# ============================================================
# 条件路由
# ============================================================



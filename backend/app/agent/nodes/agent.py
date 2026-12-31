"""agent 节点：LLM 并发锁内流式生成，工具轮判定（缓冲/XML 兜底），预算与强制收尾（自 langgraph_agent.py 拆分）。"""

from __future__ import annotations

import json
import logging
import queue as _queue
import re
import threading as _threading
import time


from ...config import Settings
from ...llm_text import extract_thinking_blocks, extract_thinking_text, message_text
from ...runtime_config import chat_model_supports_vision, effective, effective_or

logger = logging.getLogger(__name__)
from ..state import AgentState, EventBus
from .common import _bump_patch, _iteration_limit
from .prompts import (
    EMPTY_RETRY_HINT,
    LAST_CALL_WARNING,
    PLAN_SUBMIT_HINT,
    PLAN_SUBMIT_HINT_FORCED,
    XML_RETRY_HINT,
    dispatch_cap_notice,
    dispatch_ignored_notice,
    downgraded_notice,
    plan_remaining_notice,
)
from .subagent import (
    _parse_declared_subtasks,
    _split_declaration,
)
from ..utils import (
    _XML_TOOL_MARKERS,
    _chain_fingerprints,
    _normalize_tool_markers,
    _parse_xml_tool_calls,
    _strip_xml_tool_tags,
)
from ..user_images import KB_VISION_PATHS_KEY

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ..langgraph_agent import LangGraphAgentService  # 仅类型注解
from ...tracing import cache_tokens_from_usage, get_usage_collector

# ==== 函数体（原文）====
_STREAM_DONE = object()


def _elapsed_ms(rt: dict, deps) -> int:
    """本轮已执行的纯耗时（毫秒），跨挂起累计但不含人工审批等待。

    优先用 Deps 的本段起点：挂起/崩溃续跑时 state.runtime 里的 `started`
    是上一段（甚至上次开机）的 perf_counter 基准，直接相减会把审批等待和
    停机时间算进去（实测回放里出现 8 小时的首 token 与相对时刻）。
    图外直调（测试/兜底）没有 Deps.started 时退回状态时钟。
    """
    started = float(getattr(deps, "started", 0.0) or 0.0)
    if started:
        base = int(getattr(deps, "elapsed_ms", 0) or 0)
        return base + max(0, round((time.perf_counter() - started) * 1000))
    state_started = float((rt or {}).get("started") or 0.0)
    if state_started:
        return max(0, round((time.perf_counter() - state_started) * 1000))
    return 0
_DEFAULT_STALL_TIMEOUT_S = 150.0
# 空正文重试上限：思考模式下一次 32000 输出预算全被 reasoning 吃光并不罕见
# （2026-09-24 实测），只给一次机会太紧；重试轮本身已改用无思考模型。
_EMPTY_RETRY_LIMIT = 2


def _should_retry_empty(
    *,
    tool_calls: list,
    merged_text: str,
    usage: dict | None,
    forced_final: bool,
    status: str | None,
    retry_count: int,
    limit: int = _EMPTY_RETRY_LIMIT,
) -> bool:
    """是否给一次"带明确指令的空正文重试"。

    命中条件：本轮没有工具调用、正文为空、不是强制收尾、且模型**确实产生过
    输出**（output_tokens>0，说明是被长度上限截断而非真空响应）。
    重试次数受 limit 约束，且计数需每轮重置（见 prepare/langgraph_agent 的
    empty_retry_count 初始化，checkpointer 会把 state 跨轮带下去）。
    """
    if tool_calls or forced_final or status == "stopped":
        return False
    if merged_text.strip():
        return False
    if any(marker in merged_text for marker in _XML_TOOL_MARKERS):
        return False
    if int((usage or {}).get("output_tokens") or 0) <= 0:
        return False
    return retry_count < limit


class _StreamError:
    """守护线程捕获的传输异常。"""

    __slots__ = ("exc",)

    def __init__(self, exc: Exception) -> None:
        self.exc = exc


def _should_warn_last_call(
    *,
    has_tools: bool,
    plan_steps: list | None,
    remaining_calls: int,
    forced_final: bool,
    warned: bool,
) -> bool:
    """还剩最后一次工具调用（且有计划步骤）时，是否插入"补充检索"提示。"""
    return (
        has_tools
        and bool(plan_steps)
        and remaining_calls == 1
        and not forced_final
        and not warned
    )


def _should_retry_xml(
    *,
    tool_calls: list,
    merged_text: str,
    forced_final: bool,
    retry_count: int,
    limit: int = 2,
) -> bool:
    """XML 工具调用标记存在但解析失败时，是否给一次纠正重试（有界）。"""
    return (
        not tool_calls
        and any(m in merged_text for m in _XML_TOOL_MARKERS)
        and not forced_final
        and retry_count < limit
    )


# 计划提交硬约束的推回上限（整个用户轮内）；与 plan_push 同量级
_PLAN_SUBMIT_PUSH_LIMIT = 3


def _should_push_plan_submit(
    *,
    plan_only: bool,
    tool_calls: list,
    merged_text: str,
    status: str | None,
    push_count: int,
    limit: int = _PLAN_SUBMIT_PUSH_LIMIT,
) -> bool:
    """计划模式中"无工具调用就要收尾"时，是否推回一轮要求提交计划。

    进入计划模式后只有两条合法路径：继续调只读工具探索，或调用
    exit_plan_mode 提交结构化步骤。无工具调用直接收尾=把计划写成了正文，
    确认卡永不出现（2026-10-10 OpenCode Go 网关实测）；推回并附明确
    提示，次数受 limit 约束（计数每轮重置，见 prepare）。
    空正文场景交由既有空正文重试处理，这里要求有正文才算"以正文交计划"；
    夹 XML 工具标记的输出交由 xml 重试处理，两条提示不叠加。
    刻意**不看 forced_final**：预算耗尽先触发强制收尾、提示语是"汇报进度"
    （2026-10-10 实测 22 步探索后正是这条路径），但计划还没提交——此时必须
    给最后的提交机会（工具在强制收尾前 2 轮仍绑定，可调用 exit_plan_mode）。
    """
    return (
        plan_only
        and not tool_calls
        and bool(merged_text.strip())
        and not any(m in merged_text for m in _XML_TOOL_MARKERS)
        and status != "stopped"
        and push_count < limit
    )


def _stall_timeout(settings: Settings) -> float:
    raw = effective(settings, "agent_llm_stall_timeout_s")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = _DEFAULT_STALL_TIMEOUT_S
    return value if value > 0 else _DEFAULT_STALL_TIMEOUT_S


def _compose_model_messages(
    state_messages: list, prefix: list, insert_at: int
) -> list:
    """把 Deps 里的历史前缀插回静态前缀之后，组成实际发给模型的消息链。"""
    if not prefix:
        return list(state_messages)
    return (
        list(state_messages[:insert_at])
        + list(prefix)
        + list(state_messages[insert_at:])
    )


def _strip_model_prefix(
    messages: list, prefix_len: int, insert_at: int
) -> list:
    """模型消息落回 state 前剔除只用于本次调用的历史前缀。"""
    if not prefix_len:
        return messages
    return messages[:insert_at] + messages[insert_at + prefix_len:]


_VISUAL_QUESTION_RE = re.compile(
    r"图|形状|推理|选项|如图|折线|柱状|表格|图表|例\s*\d+|"
    r"第\s*\d+\s*题|第[一二三四五六七八九十]+\s*题"
)


def _kb_image_paths_from_state(state_messages: list, limit: int) -> list[str]:
    """从本轮（最后一条 HumanMessage 之后）的 ToolMessage 中提取 KB 图片路径。"""
    start = 0
    for index, message in enumerate(state_messages):
        if isinstance(message, HumanMessage):
            start = index
    paths: list[str] = []
    seen: set[str] = set()
    for message in state_messages[start:]:
        if not isinstance(message, ToolMessage):
            continue
        content = getattr(message, "content", None)
        if not isinstance(content, str):
            continue
        try:
            data = json.loads(content)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            for image in item.get("images") or []:
                path = str(image.get("path") or "")
                if path and path not in seen:
                    seen.add(path)
                    paths.append(path)
                    if len(paths) >= limit:
                        return paths
    return paths


KB_VISION_TEXT = (
    "以下是本轮知识库检索命中的图片（题目图形/表格/选项）。"
    "请结合这些图片与上面的检索文本作答，图片内容优先。"
)


def _kb_vision_placeholder(
    paths: list[str], text: str = KB_VISION_TEXT
) -> HumanMessage:
    """知识库检索图占位消息（只带图片路径，不把 base64 写进状态/检查点/库）。

    由 tools 节点按固定位置追加进消息链、随 finalize 落库（system 行标记）；
    模型调用前由 `_expand_kb_vision_messages` 在同一位置展开为图片内容，
    保证轮内多次工具往返与跨轮重建都是纯追加、逐字节一致。
    """
    return HumanMessage(
        content=text,
        additional_kwargs={KB_VISION_PATHS_KEY: [str(p) for p in paths]},
    )


def _vision_message(
    data_urls: list[str], text: str = KB_VISION_TEXT
) -> HumanMessage:
    content: list[dict] = [{"type": "text", "text": text}]
    content.extend(
        {"type": "image_url", "image_url": {"url": url}} for url in data_urls
    )
    return HumanMessage(content=content)


def _expand_kb_vision_messages(messages: list, rag, settings) -> list:
    """把链上的知识库视觉占位消息展开为多模态 HumanMessage（模型调用前）。"""
    if not any(
        isinstance(m, HumanMessage)
        and (getattr(m, "additional_kwargs", None) or {}).get(
            KB_VISION_PATHS_KEY
        )
        for m in messages
    ):
        return messages
    limit = int(effective(settings, "kb_vision_max_images") or 3)
    vision_ok = chat_model_supports_vision(settings)
    out: list = []
    for m in messages:
        paths = (
            (getattr(m, "additional_kwargs", None) or {}).get(
                KB_VISION_PATHS_KEY
            )
            if isinstance(m, HumanMessage)
            else None
        )
        if not isinstance(paths, list) or not paths:
            out.append(m)
            continue
        urls = (
            rag.load_image_data_urls([str(p) for p in paths], limit)
            if vision_ok and rag is not None
            else []
        )
        text = str(m.content or KB_VISION_TEXT)
        if urls:
            logger.info("主模型视觉：注入 %d 张知识库图片", len(urls))
            out.append(_vision_message(urls, text))
        else:
            out.append(HumanMessage(content=text))
    return out


def _agent_node(state: AgentState, runtime) -> dict:
    """第二参数是 LangGraph 按名注入的 Runtime；请求级依赖取 `runtime.context`。"""
    deps = runtime.context
    service: LangGraphAgentService = deps.service
    bus: EventBus = deps.bus
    settings: Settings = service.settings
    rt: dict = state["runtime"]
    # 历史前缀在 Deps（不进检查点）：调用模型时插回静态前缀之后；
    # state["messages"] 本身不持有历史，避免每个 superstep 重复序列化。
    state_messages = state["messages"]
    history_prefix = list(getattr(deps, "prefix_messages", None) or [])
    history_insert_at = int(state.get("history_insert_at") or 0)
    messages = _compose_model_messages(
        state_messages, history_prefix, history_insert_at
    )
    tools = deps.tools
    stop_event = deps.stop_event

    def stopped() -> bool:
        return stop_event is not None and stop_event.is_set()

    if stopped():
        rt["status"] = "stopped"
        return {}

    # 还剩最后一次工具调用时提前提示：优先补充检索，随后必须作答。
    # 0=不限制：不提示（remaining_calls 置负，不满足 ==1）。
    limit = _iteration_limit(state, settings)
    remaining_calls = limit - state["tool_calls_used"] if limit > 0 else -1
    if _should_warn_last_call(
        has_tools=bool(tools),
        plan_steps=state.get("plan_steps"),
        remaining_calls=remaining_calls,
        forced_final=bool(state["forced_final"]),
        warned=bool(state["last_call_warned"]),
    ):
        state["last_call_warned"] = True
        messages.append(SystemMessage(content=LAST_CALL_WARNING))

    # ---- 轮内自动压缩（工具循环中途上下文超水位时触发）----
    # 只改写本次模型调用的可见视图（摘要行 + 最近原子组），state["messages"]
    # 保持完整供 finalize 落库；摘要与折叠边界在 finalize 写入会话摘要表。
    compacted_messages = messages
    try:
        compact_db = getattr(deps, "db", None)
        compact_conv = state.get("conversation_id")
        ctx = (
            getattr(service, "context", None)
            if compact_db is not None and compact_conv is not None
            else None
        )
        if ctx is not None:
            prev_state = getattr(deps, "turn_compact", None)
            if not isinstance(prev_state, dict):
                prev_state = None
            prev_up_to = int(prev_state.get("up_to") or 0) if prev_state else 0
            visible_body, compact_state = ctx.compact_midturn(
                messages[history_insert_at:],
                prev_state,
                db=compact_db,
                conversation_id=compact_conv,
                existing_summary=state.get("summary_text"),
            )
            deps.turn_compact = compact_state
            if isinstance(compact_state, dict) and compact_state.get("summary"):
                compacted_messages = messages[:history_insert_at] + visible_body
                new_up_to = int(compact_state.get("up_to") or 0)
                if new_up_to > prev_up_to:
                    rt["midturn_compactions"] = (
                        int(rt.get("midturn_compactions") or 0) + 1
                    )
                    rt["midturn_summary_chars"] = len(
                        str(compact_state.get("summary") or "")
                    )
                    logger.info(
                        "轮内自动压缩：折叠 %d 条消息，摘要 %d 字",
                        new_up_to,
                        rt["midturn_summary_chars"],
                    )
    except Exception as exc:  # noqa: BLE001 - 压缩失败不阻断本轮主循环
        logger.warning("轮内自动压缩失败：%s", exc)
        compacted_messages = messages

    # 知识库检索图占位消息按原位置展开（纯追加链：不再于每次迭代尾部临时追加）。
    # 必须在最后一次 append 之后计算，否则提示消息不会进入本次请求。
    model_messages = _expand_kb_vision_messages(
        compacted_messages, service.rag, settings
    )
    # 记录本次实际发送链的完整指纹（含历史前缀、D 块、视觉展开内容与 thinking）：
    # finalize 落库到 token_usage，下一轮 prepare 据此逐条核验跨轮纯追加前缀
    rt["last_sent_chain_len"] = len(model_messages)
    rt["last_sent_chain_hashes"] = _chain_fingerprints(model_messages)

    bus.emit("status", {"phase": "thinking", "text": "正在思考并生成回答…"})

    # LLM 调用并发上限（生成阶段不占 GPU 锁）
    service.rag.acquire_llm()
    try:
        # 强制收尾也保持 bind_tools：tools 数组是 DeepSeek 缓存前缀的一部分
        # （实测同消息去/加 tools 命中从 768 掉到 640），去掉会让末次调用
        # 整链失效。若模型在 forced_final 下仍反复调工具，兜底 2 轮后
        # （forced_tool_rounds>=2）才解除绑定，保证终止。
        # 空正文重试轮改用无思考模型：reasoning 与正文共用输出预算，
        # 上一次就是被思考吃光的，重试再开思考大概率重演（2026-09-24 实测）。
        thinking_off = bool(state.get("empty_retry_pending"))
        if thinking_off:
            state["empty_retry_pending"] = False
        model = service.chat_plain if thinking_off else service.chat
        chat = (
            model
            if not tools or rt.get("forced_tool_rounds", 0) >= 2
            else model.bind_tools(tools)
        )
        chunks: list = []
        stream = chat.stream(
            model_messages,
            config={"callbacks": [get_usage_collector()]},
        )
        # deepseek 等推理模型在工具调用轮次会先输出大量过渡思考文本
        # （"我将调用工具…"），与 tool_calls 同轮出现。这些文本不是最终
        # 回答，直接展示会污染对话。策略：流式时整体缓冲，流结束后基于
        # 合并文本统一判定：有 tool_calls 或 XML 工具调用标记 → 工具轮，
        # 缓冲文本整体丢弃（含过渡思考 + XML 标记，不展示给用户）；
        # 纯回答轮次才把缓冲文本作为正式回答发出。
        # 注意：判定必须放在合并文本上做——XML 标签（如 <tool_calls>）跨
        # 分片时逐片检测会漏判，导致工具调用信息泄漏进最终回答。
        buf_parts: list[str] = []
        # ---- 卡死看门狗 ----
        # 直接 `for chunk in stream` 阻塞在 socket 读上时无法被中断：httpx 的
        # read timeout 只限制单次 socket 读，服务端持续发 SSE 心跳就永不触发，
        # SDK 还会静默重发（max_retries=2）。2026-09-24 实测末次调用 606s 只
        # 产出 1 个 token、日志无完成记录，用户只看到"没有回答"。
        # 这里把消费放到守护线程，主线程按 chunk 间隔判定：超过阈值即报错收尾。
        # 判定按**任意 chunk**计时（思考期也在流式输出），不看正文是否为空。
        stall_s = _stall_timeout(settings)
        stream_queue: "_queue.Queue" = _queue.Queue(maxsize=256)

        def _producer() -> None:
            try:
                for chunk in stream:
                    try:
                        stream_queue.put(chunk, timeout=1.0)
                    except _queue.Full:
                        # 消费者已放弃（卡死/停止）：收尾并关闭流，避免继续挂连接
                        break
            except Exception as exc:  # 传输异常也要变成用户可见错误
                try:
                    stream_queue.put(_StreamError(exc), timeout=1.0)
                except _queue.Full:
                    pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass
                try:
                    stream_queue.put(_STREAM_DONE, timeout=1.0)
                except _queue.Full:
                    pass

        _threading.Thread(target=_producer, daemon=True).start()
        stream_error: Exception | None = None
        stalled = False
        # 增量推送按窗口聚合（时间 + 字符双阈值）：供应商的 chunk 很碎
        # （实测 930 字回答 440 片），逐片直发既产生数百个 SSE 帧，又让
        # 前端打字机按"小积压"节奏慢放、反而落后生成速度。
        emit_buf: list[str] = []
        emit_len = 0
        emit_last = time.perf_counter()
        # 思考链展示缓冲（仅展示，不进历史/缓存前缀）：开关控制，默认关
        show_thinking = effective_or(settings, "reasoning_summary_enabled", False)
        think_buf: list[str] = []
        think_len = 0
        think_last = time.perf_counter()
        think_prev_rc = ""  # OpenAI 格式 reasoning_content 去重（兼容增量/累计形状）
        while True:
            if stopped():
                rt["status"] = "stopped"
                break
            try:
                item = stream_queue.get(timeout=stall_s)
            except _queue.Empty:
                stalled = True
                break
            if item is _STREAM_DONE:
                break
            if isinstance(item, _StreamError):
                stream_error = item.exc
                break
            chunk = item
            chunks.append(chunk)
            if show_thinking:
                # Anthropic 格式：content 里的 thinking 块（增量、无 signature）；
                # OpenAI 格式：additional_kwargs.reasoning_content（前缀去重，
                # 兼容增量/累计两种形状）。只推展示，不落库、不影响请求链路。
                piece = extract_thinking_text(getattr(chunk, "content", None))
                if not piece:
                    rc = (getattr(chunk, "additional_kwargs", None) or {}).get(
                        "reasoning_content"
                    )
                    if rc:
                        rc = str(rc)
                        piece = (
                            rc[len(think_prev_rc):]
                            if rc.startswith(think_prev_rc)
                            else rc
                        )
                        think_prev_rc = rc
                if piece:
                    think_buf.append(piece)
                    think_len += len(piece)
                    now = time.perf_counter()
                    if think_len >= 120 or now - think_last >= 0.06:
                        bus.emit("reasoning_delta", "".join(think_buf))
                        think_buf.clear()
                        think_len = 0
                        think_last = now
            delta = message_text(getattr(chunk, "content", None))
            if delta:
                # TTFT 打点：首个内容 chunk 到达（含工具轮过渡文本，即 API 首字）
                timings = rt.setdefault("timings", {})
                if "first_token_ms" not in timings:
                    timings["first_token_ms"] = _elapsed_ms(rt, deps)
                buf_parts.append(delta)
                # 增量推送正文：用户不必等整段生成完才见到第一个字。
                # 工具轮的过渡思考文本也已推送，由下面的 stream_end 撤回。
                emit_buf.append(delta)
                emit_len += len(delta)
                now = time.perf_counter()
                if emit_len >= 120 or now - emit_last >= 0.06:
                    bus.emit("stream_delta", "".join(emit_buf))
                    emit_buf.clear()
                    emit_len = 0
                    emit_last = now
    finally:
        service.rag.release_llm()

    if stalled:
        if buf_parts:
            # 已推送的文本属于未完成轮（不落库），整轮撤回保持前后端一致
            bus.emit("stream_end", {"keep": False, "reason": "stalled"})
        rt["status"] = "error"
        rt["error"] = (
            f"模型响应卡死：连续 {stall_s:.0f} 秒未收到任何输出，已中断本轮。"
            "请重试；若反复出现，检查网络/代理或供应商状态。"
        )
        bus.emit(
            "error",
            {"message": rt["error"], "phase": "llm", "code": "llm_stall"},
        )
        if stop_event is not None:
            stop_event.set()
        state["pending_tool_calls"] = []
        return {
            "pending_tool_calls": [],
            "plan_done_count": state.get("plan_done_count", 0),
            "force_continue": False,
            "plan_push_count": state.get("plan_push_count", 0),
            "empty_retry_pending": False,
            "todos": state.get("todos") or [],
        }
    if stream_error is not None:
        if buf_parts:
            bus.emit("stream_end", {"keep": False, "reason": "stream_error"})
        rt["status"] = "error"
        rt["error"] = (
            f"模型调用中断：{type(stream_error).__name__}: {stream_error}"
        )
        bus.emit(
            "error",
            {
                "message": rt["error"],
                "phase": "llm",
                "code": "llm_stream_error",
            },
        )
        if stop_event is not None:
            stop_event.set()
        state["pending_tool_calls"] = []
        return {
            "pending_tool_calls": [],
            "plan_done_count": state.get("plan_done_count", 0),
            "force_continue": False,
            "plan_push_count": state.get("plan_push_count", 0),
            "empty_retry_pending": False,
            "todos": state.get("todos") or [],
        }

    if stopped():
        if buf_parts:
            # 停止生成：本轮的文本不落库，前端也撤回，避免"看到了但刷新就没了"
            bus.emit("stream_end", {"keep": False, "reason": "stopped"})
        return {}
    if not chunks:
        # 模型没有输出（如空响应）：直接收尾，避免死循环
        state["pending_tool_calls"] = []
        return {
            "pending_tool_calls": [],
            "plan_done_count": state.get("plan_done_count", 0),
            "force_continue": False,
            "plan_push_count": state.get("plan_push_count", 0),
            "empty_retry_pending": False,
            "todos": state.get("todos") or [],
        }

    merged = chunks[0]
    for chunk in chunks[1:]:
        merged = merged + chunk
    usage = getattr(merged, "usage_metadata", None)
    if usage:
        rt["token_usage"] = dict(usage)
        # 流式调用不在 on_llm_end 的 llm_output 里，手动补记到聚合统计
        get_usage_collector().add_usage(
            int(usage.get("input_tokens") or 0),
            int(usage.get("output_tokens") or 0),
        )
        get_usage_collector().add_cache_usage(dict(usage))
        # 逐调用遥测（P2）：定位轮内断链——哪次调用、命中多少 token。
        # read 与聚合口径共用 cache_tokens_from_usage（各家字段名不同）。
        rt.setdefault("calls", []).append(
            {
                "in": int(usage.get("input_tokens") or 0),
                "out": int(usage.get("output_tokens") or 0),
                "read": cache_tokens_from_usage(dict(usage))[0],
                "t_ms": _elapsed_ms(rt, deps),
            }
        )

    tool_calls = list(getattr(merged, "tool_calls", None) or [])
    if state["forced_final"] and tool_calls:
        # forced_final 下模型仍调工具：计数，超过阈值后解除绑定兜底
        rt["forced_tool_rounds"] = rt.get("forced_tool_rounds", 0) + 1
        _bump_patch(rt, "forced_tool_round")
    merged_text = message_text(merged.content)
    # 全角/DSML 前缀变体先归一化：否则 <｜DSML｜tool_calls> 这类标签
    # 漏过工具轮判定，正文（含标签）直接泄漏进最终回答
    merged_text = _normalize_tool_markers(merged_text)
    # ---- XML 风格工具调用兜底解析 ----
    # deepseek 等模型偶尔输出 <tool_calls><invoke name="bash">…</invoke></tool_calls>
    # 的 XML 格式（而非 OpenAI JSON tool_calls）。流式单 chunk 检测容易
    # 因标签被切分而漏判；这里对合并后的完整文本做兜底：
    # 1. 检测到 XML 工具调用标记 → 丢弃正文文本（不展示给用户）
    # 2. 尽力解析出 (工具名, 参数) 转成标准 tool_calls 执行
    if not tool_calls and any(m in merged_text for m in _XML_TOOL_MARKERS):
        parsed_xml_calls = _parse_xml_tool_calls(merged_text)
        if parsed_xml_calls:
            tool_calls = parsed_xml_calls
            logger.info("XML 工具调用兜底解析：%s", [tc.get("name") for tc in parsed_xml_calls])
    # ---- 派发声明：从工具调用里摘出来，交给图条件边扇出（不走 tools 节点）----
    # 消息形状仍复用 tool_calls（思考模式 reasoning 回传、缓存前缀形状统一），
    # 但执行路径是 dispatch → Send 并行 → merge 回填 ToolMessage。
    declared, others = _split_declaration(tool_calls)
    exec_calls = tool_calls
    dispatch_cap = int(effective(settings, "agent_max_dispatch_rounds") or 3)
    if declared and int(state.get("dispatch_rounds") or 0) >= dispatch_cap:
        # 达上限：不再受理声明，让它作为普通工具调用走 tools 节点（链形状合法、
        # 该工具无副作用），并明确要求模型自己收尾，避免无界扇出。
        declared = []
        messages.append(SystemMessage(content=dispatch_cap_notice(dispatch_cap)))
    if declared:
        subtasks, downgraded = _parse_declared_subtasks(declared)
        if not subtasks:
            # 解析不出任何子任务（空 task 等）：当作普通工具调用走 tools 节点，
            # 由它回一条结果——否则这条 tool_call 无人应答，链上就断了配对
            declared = []
        else:
            # 消息里只保留声明调用：协议要求一个 tool_call 对应一条结果，
            # 而声明的结果由 merge 回填；混进来的普通调用下一轮重发。
            tool_calls = declared
            exec_calls = []
            state["pending_subtasks"] = subtasks
            if others:
                messages.append(
                    SystemMessage(content=dispatch_ignored_notice(others))
                )
            if downgraded:
                messages.append(
                    SystemMessage(content=downgraded_notice(downgraded))
                )
                rt = state.get("runtime")
                if isinstance(rt, dict):
                    rt["dispatch_downgraded"] = (
                        int(rt.get("dispatch_downgraded") or 0) + downgraded
                    )
    # 工具轮：content 是过渡思考文本，不写入消息历史（避免下一轮
    # 重复发送 + 污染上下文）；只保留 tool_calls 供 tools 节点执行
    if tool_calls:
        stored_content = ""
    elif any(m in merged_text for m in _XML_TOOL_MARKERS):
        # XML 标记存在但兜底解析失败：剥离标记再存，避免 <tool_calls>
        # 泄漏进消息历史（下轮会重复发送给模型）
        stored_content = _strip_xml_tool_tags(merged_text).strip()
    else:
        stored_content = merged_text
    # DeepSeek 思考模式：带 tool_calls 的 assistant 消息必须把
    # reasoning_content 原样回传（**空字符串也要回传空串**），否则 API 报
    # "The reasoning_content in the thinking mode must be passed back to
    # the API"。约 59% 工具轮的 reasoning 为空串，用 if reasoning 判断会
    # 丢掉字段 → 间歇性 400。这里无条件写入（模型未输出时用空串）。
    reasoning = (getattr(merged, "additional_kwargs", {}) or {}).get(
        "reasoning_content"
    )
    # Anthropic 格式（DeepSeek /anthropic 等）的思考不在 additional_kwargs 里，
    # 而是 content 里的 thinking 块；工具轮必须把它原样回传（signature 也要），
    # 否则端点报 "The content[].thinking ... must be passed back"（2026-09-26 实测）。
    thinking_blocks = extract_thinking_blocks(getattr(merged, "content", None))
    extra_kwargs: dict = {}
    if tool_calls:
        extra_kwargs["reasoning_content"] = (
            reasoning if reasoning is not None else ""
        )
        if thinking_blocks:
            extra_kwargs["anthropic_thinking"] = thinking_blocks
    messages.append(
        AIMessage(
            content=stored_content,
            tool_calls=tool_calls,
            additional_kwargs=extra_kwargs,
        )
    )
    state["pending_tool_calls"] = exec_calls

    # ---- 工具轮判定（基于合并后的完整文本，跨分片 XML 标签不漏判）----
    # 有 tool_calls 或 XML 工具调用标记 → 工具轮：缓冲文本（过渡思考 +
    # XML 标记文本）整体丢弃，不展示给用户；纯回答轮才发出缓冲文本。
    is_tool_round = bool(tool_calls) or any(
        m in merged_text for m in _XML_TOOL_MARKERS
    )
    # 轮结束：补发最后一个聚合窗口的残留。正文轮的展示以增量文本为准
    # （前端会跳过随后的全文 token），少发这一段正文就缺尾。
    if buf_parts and emit_buf:
        bus.emit("stream_delta", "".join(emit_buf))
        emit_buf.clear()
    if think_buf:
        # 思考链残留（与正文无关，任何轮次结束都补发）
        bus.emit("reasoning_delta", "".join(think_buf))
        think_buf.clear()
    if buf_parts and is_tool_round:
        # 工具轮的过渡思考文本已随流增量推送：整轮撤回（不入历史）。
        # reason 让前端把这段文本归档为「过程说明」，而不是直接丢掉。
        bus.emit("stream_end", {"keep": False, "reason": "tool_round"})
    # 正文草稿暂不落定：后面还有 xml/空正文重试与 plan_push/plan_submit 推回
    # 判定；只有确认本轮是最终回答才 keep=True + 写 final_text + 发全文 token，
    # 否则发 keep=False 撤回草稿（避免 final_text 拼接多段草稿、前端误把重试
    # 中间的草稿当最终正文显示）。
    draft_ready = not is_tool_round and bool(buf_parts)
    draft_text = (
        # 逐片清理 XML 工具调用标记：sensenova 等模型偶尔把
        # <tool_calls> 写进正文，直接展示会泄漏
        _strip_xml_tool_tags("".join(buf_parts))
        if draft_ready
        else ""
    )

    # ---- XML 标记存在但兜底解析失败：有界重试，避免"静默停止" ----
    # 模型把工具调用写成 XML 文本且格式无法解析时，不执行工具也不作答就
    # 收尾会表现为"停止生成"；提示模型改用标准工具调用或直接作答，最多重试 2 次。
    xml_force = False
    if _should_retry_xml(
        tool_calls=tool_calls,
        merged_text=merged_text,
        forced_final=bool(state["forced_final"]),
        retry_count=int(state.get("xml_retry_count") or 0),
    ):
        state["xml_retry_count"] = int(state.get("xml_retry_count") or 0) + 1
        _bump_patch(rt, "xml_retry")
        bus.emit("status", {"phase": "retry", "text": "输出格式异常，正在重试…"})
        messages.append(SystemMessage(content=XML_RETRY_HINT))
        xml_force = True

    # ---- 空正文兜底：输出预算被思考吃光，正文一个字都没剩 ----
    # 判定抽成纯函数（_should_retry_empty）便于单测；重试轮会改用无思考
    # 模型（chat_plain），否则重试可能再次把预算全花在 reasoning 上。
    empty_force = False
    if _should_retry_empty(
        tool_calls=tool_calls,
        merged_text=merged_text,
        usage=usage,
        forced_final=bool(state["forced_final"]),
        status=rt.get("status"),
        retry_count=int(state.get("empty_retry_count") or 0),
    ):
        state["empty_retry_count"] = int(state.get("empty_retry_count") or 0) + 1
        _bump_patch(rt, "empty_retry")
        bus.emit(
            "status",
            {"phase": "retry", "text": "本轮没有产出正文，正在重试…"},
        )
        # 下一轮用无思考模型：只有一次机会，不能再被 reasoning 吃光
        state["empty_retry_pending"] = True
        messages.append(SystemMessage(content=EMPTY_RETRY_HINT))
        empty_force = True

    # ---- 计划硬约束：还有未完成的工具型步骤时，不允许提前收尾 ----
    force_continue = False
    if (
        not tool_calls
        and not state["forced_final"]
        and rt.get("status") != "stopped"
        and int(state.get("plan_push_count") or 0) < 3
    ):
        try:
            from ...todos import plan_progress

            todos = state.get("todos") or []
            done, _total, remaining = (
                plan_progress(todos) if todos else (0, 0, [])
            )
            if not todos and state.get("plan_map"):
                # 任务清单不可用（如 DB 降级）时退回计划步骤顺序
                done = min(
                    int(state.get("plan_done_count") or 0),
                    len(state["plan_map"]),
                )
                remaining = state["plan_map"][done:]
            # 触发条件是"还有未完成步骤"这个事实本身（清单来自用户确认的计划或
            # 模型自己的派发声明）。旧实现再按关键词 hint 过滤（只推"工具型"步骤），
            # 而 hint 是猜的：漏判会让约束整条失效，误判会推着模型做已做完的事。
            if remaining:
                force_continue = True
                state["plan_push_count"] = (
                    int(state.get("plan_push_count") or 0) + 1
                )
                _bump_patch(rt, "plan_push")
                bus.emit(
                    "status",
                    {"phase": "plan", "text": "计划还有未完成步骤，继续执行…"},
                )
                messages.append(
                    SystemMessage(content=plan_remaining_notice(remaining))
                )
        except Exception as exc:
            logger.warning("计划硬约束判断失败：%s", exc)
            force_continue = False

    # ---- 计划提交硬约束：计划模式中无工具调用就要收尾（把计划写成正文）时推回 ----
    # 2026-10-10 OpenCode Go 网关实测：模型探索正常但从不调 exit_plan_mode，
    # 计划被写成正文导致确认卡永不出现；推回一轮明确要求用工具完成提交（有界）。
    plan_submit_force = False
    plan_submit_push_count = int(state.get("plan_submit_push_count") or 0)
    if _should_push_plan_submit(
        plan_only=bool(state.get("plan_only")),
        tool_calls=tool_calls,
        merged_text=merged_text,
        status=rt.get("status"),
        push_count=plan_submit_push_count,
    ):
        plan_submit_push_count += 1
        _bump_patch(rt, "plan_submit_push")
        # 预算已耗尽（forced_final）时不留探索出口，只要求提交
        hint = (
            PLAN_SUBMIT_HINT_FORCED
            if state["forced_final"]
            else PLAN_SUBMIT_HINT
        )
        messages.append(SystemMessage(content=hint))
        plan_submit_force = True

    # ---- 正文草稿落定/撤回（必须在所有重试/推回判定之后）----
    if draft_ready:
        if xml_force or empty_force or force_continue or plan_submit_force:
            reason = (
                "retry"
                if (xml_force or empty_force)
                else ("plan_push" if force_continue else "plan_submit")
            )
            bus.emit("stream_end", {"keep": False, "reason": reason})
        else:
            rt["final_text"] += draft_text
            # 正文已增量推送：告知前端跳过下面这条全文 token，避免重复显示；
            # 这条 token 仍保留给 CLI / run_json / 评测脚本消费（事件协议向后兼容）
            bus.emit("stream_end", {"keep": True})
            bus.emit("token", draft_text)

    return {
        # 落回 state 的消息必须剔除临时插入的历史前缀（它只用于本次模型调用）
        "messages": _strip_model_prefix(
            messages, len(history_prefix), history_insert_at
        ),
        "pending_tool_calls": exec_calls,
        "tool_calls_used": state["tool_calls_used"],
        "forced_final": state["forced_final"],
        "last_call_warned": state["last_call_warned"],
        "plan_done_count": state.get("plan_done_count", 0),
        "force_continue": force_continue or xml_force or empty_force or plan_submit_force,
        "plan_push_count": state.get("plan_push_count", 0),
        "plan_submit_push_count": plan_submit_push_count,
        "xml_retry_count": state.get("xml_retry_count", 0),
        "empty_retry_count": state.get("empty_retry_count", 0),
        "empty_retry_pending": bool(state.get("empty_retry_pending")),
        # 派发声明必须经返回值写回（节点内直接改 state 不生效，历史大坑）
        "pending_subtasks": state.get("pending_subtasks") or [],
        "todos": state.get("todos") or [],
    }


# ============================================================
# 节点：tools（执行工具 + 回填）
# ============================================================



"""上下文服务 · 基座（从 agent/context.py 拆出，2026-10-10）。

低温模型调用封装（_invoke/_structured）、token 估算与窗口预算工具，
以及历史预算方法 history_budget_for / _clamp_to_context_window。
mixins 只允许依赖本模块。"""


from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timedelta

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ...config import Settings
from ...db import repository as repo
from ...runtime_config import effective, effective_or
from ...llm_text import message_text
from ...tracing import get_aux_usage_collector

logger = logging.getLogger(__name__)

# 自动压缩阈值（占历史 token 预算的百分比，设置页 / Auto-compact at 可改）。
# 默认 90%：达到预算 90% 后下一轮自动压缩，并保留到阈值的 80%（即预算 72%），
# 与旧版 1.25× 高水位 / 100% 预算的 1.25 倍余量比例保持一致，避免每轮重压断缓存。
DEFAULT_AUTO_COMPACT_AT_PCT = 90


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：中文约 1.5 字符/token，英文/数字约 4 字符/token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(cjk / 1.5 + other / 4))


def context_window_for(settings) -> int:
    """解析当前对话模型的上下文窗口（token）。

    优先级：
    1. 显式配置（MODEL_CONTEXT_WINDOW，部署级）；
    2. 供应商声明（model_context_windows 通配符 > context_window，设置页可改）；
    3. 按模型名推断：`[1m]` 长窗口后缀 → 1M（仅 Anthropic 格式端点支持，见 README）；
    4. 其余按 128K 保守估计。
    """
    explicit = int(getattr(settings, "model_context_window", 0) or 0)
    if explicit > 0:
        return explicit
    name = ""
    declared = None
    try:
        from ...runtime_config import provider_context_window

        providers = effective(settings, "providers") or []
        active_id = str(effective(settings, "active_chat_provider") or "")
        cfg = None
        if isinstance(providers, list):
            for provider in providers:
                if not isinstance(provider, dict):
                    continue
                if str(provider.get("id")) == active_id and provider.get("enabled", True):
                    cfg = provider
                    break
            if cfg is None:
                for provider in providers:
                    if isinstance(provider, dict) and provider.get("enabled", True):
                        cfg = provider
                        break
        declared = provider_context_window(cfg)
        name = str((cfg or {}).get("model") or "")
    except Exception:
        name = ""
    if declared:
        return declared
    name = name.lower()
    if "[1m]" in name:
        return 1_000_000
    return 128_000


def _is_tool_call_row(row: dict) -> bool:
    """助手工具轮标记行：content 为 {"__tool_calls__": [...]} JSON。"""
    return str(row.get("role") or "") == "assistant" and str(
        row.get("content") or ""
    ).lstrip().startswith('{"__tool_calls__"')


def _tool_group_bounds(rows: list[dict]) -> list[tuple[int, int]]:
    """把行序列切成原子组，返回 [(start, end), ...] 覆盖全部行。

    普通消息各自成组；工具轮 = assistant 工具调用行 + 紧随其后的连续 tool 行
    合并为一组。压缩/裁剪切点绝不能落在组内——拆散的 AIMessage / ToolMessage
    无法配对（provider 会报 tool 消息未匹配），`_rows_to_history` 只能整组丢弃，
    等于白白丢掉一轮工具证据；不拆组则前缀保真且轮次完整。
    """
    bounds: list[tuple[int, int]] = []
    i = 0
    n = len(rows)
    while i < n:
        row = rows[i]
        if _is_tool_call_row(row):
            j = i + 1
            while j < n and str(rows[j].get("role") or "") == "tool":
                j += 1
            bounds.append((i, j))
            i = j
        else:
            # 普通行与孤立 tool 行各自成组（孤立 tool 可被整组丢弃）
            bounds.append((i, i + 1))
            i += 1
    return bounds


def _align_cutoff_to_groups(rows: list[dict], cutoff: int) -> int:
    """把切点对齐到原子组边界：落在工具轮组内时回退到组起点（整组保留）。"""
    if cutoff <= 0:
        return 0
    if cutoff >= len(rows):
        return len(rows)
    for start, end in _tool_group_bounds(rows):
        if start < cutoff < end:
            return start
        if start >= cutoff:
            break
    return cutoff


def trim_history_for_budget(rows: list[dict], budget_tokens: int) -> list[dict]:
    """从最旧的消息开始裁剪，直到总 token 不超过预算（保留最近的消息）。

    以原子组为单位裁剪（工具轮 assistant 调用行 + 其 ToolMessage 不可拆散）。
    加最小回收门控（借鉴 Hermes min_reclaim 思路）：只有裁剪确实能
    回收显著 token 时才动手。裁剪会改写已发送的历史、破坏 provider
    前缀缓存——每轮小幅裁剪会让缓存前缀几乎每轮都断，命中率崩塌；
    一次性回收足够多才值得断一次缓存。回收 < 15% 预算时放弃裁剪，
    让上层压缩（compact_conversation）处理。
    """
    if not rows:
        return []
    if budget_tokens <= 0:
        return rows[_tool_group_bounds(rows)[-1][0]:]
    groups = _tool_group_bounds(rows)
    kept_start = len(rows)
    kept_rows = 0
    total = 0
    for start, end in reversed(groups):
        tokens = sum(estimate_tokens(str(r.get("content") or "")) for r in rows[start:end])
        if total + tokens > budget_tokens:
            break
        kept_start = start
        kept_rows += end - start
        total += tokens
    if kept_rows == 0:
        # 最近一组本身就超预算：至少保留它，绝不返回空历史
        kept_start = groups[-1][0]
        total = sum(
            estimate_tokens(str(r.get("content") or "")) for r in rows[kept_start:]
        )
    kept = rows[kept_start:]
    # 最小回收门控：裁剪掉的 token 不足预算 15% 时不值得断缓存前缀
    # （最近一组本身就超预算时裁剪是强制的：保留它也必然超窗，必须丢旧）
    total_all = sum(estimate_tokens(str(r.get("content") or "")) for r in rows)
    reclaimed = total_all - total
    if total <= budget_tokens and reclaimed < budget_tokens * 0.15:
        return rows
    return kept


class ContextServiceBase:

    def __init__(self, settings: Settings, chat: ChatOpenAI, memory_chat=None):
        self.settings = settings
        # 摘要/压缩用 chat（summary 模型）；记忆提取/整合用 memory_chat（可独立配置）
        self.chat = chat
        self.memory_chat = memory_chat if memory_chat is not None else chat

    @staticmethod
    def _invoke_with(chat, messages):
        return chat.invoke(
            messages,
            config={"callbacks": [get_aux_usage_collector()]},
        )

    @staticmethod
    def _structured_with(chat, schema: type[BaseModel], prompt: str):
        llm = chat.with_structured_output(schema)
        return llm.invoke(
            [HumanMessage(content=prompt)],
            config={"callbacks": [get_aux_usage_collector()]},
        )

    def _invoke(self, messages):
        """调用低温模型时按当前线程注入辅助用量收集器（与主循环分开统计）。"""
        return self._invoke_with(self.chat, messages)


    def _structured(self, schema: type[BaseModel], prompt: str):
        """结构化输出（with_structured_output，工具调用式约束 schema）。

        比旧的"正文 JSON + 正则贪婪匹配"稳：模型不合规时返回 None
        或抛异常，由调用方回退旧解析路径，不影响主流程。
        """
        return self._structured_with(self.chat, schema, prompt)

    def _memory_invoke(self, messages):
        """记忆提取/整合调用：独立模型存在时走 memory_chat，否则复用 _invoke（便于测试打桩）。"""
        chat = self.memory_chat
        if chat is None or chat is self.chat:
            return self._invoke(messages)
        return self._invoke_with(chat, messages)

    def _memory_structured(self, schema: type[BaseModel], prompt: str):
        chat = self.memory_chat
        if chat is None or chat is self.chat:
            return self._structured(schema, prompt)
        return self._structured_with(chat, schema, prompt)


    def _conversation_budget_category(
        self, db: Session, conversation_id: int
    ) -> str | None:
        """会话锁定的模板类别；无模板/未知类别返回 None。"""
        try:
            conv = repo.get_conversation(db, conversation_id)
            if conv is None:
                return None
            # 优先用会话锁定的模板类别：编辑模板分类不应改变进行中会话的预算
            lock = repo.get_conversation_prompt_lock(conv)
            category = (lock or {}).get("template_category")
            if not category and getattr(conv, "template_id", None):
                tpl = repo.get_template(db, conv.template_id)
                category = tpl.category if tpl is not None else None
            return category or None
        except Exception:
            return None

    def context_budget_override(self) -> int:
        """上下文面板「上下文窗口」快捷设置：0=自动，否则为直接指定的历史预算。"""
        raw = effective_or(self.settings, "context_budget_override", 0)
        try:
            value = int(raw or 0)
        except (TypeError, ValueError):
            value = 0
        return max(0, min(1_000_000, value))

    def history_budget_for(self, db: Session, conversation_id: int) -> int:
        """按会话绑定的模板类别返回历史上下文 token 预算（config.history_budget_*）。

        压缩（compact_conversation）与压缩后裁剪（trim_history_for_budget）
        必须用同一个预算，否则按模板调大的预算会被兜底值悄悄砍回去。
        最终预算会被模型上下文窗口夹紧（窗口 − 固定开销），换小窗口模型
        时不会把预算撑爆导致超窗报错。上下文面板「上下文窗口」快捷值
        （context_budget_override > 0）优先于模板类别预算。
        """
        override = self.context_budget_override()
        if override > 0:
            return self._clamp_to_context_window(override)
        default = int(effective(self.settings, "history_max_tokens") or 64000)
        by_category = {
            "general": effective_or(self.settings, "history_budget_general", 400000),
            "knowledge": effective_or(self.settings, "history_budget_knowledge", 400000),
            "coding": effective_or(self.settings, "history_budget_coding", 400000),
            "writing": effective_or(self.settings, "history_budget_writing", 400000),
            "translate": effective_or(self.settings, "history_budget_translate", 64000),
            "learning": effective_or(self.settings, "history_budget_learning", 400000),
        }
        category = self._conversation_budget_category(db, conversation_id)
        budget = by_category.get(category, default) if category else default
        return self._clamp_to_context_window(budget)

    def history_budget_source(self, db: Session, conversation_id: int) -> str:
        """预算来源（给 /context 面板解释为什么是这个数）。"""
        override = self.context_budget_override()
        if override > 0:
            return f"手动上下文窗口 {override} tokens"
        category = self._conversation_budget_category(db, conversation_id)
        if category:
            return f"模板类别 {category}"
        return "设置 history_max_tokens"


    def context_ceiling(self) -> int:
        """模型窗口扣除输出/静态区/工具/D 块预留后的历史可用上限。

        返回 0 表示未配置/无法推断窗口（测试与旧配置），调用方应保守地
        退回到"不做窗口钳制"的行为。
        预留不得超过窗口一半：小窗口模型（如 16K）配默认 64K 预留时，
        旧实现 max(8000, 窗口−预留) 的下限会反过来制造超窗（8K 历史 +
        64K 预留 > 16K 窗口）；夹到半窗后 16K 模型得到 8K 历史上限。
        """
        window = context_window_for(self.settings)
        if window <= 0:
            return 0
        reserve = int(effective_or(self.settings, "context_window_reserve", 64000) or 0)
        reserve = min(reserve, window // 2)
        return max(8000, window - reserve)

    def auto_compact_at_pct(self) -> int:
        """自动压缩阈值（占历史 token 预算的百分比，50~100，默认 90）。"""
        raw = effective_or(
            self.settings, "auto_compact_at_pct", DEFAULT_AUTO_COMPACT_AT_PCT
        )
        try:
            pct = int(raw)
        except (TypeError, ValueError):
            pct = DEFAULT_AUTO_COMPACT_AT_PCT
        return max(50, min(100, pct))

    def token_high_water(self, budget: int) -> int:
        """token 压缩触发水位：历史预算的 auto_compact_at_pct%（默认 90%），
        且**不得超过模型窗口可用上限**。

        预算可能已被 `_clamp_to_context_window` 夹紧（如 coding 400K 在
        128K 窗口下变成 64K）；触发线若超过窗口可用上限，压缩还没机会执行
        就会先撞上下文长度错误（2026-10-23 修）。
        """
        trigger = int(budget * self.auto_compact_at_pct() / 100)
        ceiling = self.context_ceiling()
        return min(trigger, ceiling) if ceiling > 0 else trigger

    def token_compact_target(self, budget: int) -> int:
        """token 压缩后保留目标：阈值的 80%（比例 1.25 的余量）。

        与旧版 1.25× 高水位触发、压回 100% 预算的比例一致：阈值=90% 时压回
        72% 预算，给后续多轮增长留出空间，避免压完下一轮立刻又触发压缩、
        每轮改写窗口开头把前缀缓存打断。
        """
        threshold = int(budget * self.auto_compact_at_pct() / 100)
        return max(1, int(threshold * 0.8))

    def _clamp_to_context_window(self, budget: int) -> int:
        """把历史预算夹到模型窗口之内（窗口 − 静态区/工具/D 块/输出的预留）。"""
        ceiling = self.context_ceiling()
        if ceiling <= 0:
            return budget
        if budget > ceiling:
            logger.info(
                "历史预算 %d 超过模型窗口可用量 %d，已夹紧",
                budget, ceiling,
            )
            return ceiling
        return budget

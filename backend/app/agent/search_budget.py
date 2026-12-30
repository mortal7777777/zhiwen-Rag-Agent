"""检索预算：knowledge_base_search + web_search 的每 run 调用上限。

背景（2026-12-04）：近 200 次运行里有 3 次把 20 次工具预算全花在 web_search
（最多 120 条网页结果），答案却只有 1.6-3.3k 字。工具调用总闸
（agent_max_iterations）管不住"检索刷屏"——检索类工具需要单独的次数上限。

2026-12-16 调整（run 856 复盘）：
- 默认档位从 8/12 提高到 16/24：近 250 次运行有 14 次撞到检索上限，12 月
  中旬的多书对比题几乎每轮都在第 8 次后继续请求；
- 主代理派发 research 子代理时，每个子任务追加 4 次检索额度。预算仍按 run
  共享，但不再让 4 个并行研究分支平分一份 8 次的普通档额度。

设计：
- 计数放 **Deps**（请求级活对象）：主 tools 节点与并行 Send 子代理分支共享
  同一计数，锁不可进检查点（与 subagent_llm_calls 同一模式）；
- 快照写回 AgentState.search_calls_used / search_budget_extra：挂起恢复 /
  崩溃续跑不丢；新 run 由 prepare 复位；
- 超限返回正常 ToolMessage（无 error 字段，不记为失败），引导模型基于已有
  结果作答；limit <= 0 视为不限制（与项目里 "0=关闭" 的惯例一致）。
"""

from __future__ import annotations

# 只统计检索类工具；read_file / skill_view 等不算检索预算
SEARCH_TOOL_NAMES = frozenset({"knowledge_base_search", "web_search", "web_fetch"})

# 普通 / 任务档默认检索次数上限
DEFAULT_SEARCH_MAX_CALLS = 16
DEFAULT_TASK_SEARCH_MAX_CALLS = 24
# 每个 research 子代理子任务追加的检索额度
RESEARCH_SUBTASK_SEARCH_ALLOWANCE = 4

SEARCH_BUDGET_EXHAUSTED_MESSAGE = (
    "检索预算已用尽，请基于已有结果作答（不要继续调用检索工具）"
)


def _int_setting(settings, key: str, fallback: int) -> int:
    """读 int 型可调项：DB 覆盖 > settings 属性 > fallback。"""
    from ..runtime_config import effective_or

    try:
        return int(effective_or(settings, key, fallback))
    except (TypeError, ValueError):
        return fallback


def search_call_limit(task_mode: bool, settings) -> int:
    """本 run 的基础检索次数上限（不含派发追加额度）。

    普通轮次 = agent_search_max_calls（默认 16）；任务态取
    agent_task_search_max_calls（默认 24）与普通档的较大值（与
    _iteration_limit 的"任务态预算不低于普通档"口径一致）。
    """
    base = _int_setting(settings, "agent_search_max_calls", DEFAULT_SEARCH_MAX_CALLS)
    if task_mode:
        base = max(
            base,
            _int_setting(
                settings,
                "agent_task_search_max_calls",
                DEFAULT_TASK_SEARCH_MAX_CALLS,
            ),
        )
    return base


def apply_search_budget(deps, task_mode: bool, settings) -> None:
    """设置本段基础预算（run/resume 入口、prepare 与任务态升格后调用）。

    保留本 run 已累计的派发追加额度（deps.search_budget_extra），避免任务态
    升格或续跑把 research 子代理额度覆盖掉。
    Deps 读取用 getattr：测试替身可能没有这些字段，缺失时保持默认（0=不限制）。
    """
    if deps is None or not hasattr(deps, "search_limit"):
        return
    base = search_call_limit(task_mode, settings)
    extra = max(0, int(getattr(deps, "search_budget_extra", 0) or 0))
    deps.search_limit = 0 if base <= 0 else base + extra


def extend_search_budget_for_subtasks(deps, subtasks) -> int:
    """按派发的 research 子任务追加检索额度，返回本次追加的次数。

    只有带检索工具的 research 子任务计入；explore/review 只读文件、execute
    走任务态基础档，均不追加。limit<=0（不限制）时保持 0，不累加。
    """
    if deps is None or not hasattr(deps, "search_limit"):
        return 0
    from .agent_types import MODE_RESEARCH

    research_count = sum(
        1
        for task in (subtasks or [])
        if isinstance(task, dict) and task.get("mode") == MODE_RESEARCH
    )
    bonus = research_count * RESEARCH_SUBTASK_SEARCH_ALLOWANCE
    if bonus <= 0:
        return 0
    lock = getattr(deps, "search_lock", None)
    if lock is None:
        if int(getattr(deps, "search_limit", 0) or 0) <= 0:
            return 0
        deps.search_budget_extra = int(getattr(deps, "search_budget_extra", 0) or 0) + bonus
        deps.search_limit = int(deps.search_limit) + bonus
        return bonus
    with lock:
        if int(getattr(deps, "search_limit", 0) or 0) <= 0:
            return 0
        deps.search_budget_extra = int(getattr(deps, "search_budget_extra", 0) or 0) + bonus
        deps.search_limit = int(deps.search_limit) + bonus
    return bonus


def reserve_search_slot(deps) -> bool:
    """为一次检索工具调用预占预算；超限返回 False。

    先占后退（失败/出错时 refund）：并行工具调用（主节点最多 3 个线程、
    子代理最多 4 个分支）下也不会超过上限。测试替身没有计数方法时放行。
    """
    reserve = getattr(deps, "reserve_search", None)
    if callable(reserve):
        return bool(reserve())
    return True


def refund_search_slot(deps) -> None:
    """检索执行失败（异常/error 结果）时退回预占的名额。"""
    refund = getattr(deps, "refund_search", None)
    if callable(refund):
        refund()


def current_search_calls(deps, fallback: int = 0) -> int:
    """当前已用检索次数（Deps 权威；测试替身回退到 state 快照）。"""
    value = getattr(deps, "search_calls", None)
    if isinstance(value, int):
        return value
    try:
        return int(fallback or 0)
    except (TypeError, ValueError):
        return 0


def budget_exhausted_result(query: str = "") -> dict:
    """超限时返回的工具结果：正常结果形态（无 error），不记为失败。"""
    return {
        "query": query,
        "results": [],
        "summary": SEARCH_BUDGET_EXHAUSTED_MESSAGE,
    }

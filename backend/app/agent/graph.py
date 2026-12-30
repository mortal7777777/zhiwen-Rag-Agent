"""LangGraph 图定义与条件路由（图即文档；自 langgraph_agent.py 拆分）。"""

from __future__ import annotations

import logging
import threading
import time

from langgraph.graph import END, START, StateGraph

logger = logging.getLogger(__name__)
from .state import AgentState, Deps
from .nodes.agent import _agent_node
from .nodes.finalize import _finalize_node
from .nodes.prepare import _prepare_node
from .nodes.subagent import (
    _dispatch_node,
    _dispatch_tasks,
    _merge_node,
    _subagent_node,
)
from .nodes.tools import _tools_node

# 并行 Send 分支（多个 subagent 同时进 _timed_node）共享同一个 runtime 字典：
# timings 的读-改-写必须加锁，否则并发 += 会丢更新（P2-15）。
_TIMINGS_LOCK = threading.Lock()


# ==== 函数体（原文）====
def _route_after_agent(state: AgentState, runtime) -> str:
    stop_event = getattr(runtime.context, "stop_event", None)
    if stop_event is not None and stop_event.is_set():
        return "finalize"
    # 派发声明优先：声明由主代理在运行中自己发起（不再是 prepare 之后
    # 由 planner + 规则层做的一次性预派发），扇出仍走 Send 真并行
    if state.get("pending_subtasks"):
        return "dispatch"
    if state.get("pending_tool_calls"):
        return "tools"
    if state.get("force_continue"):
        # 计划硬约束：未完成的工具型步骤存在时，不允许提前收尾
        return "agent"
    return "finalize"


def _route_after_tools(state: AgentState, runtime) -> str:
    stop_event = getattr(runtime.context, "stop_event", None)
    if stop_event is not None and stop_event.is_set():
        return "finalize"
    return "agent"


def _timed_node(name: str, fn):
    """节点耗时打点包装器：把每个图节点的墙钟耗时累加进 runtime.timings。

    subagent 每个分支、agent/tools 每一轮都进同一节点函数，
    用 += 累加得到该阶段的总耗时；finalize 落库到 agent_runs.token_usage.timings。
    第二参数是 LangGraph 的 Runtime（携带请求级 Deps），原样透传给节点。
    """

    def wrapped(state: AgentState, runtime) -> dict:
        rt = state.get("runtime")
        if rt is None:
            rt = {}
            state["runtime"] = rt
        rt.setdefault("timings", {})
        t0 = time.perf_counter()
        try:
            return fn(state, runtime)
        finally:
            elapsed = round((time.perf_counter() - t0) * 1000)
            # 锁内重新取 runtime/timings：并行分支可能已换入/并发改写
            with _TIMINGS_LOCK:
                cur_rt = state.get("runtime")
                if not isinstance(cur_rt, dict):
                    cur_rt = rt
                timings = cur_rt.setdefault("timings", {})
                timings[f"{name}_ms"] = timings.get(f"{name}_ms", 0) + elapsed

    return wrapped


def build_agent_graph(checkpointer=None):
    """构建 LangGraph：prepare -> agent ⇄ tools -> finalize
    （agent 可自行声明 → dispatch -> subagents -> merge -> agent）。"""
    graph = StateGraph(AgentState, context_schema=Deps)
    graph.add_node("prepare", _timed_node("prepare", _prepare_node))
    graph.add_node("dispatch", _timed_node("dispatch", _dispatch_node))
    graph.add_node("subagent", _timed_node("subagent", _subagent_node))
    graph.add_node("merge", _timed_node("merge", _merge_node))
    graph.add_node("agent", _timed_node("agent", _agent_node))
    graph.add_node("tools", _timed_node("tools", _tools_node))
    graph.add_node("finalize", _timed_node("finalize", _finalize_node))

    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "agent")
    graph.add_conditional_edges(
        "dispatch",
        _dispatch_tasks,
        ["subagent", "merge"],
    )
    graph.add_edge("subagent", "merge")
    graph.add_edge("merge", "agent")
    graph.add_conditional_edges(
        "agent",
        _route_after_agent,
        {
            "dispatch": "dispatch",
            "tools": "tools",
            "agent": "agent",
            "finalize": "finalize",
        },
    )
    graph.add_conditional_edges(
        "tools",
        _route_after_tools,
        {"agent": "agent", "finalize": "finalize"},
    )
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer)


# ============================================================
# 服务：LangGraphAgentService
# ============================================================



"""服务共享基类：图执行参数推导（预算↔步数）、线程配置与无人值守运行登记。

被 RunMixin / ResumeMixin 共用，所以单独放一层，避免两个 mixin 互相依赖。"""

from __future__ import annotations

import threading

from ...runtime_config import effective_or

# 工具预算 0=不限制时 LangGraph 的图步数安全上限（≈5 万次工具迭代）。
UNLIMITED_RECURSION_LIMIT = 100_000

# 无人值守运行登记表（看门狗自动续跑 / 交接子会话后台 run）：这条运行不经过
# API 的 _ACTIVE_CONVS 注册表，但 API 闸门与 pending_state 都需要知道
# "没有挂起但仍在跑"——否则检查点里的未完成节点会被误判成"进程被杀留下的中断"。
# 定义放 base 是结构契约要求（mixin 之间不得互相 import），run.py re-export。
_AUTO_RUNNING: set[int] = set()
_AUTO_LOCK = threading.Lock()


def is_auto_running(conversation_id: int | None) -> bool:
    if conversation_id is None:
        return False
    with _AUTO_LOCK:
        return conversation_id in _AUTO_RUNNING


def mark_auto_running(conversation_id: int | None) -> None:
    """登记无人值守运行（看门狗续跑 / 交接子会话后台 run）。

    API 闸门（is_conversation_active 合并本集合）据此拒绝往该会话再发新消息：
    后台 run 不经过 _ACTIVE_CONVS 注册表，不登记就不受并发保护。
    """
    if conversation_id is None:
        return
    with _AUTO_LOCK:
        _AUTO_RUNNING.add(conversation_id)


def clear_auto_running(conversation_id: int | None) -> None:
    if conversation_id is None:
        return
    with _AUTO_LOCK:
        _AUTO_RUNNING.discard(conversation_id)


def latest_checkpoint_state(graph, config: dict, fallback: dict | None = None) -> dict:
    """异常兜底收尾用：取检查点里的最新状态，不可用时退回入口 state。"""
    try:
        values = graph.get_state(config).values
        if isinstance(values, dict) and values:
            return dict(values)
    except Exception:  # noqa: BLE001 - 检查点不可用按退化路径处理
        pass
    return dict(fallback or {})


def merge_runtime_into(state: dict, runtime: dict) -> None:
    """把 worker 当前 runtime 合并进待 finalize 的状态。

    错误状态/兜底文本只在本地 runtime 里；而节点写入的 token_usage/timings 等
    可能在检查点副本里（两者是同一对象时合并是无害的）。
    """
    ckpt_rt = state.get("runtime")
    if not isinstance(ckpt_rt, dict):
        state["runtime"] = runtime
        return
    merged = dict(ckpt_rt)
    for key, value in runtime.items():
        if key == "timings":
            # 检查点里的遥测更新；本地 runtime 只补检查点缺失的键
            timings = dict(value or {})
            timings.update(ckpt_rt.get("timings") or {})
            merged["timings"] = timings
        elif key in ("status", "error"):
            merged[key] = value
        elif key == "final_text":
            if value or not merged.get(key):
                merged[key] = value
        elif key not in merged or merged.get(key) is None:
            merged[key] = value
    state["runtime"] = merged


class ServiceBaseMixin:
    def _recursion_limit(self) -> int:
        """按当前生效的工具预算推导图步数上限，避免"改了预算却先撞图步数"。

        一次 agent→tools 迭代 = 2 个 superstep，另加 prepare/dispatch/subagent/
        merge/finalize 的余量。设置页允许把 `agent_task_max_iterations` 调到 500，
        而 config 的 `agent_recursion_limit` 固定 110（≈50 次迭代）——不推导就会
        出现"预算还有一大半，图先报 Recursion limit"的假失败。
        工具预算设为 0（不限制）时改用足够大的安全上限，避免图步数提前掐断。
        """
        try:
            normal = int(effective_or(self.settings, "agent_max_iterations", 20))
            task = int(effective_or(self.settings, "agent_task_max_iterations", 50))
        except (TypeError, ValueError):
            normal, task = 20, 50
        configured = int(getattr(self.settings, "agent_recursion_limit", 110) or 110)
        if normal <= 0 or task <= 0:
            return max(configured, UNLIMITED_RECURSION_LIMIT)
        # 余量 10 与 config.py 的推导口径一致（50×2 + 10 = 110），默认配置下不改变现有行为
        return max(configured, max(normal, task) * 2 + 10)

    def _thread_config(self, conversation_id: int) -> dict:
        return {
            "recursion_limit": self._recursion_limit(),
            "configurable": {"thread_id": f"conv:{conversation_id}"},
        }

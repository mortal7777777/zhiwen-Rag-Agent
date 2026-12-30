"""pending_state 对"正在后台跑"的判定：运行中 ≠ 中断。

交接子会话在后台线程跑 run 时，检查点里留有未完成节点；pending_state 若只看
tasks 会把它当成"进程被杀留下的半成品"，前端打开子会话就会显示「上一轮执行
被中断（后台退出或异常）」——实际它正在跑（2026-11-27 实测）。
"""

from types import SimpleNamespace

from app.agent.service.resume import ResumeMixin
from app.agent.service.run import clear_auto_running, mark_auto_running


class _Graph:
    def __init__(self, tasks):
        self._tasks = tasks

    def get_state(self, config):
        return SimpleNamespace(tasks=self._tasks)


class _Svc(ResumeMixin):
    checkpoint_saver = object()

    def __init__(self, tasks):
        self.graph = _Graph(tasks)

    def _thread_config(self, conversation_id):
        return {"configurable": {"thread_id": f"conv:{conversation_id}"}}


def test_running_auto_run_is_not_interrupted():
    conv = 990011
    svc = _Svc([SimpleNamespace(interrupts=[])])
    mark_auto_running(conv)
    try:
        st = svc.pending_state(conv)
        assert st["interrupted"] is False
        assert st["pending"] is False
    finally:
        clear_auto_running(conv)
    # 后台 run 结束后，同样的检查点状态才是真正的中断遗留
    assert svc.pending_state(conv)["interrupted"] is True


def test_pending_interrupt_wins_over_auto_running():
    conv = 990012
    svc = _Svc(
        [
            SimpleNamespace(
                interrupts=[SimpleNamespace(value={"ops": [{"call_id": "c1"}]})]
            )
        ]
    )
    mark_auto_running(conv)
    try:
        st = svc.pending_state(conv)
        assert st["pending"] is True
        assert st["interrupted"] is False
    finally:
        clear_auto_running(conv)

"""学习闭环 V2：学习记录/动作/会话台账/实践账本 + 证据闸门 + worker + 报告。

模块：
- ``repository``：DB 访问（独立 Session；learning_records/actions/state/practice_events）；
- ``evidence``：N10 晋升 / N11 降级 / N12 弱归因纯函数（测试锁住规则）；
- ``feedback``：反馈保存 + 学习记录同事务/幂等/取消（P0-3）；
- ``service``：LearningService（动作校验、落地、apply/revert、技能写）；
- ``worker``：后台单 worker（优先级、冷却/熔断、session_idle、finalize 钩子）；
- ``digest``：技能消化由 ``app.cognition.digest`` 提供；
- ``report``：N13 元评价确定性报告。
"""

from .evidence import (  # noqa: F401
    DORMANT_DAYS,
    MIN_INDEPENDENT_FAILURE,
    MIN_INDEPENDENT_SUCCESS,
    classify_failure,
    compute_applied_ids,
    decide_file_status,
    evaluate_demotion,
    evidence_counts,
    is_instructional_content,
    is_protected_content,
    is_user_confirmed_trigger,
)

__all__ = [
    "DORMANT_DAYS",
    "MIN_INDEPENDENT_FAILURE",
    "MIN_INDEPENDENT_SUCCESS",
    "classify_failure",
    "compute_applied_ids",
    "decide_file_status",
    "evaluate_demotion",
    "evidence_counts",
    "is_instructional_content",
    "is_protected_content",
    "is_user_confirmed_trigger",
]

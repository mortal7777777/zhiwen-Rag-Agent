"""成本估算与月度预算护栏。

估算口径与「运行记录 → 用量」完全一致：复用 api/runs 的 `_estimate_cost`
（按模型单价 + 峰谷时段，USD→CNY），只做按月聚合与阈值判定。
护栏动作：warn=只提示不拦截；block=当月估算成本达到预算后拒绝新的 Agent 请求
（返回 402 + code=cost_budget_exceeded，前端按 detail 展示）。
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select

from .runtime_config import effective_or

logger = logging.getLogger(__name__)

_ACTIONS = ("warn", "block")


def month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_spend_cny(db, settings, now: datetime | None = None) -> float:
    """当月（自然月）所有运行记录的估算成本合计（人民币元）。"""
    from .api.runs import _estimate_cost, _safe_json, _to_int
    from .db.models import AgentRun

    now = now or datetime.now()
    rate = float(getattr(settings, "usd_cny_rate", 7.2) or 7.2)
    rows = (
        db.execute(
            select(AgentRun).where(AgentRun.created_at >= month_start(now))
        )
        .scalars()
        .all()
    )
    total = 0.0
    for row in rows:
        usage = row.token_usage if isinstance(row.token_usage, dict) else _safe_json(row.token_usage)
        hit = _to_int(usage, ("cache_hit_tokens", "prompt_cache_hit_tokens"))
        miss = _to_int(usage, ("cache_miss_tokens", "prompt_cache_miss_tokens"))
        inp = _to_int(usage, ("input_tokens", "prompt_tokens"))
        out = _to_int(usage, ("output_tokens", "completion_tokens"))
        if hit == 0 and miss == 0 and inp:
            miss = inp
        total += _estimate_cost(miss, hit, out, usage.get("model"), row.created_at, rate)
    return total


def budget_status(settings, db=None, now: datetime | None = None) -> dict:
    """预算状态：{enabled, budget_cny, spent_cny, ratio, level, action, blocked, month}。

    level: off（未启用预算）/ ok / warn（达到预警比例）/ over（达到或超过预算）
    blocked: over 且 action=block（调用方应拒绝新请求）
    """
    now = now or datetime.now()
    try:
        budget = float(effective_or(settings, "cost_budget_monthly_cny", 0.0) or 0)
    except (TypeError, ValueError):
        budget = 0.0
    try:
        warn_ratio = float(effective_or(settings, "cost_warn_ratio", 0.8) or 0.8)
    except (TypeError, ValueError):
        warn_ratio = 0.8
    warn_ratio = min(max(warn_ratio, 0.1), 1.0)
    action = str(effective_or(settings, "cost_guard_action", "warn") or "warn").lower()
    if action not in _ACTIONS:
        action = "warn"

    status = {
        "enabled": budget > 0,
        "budget_cny": round(budget, 2),
        "spent_cny": 0.0,
        "ratio": 0.0,
        "warn_ratio": warn_ratio,
        "action": action,
        "level": "off",
        "blocked": False,
        "month": now.strftime("%Y-%m"),
        "error": None,
    }
    if budget <= 0:
        return status
    if db is None:
        status["error"] = "数据库未连接，无法统计当月成本"
        status["level"] = "unknown"
        return status
    try:
        spent = month_spend_cny(db, settings, now)
    except Exception as exc:  # noqa: BLE001 - 统计失败不阻断（warn 语义）
        logger.warning("统计当月成本失败：%s", exc)
        status["error"] = f"统计失败：{exc}"
        status["level"] = "unknown"
        return status
    ratio = spent / budget if budget else 0.0
    level = "ok"
    if ratio >= 1:
        level = "over"
    elif ratio >= warn_ratio:
        level = "warn"
    status.update(
        spent_cny=round(spent, 3),
        ratio=round(ratio, 4),
        level=level,
        blocked=level == "over" and action == "block",
    )
    return status


def block_message(status: dict) -> dict:
    """402 响应 detail（前端按 code 展示，不依赖中文文案）。"""
    return {
        "code": "cost_budget_exceeded",
        "message": (
            f"本月估算成本 ¥{status.get('spent_cny', 0)} 已达预算 "
            f"¥{status.get('budget_cny', 0)}（{status.get('month')}），已暂停新的对话请求；"
            "可在「设置 → 维护 → 成本护栏」调整预算、改为仅提醒或关闭护栏。"
        ),
        "budget_cny": status.get("budget_cny"),
        "spent_cny": status.get("spent_cny"),
        "month": status.get("month"),
    }

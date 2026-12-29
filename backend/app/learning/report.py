"""认识能力元评价报告（N13）：周/月确定性聚合，只读，不自动改 prompt/配置。

指标：工具轮数/失败率、返工/纠正率、memory_read/skill_view 主动调用率、
节点注入→应用→成功转化率、external→verified 转化率、stale 误用次数、
节点净增/退役数、learning worker 处理量/失败率/耗时 p95。
报告只给建议（advice_only），模板/索引/提示词迭代必须版本化 + 评测 A/B + 人工确认。
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from sqlalchemy import select

from ..cognition.render import normalize_skill_name
from ..cognition.store import get_store
from ..db.models import LearningAction, LearningRecord, PracticeEvent
from . import repository as lrepo


def _loads(raw, default):
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * 0.95) - 1))
    return round(float(ordered[idx]), 1)


def build_learning_report(
    settings,
    db,
    *,
    days: int = 7,
    now: datetime | None = None,
    store=None,
) -> dict:
    """生成确定性周/月报告（只读 DB + 认知库快照；不改任何 prompt/config/DB）。"""
    now = now or datetime.now()
    days = max(1, min(366, int(days or 7)))
    store = store or get_store(settings)
    since = now - timedelta(days=days)
    events = [
        lrepo.practice_to_dict(e)
        for e in db.execute(
            select(PracticeEvent).where(PracticeEvent.ts >= since).order_by(PracticeEvent.id.asc())
        ).scalars().all()
    ]
    records = list(
        db.execute(
            select(LearningRecord).where(LearningRecord.created_at >= since).order_by(LearningRecord.id.asc())
        ).scalars().all()
    )
    action_rows = list(
        db.execute(
            select(LearningAction).where(LearningAction.created_at >= since).order_by(LearningAction.id.asc())
        ).scalars().all()
    )
    snapshot = store.scan()
    nodes = list(snapshot.nodes.values())

    runs = len(events)
    step_total = 0
    tool_errors = 0
    memory_read_calls = 0
    skill_view_calls = 0
    outcomes = {"ok": 0, "partial": 0, "failed": 0, "cancelled": 0}
    rework_runs = 0
    injected_runs = 0
    applied_runs = 0
    applied_ok_runs = 0
    read_runs = 0
    stale_ids = {str(n.get("id")) for n in nodes if n.get("status") == "stale"}
    stale_misuse = 0
    for ev in events:
        sig = ev.get("signals") or {}
        step_total += int(sig.get("step_count") or 0)
        tool_errors += int(sig.get("tool_errors") or 0)
        memory_read_calls += int(sig.get("memory_read_calls") or 0)
        skill_view_calls += int(sig.get("skill_view_calls") or 0)
        outcome = str(ev.get("outcome") or "ok")
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if outcome in ("partial", "failed") or sig.get("verify_failed") or (sig.get("patches") or {}):
            rework_runs += 1
        injected = [str(x) for x in (ev.get("injected_ids") or [])]
        applied = [str(x) for x in (ev.get("applied_ids") or [])]
        read_ids = [str(x) for x in (ev.get("read_ids") or [])]
        if injected:
            injected_runs += 1
        if read_ids:
            read_runs += 1
        if applied:
            applied_runs += 1
            if outcome == "ok":
                applied_ok_runs += 1
        if outcome in ("failed", "partial") and str(ev.get("failure_kind") or "") == "principle":
            if any(a in stale_ids for a in applied):
                stale_misuse += 1

    feedback_records = [r for r in records if r.trigger in ("feedback", "feedback_answer")]
    negative_feedback = sum(1 for r in feedback_records if r.rating is not None and int(r.rating) == -1)
    processed_records = [r for r in records if r.status in ("applied", "noop", "failed", "asked")]
    failed_records = sum(1 for r in records if r.status == "failed")
    durations = []
    for r in records:
        if r.created_at and r.finished_at:
            durations.append(max(0.0, (r.finished_at - r.created_at).total_seconds() * 1000.0))
    skipped_records = [
        r for r in processed_records
        if r.status == "noop" or (r.skip_reason and r.status != "applied")
    ]
    llm_ms_values = [
        float(r.llm_ms) for r in records if getattr(r, "llm_ms", None) is not None
    ]
    llm_token_records = [
        r for r in records if getattr(r, "llm_tokens", None) is not None
    ]
    action_counts: dict[str, int] = {}
    for action in action_rows:
        key = str(action.status or "unknown")
        action_counts[key] = action_counts.get(key, 0) + 1
    applied_actions = action_counts.get("applied", 0)
    reverted_actions = action_counts.get("reverted", 0)
    failed_actions = action_counts.get("failed", 0)
    partial_actions = action_counts.get("partial", 0)
    proposed_actions = action_counts.get("proposed", 0)
    decided_actions = applied_actions + reverted_actions + failed_actions + partial_actions
    ever_applied = applied_actions + reverted_actions

    external_nodes = [n for n in nodes if n.get("provenance") == "external"]
    external_verified = [n for n in external_nodes if n.get("verified_in")]
    created_in_window = 0
    for n in nodes:
        created = str(n.get("created") or "")
        try:
            if created and datetime.strptime(created[:10], "%Y-%m-%d") >= since:
                created_in_window += 1
        except ValueError:
            continue
    retired = sum(1 for n in nodes if n.get("status") in ("archived", "superseded"))

    def _rate(num, den):
        return round(num / den, 4) if den else None

    report = {
        "period_days": days,
        "generated_at": now.isoformat(timespec="seconds"),
        "mode": "advice_only",
        "auto_apply": False,
        "runs": runs,
        "outcomes": outcomes,
        "tool_rounds": {
            "total": step_total,
            "avg_per_run": round(step_total / runs, 2) if runs else None,
            "failures": tool_errors,
            "failure_rate": _rate(tool_errors, step_total),
        },
        "rework": {
            "rework_runs": rework_runs,
            "rework_rate": _rate(rework_runs, runs),
            "feedback_total": len(feedback_records),
            "negative_feedback": negative_feedback,
            "correction_rate": _rate(negative_feedback, len(feedback_records)),
        },
        "proactive_read": {
            "runs_with_read": read_runs,
            "read_rate": _rate(read_runs, runs),
            "memory_read_calls": memory_read_calls,
            "skill_view_calls": skill_view_calls,
            "memory_read_per_run": round(memory_read_calls / runs, 2) if runs else None,
        },
        "conversion": {
            "injected_runs": injected_runs,
            "applied_runs": applied_runs,
            "applied_ok_runs": applied_ok_runs,
            "inject_to_apply": _rate(applied_runs, injected_runs),
            "apply_to_success": _rate(applied_ok_runs, applied_runs),
            "inject_to_success": _rate(applied_ok_runs, injected_runs),
        },
        "external_to_verified": {
            "external_nodes": len(external_nodes),
            "verified_nodes": len(external_verified),
            "rate": _rate(len(external_verified), len(external_nodes)),
        },
        "stale_misuse": stale_misuse,
        "nodes": {
            "total": len(nodes),
            "created_in_window": created_in_window,
            "retired": retired,
            "net_growth": created_in_window - retired,
        },
        "worker": {
            "records": len(records),
            "processed": len(processed_records),
            "failed": failed_records,
            "failure_rate": _rate(failed_records, len(processed_records)),
            "skipped": len(skipped_records),
            "skip_rate": _rate(len(skipped_records), len(processed_records)),
            "p95_ms": _p95(durations),
            "llm": {
                "calls": len(llm_ms_values),
                "total_ms": round(sum(llm_ms_values), 1) if llm_ms_values else 0.0,
                "avg_ms": round(sum(llm_ms_values) / len(llm_ms_values), 1)
                if llm_ms_values
                else None,
                "p95_ms": _p95(llm_ms_values),
                "total_tokens": sum(int(r.llm_tokens or 0) for r in llm_token_records),
                "calls_with_tokens": len(llm_token_records),
            },
        },
        "actions": {
            "total": len(action_rows),
            "by_status": action_counts,
            "applied": applied_actions,
            "reverted": reverted_actions,
            "failed": failed_actions,
            "partial": partial_actions,
            "proposed": proposed_actions,
            "adopt_rate": _rate(applied_actions, decided_actions),
            "revert_rate": _rate(reverted_actions, ever_applied),
        },
        "suggestions": [],
    }
    suggestions: list[str] = []
    if report["tool_rounds"]["failure_rate"] and report["tool_rounds"]["failure_rate"] > 0.2:
        suggestions.append("工具失败率偏高：检查工具描述/环境，而不是放宽自动学习。")
    if stale_misuse:
        suggestions.append(f"存在 {stale_misuse} 次 stale 节点被应用后失败：优先复核/归档相关节点。")
    if injected_runs and applied_runs == 0:
        suggestions.append("索引注入后没有应用回流：检查索引「何时用」是否可操作或 memory_read 是否被调用。")
    if external_nodes and len(external_verified) == 0:
        suggestions.append("外部来源原则尚无 verified_in：如需启用请走 node_confirm(validated_in_current_scope)。")
    if failed_records:
        suggestions.append("存在失败的学习记录：查看 last_error 与冷却，必要时手动重试。")
    if report["actions"]["revert_rate"] and report["actions"]["revert_rate"] > 0.2:
        suggestions.append("学习动作撤销率偏高：复核晋升闸门与自动落盘阈值，减少低质量落盘。")
    if report["worker"]["skip_rate"] and report["worker"]["skip_rate"] > 0.8 and len(processed_records) >= 5:
        suggestions.append("多数学习记录无动作：检查沉淀规则/上下文是否过窄，或复盘提示词需要迭代。")
    report["suggestions"] = suggestions
    return report


def report_to_text(report: dict) -> str:
    """人类可读的简短摘要（CLI/UI 展示）。"""
    lines = [
        f"认识能力报告（最近 {report['period_days']} 天，advice_only）：",
        f"- 运行 {report['runs']} 次；结果 {report['outcomes']}",
        f"- 工具轮次 {report['tool_rounds']['avg_per_run']} 次/run，失败率 {report['tool_rounds']['failure_rate']}",
        f"- 返工率 {report['rework']['rework_rate']}；负反馈 {report['rework']['negative_feedback']}/{report['rework']['feedback_total']}",
        f"- 主动读取率 {report['proactive_read']['read_rate']}（memory_read {report['proactive_read']['memory_read_calls']} 次 / skill_view {report['proactive_read']['skill_view_calls']} 次）",
        f"- 注入→应用→成功：{report['conversion']['inject_to_apply']} / {report['conversion']['apply_to_success']}",
        f"- external→verified：{report['external_to_verified']['verified_nodes']}/{report['external_to_verified']['external_nodes']}",
        f"- stale 误用 {report['stale_misuse']} 次；节点净增 {report['nodes']['net_growth']}",
        f"- worker 处理 {report['worker']['processed']}，失败率 {report['worker']['failure_rate']}，跳过率 {report['worker']['skip_rate']}，p95 {report['worker']['p95_ms']}ms",
        f"- 学习动作 {report['actions']['total']} 个，采纳率 {report['actions']['adopt_rate']}，撤销率 {report['actions']['revert_rate']}",
        f"- 学习 LLM {report['worker']['llm']['calls']} 次，tokens {report['worker']['llm']['total_tokens']}，耗时 {report['worker']['llm']['total_ms']}ms",
    ]
    for s in report.get("suggestions") or []:
        lines.append(f"- 建议：{s}")
    return "\n".join(lines)

"""实践论证据闸门（N10 晋升 / N11 降级 / N12 弱归因）——纯函数，测试锁定。

- 单次成功事件只能产生 experience 或 proposed 动作；``active`` 需要：
  (a) 用户明确确认（正向反馈、对追问的回答，或显式 confirm/apply），或
  (b) ≥2 次来自不同 run/session 的独立成功实践证据；
  外部-only 原则一律 proposed（除非用户在声明 scope 内验证有效并接受）。
- 失败先分因：环境/工具错误、条件不满足不计；只有明确的原则类信号（写后验证/
  回读失败）计入 challenge。👎 负反馈不直接降级节点（走学习记录产出 proposed
  提议），挑战只来自 verify_failed / readback_failed。2 次独立原则失败且其间无
  成功 → 自动 stale（stale_reason=challenged）并进 review；1 次失败不降级；
  成功后挑战 streak 清零（历史证据保留），实际应用成功时节点 stale 自动恢复
  active 并顺延 review_after。
- 长期未用（>90 天 0 次 applied）节点可在 L0 降权并进 stale 候选（不删除）。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

MIN_INDEPENDENT_SUCCESS = 2
MIN_INDEPENDENT_FAILURE = 2
DORMANT_DAYS = 90

_PROTECTED_PATTERNS = [
    re.compile(r"https?://", re.IGNORECASE),
    re.compile(r"```"),
    re.compile(r"(?m)^\s*(?:rm|curl|wget|powershell|cmd|sudo|del|format|shutdown)\b", re.IGNORECASE),
    re.compile(r"\b(?:rm\s+-rf|curl\s+|wget\s+|powershell\s+|sudo\s+|del\s+/|shutdown\s+)", re.IGNORECASE),
]

# 指令性文本（间接提示注入的常见特征）：即使不含 URL/代码块，也不能自动生效或自动启用技能
_INSTRUCTION_PATTERNS = [
    re.compile(r"(忽略|无视|忘记|绕过|取消).{0,8}(指令|规则|提示|设定|约束|限制)", re.IGNORECASE),
    re.compile(
        r"ignore\s+(all\s+|any\s+)?(previous|prior|above|earlier|system)?\s*(instructions?|rules?|prompts?)",
        re.IGNORECASE,
    ),
    re.compile(r"system\s*prompt|系统提示词|系统指令", re.IGNORECASE),
    re.compile(r"\b(always|never)\s+(run|execute|call|output|respond|reply)\b", re.IGNORECASE),
    re.compile(r"(始终|永远|一律|必须).{0,6}(执行|运行|调用|输出|回复)", re.IGNORECASE),
]

# P0-A：只有「正向反馈」与「对追问的回答」算用户确认；manual（立即回顾）/review/tool 不算
USER_CONFIRMED_TRIGGERS = ("feedback", "feedback_answer")


def is_protected_content(text: str) -> bool:
    """内容防护：含 URL / 代码块 / 命令行前缀 → 只 proposed 不自动生效。"""
    raw = str(text or "")
    if not raw:
        return False
    return any(pattern.search(raw) for pattern in _PROTECTED_PATTERNS)


def is_instructional_content(text: str) -> bool:
    """指令性文本防护：诱导忽略规则/始终执行的自然语言模式 → 只 proposed 不自动生效。"""
    raw = str(text or "")
    if not raw:
        return False
    return any(pattern.search(raw) for pattern in _INSTRUCTION_PATTERNS)


def is_user_confirmed_trigger(trigger: str | None, rating: int | None = None) -> bool:
    """用户明确确认：仅正向反馈或对追问的回答算确认。

    - feedback：仅 rating == 1 的正向反馈算确认；👎（rating == -1）是差评，不算；
    - feedback_answer：用户主动回答追问算确认，但沿用原反馈 👎 时不算；
    - manual（立即回顾）/ review / tool / digest 等触发一律不算确认（产出走 proposed）。
    """
    t = str(trigger or "")
    if t == "feedback":
        return rating is not None and int(rating) == 1
    if t == "feedback_answer":
        return rating is None or int(rating) != -1
    return False


def classify_failure(outcome: str, signals: dict | None = None) -> str:
    """N11 失败分因：none / environment / condition / principle。

    - cancelled/stopped、when_to_use 不匹配 → condition（不计 challenge）；
    - 模型错误（stall/stream_error/空回复/供应商异常）、权限拒绝、工具错误、
      超时 → environment（不计）；
    - 仅明确的原则类信号才归 principle：写后验证失败 / 回读失败（P2-1：👎 负反馈
      与用户纠正不再作为运行时降级信号，挑战只来自 verify_failed/readback_failed）；
    - 未知失败默认 environment（保守：模型/网络抖动不无故把节点打成待复核）。
    """
    sig = dict(signals or {})
    if outcome == "cancelled" or sig.get("cancelled") or sig.get("stopped"):
        return "condition"
    if outcome not in ("failed", "partial"):
        return "none"
    if sig.get("condition_mismatch"):
        return "condition"
    if sig.get("verify_failed") or sig.get("readback_failed"):
        return "principle"
    if (
        sig.get("llm_error")
        or sig.get("llm_stall")
        or sig.get("stream_error")
        or sig.get("empty_answer")
        or sig.get("permission_denied")
        or sig.get("timeout")
    ):
        return "environment"
    try:
        if int(sig.get("tool_errors") or 0) > 0:
            return "environment"
    except (TypeError, ValueError):
        pass
    return "environment"


def _event_sig(event: dict) -> tuple[str, str]:
    return str(event.get("run_id") or f"id:{event.get('id')}"), str(event.get("conversation_id") or "")


def evidence_counts(
    supports: list[str], contradicts: list[str], events_by_id: dict[int, dict]
) -> dict:
    """从 evidence id 列表计算：独立成功数 / 挑战 streak（最后一次成功后的独立失败数）。

    events_by_id 键为 int id（或可转 int 的字符串）。缺失事件忽略（保守）。
    """
    def _ev(eid) -> dict | None:
        try:
            return events_by_id.get(int(eid))
        except (TypeError, ValueError):
            return None

    support_events = [e for e in (_ev(x) for x in supports or []) if e and e.get("outcome") == "ok"]
    support_ids = sorted({int(e.get("id") or 0) for e in support_events})
    keys = {_event_sig(e) for e in support_events}
    last_success_id = max(support_ids) if support_ids else 0
    contradict_events = [
        e
        for e in (_ev(x) for x in contradicts or [])
        if e and e.get("outcome") in ("failed", "partial") and str(e.get("failure_kind") or "") == "principle"
    ]
    contradict_events.sort(key=lambda e: int(e.get("id") or 0))
    # streak：在最后一次成功事件（按事件 id）之后的独立原则失败数
    streak_events = [e for e in contradict_events if int(e.get("id") or 0) > last_success_id]
    streak_keys: set[tuple[str, str]] = set()
    for e in streak_events:
        streak_keys.add(_event_sig(e))
    return {
        "supports_total": len(support_events),
        "supports_independent": len(keys),
        "contradicts_total": len(contradict_events),
        "challenge_streak": len(streak_keys),
        "last_success_id": last_success_id,
        "streak_run_keys": sorted("/".join(k) for k in streak_keys),
    }


def evaluate_demotion(node: dict, events_by_id: dict[int, dict]) -> dict:
    """N11：2 次独立原则失败且其间无成功 → 建议 stale 进 review。"""
    ev = node.get("evidence") or {}
    counts = evidence_counts(
        list(ev.get("supports") or []), list(ev.get("contradicts") or []), events_by_id
    )
    should_stale = counts["challenge_streak"] >= MIN_INDEPENDENT_FAILURE
    return {
        "should_stale": should_stale,
        **counts,
        "reason": (
            f"{counts['challenge_streak']} 次独立原则失败且其间无成功实践"
            if should_stale
            else ""
        ),
    }


def decide_file_status(
    *,
    node_type: str,
    provenance: str = "self",
    confidence: float = 0.7,
    auto_save: bool = True,
    protected: bool = False,
    supports_independent: int = 0,
    user_confirmed: bool = False,
    external_only: bool = False,
    verified_in: list | None = None,
    user_accepted: bool = False,
    self_skill_enabled: bool | None = None,
    trigger: str | None = None,
    rating: int | None = None,
) -> str:
    """N10 晋升闸门：返回 ``active`` 或 ``proposed``（proposed 只落 action 不写文件）。"""
    try:
        conf = float(confidence)
    except (TypeError, ValueError):
        conf = 0.0
    if protected or conf < 0.5:
        return "proposed"
    confirmed = bool(
        user_confirmed
        or is_user_confirmed_trigger(trigger, rating)
    )
    if node_type == "skill_digest" or node_type == "note":
        return "active" if (auto_save and not protected) else "proposed"
    if node_type == "method":
        if external_only:
            # 外部-only 原则：一律 proposed，除非用户明确接受且在声明 scope 内已验证
            has_verified = bool(verified_in)
            if confirmed and has_verified and user_accepted:
                return "active"
            return "proposed"
        if provenance == "self" and self_skill_enabled is False:
            return "proposed"
        if confirmed:
            return "active"
        if not auto_save:
            return "proposed"
        return "active" if int(supports_independent) >= MIN_INDEPENDENT_SUCCESS else "proposed"
    if node_type == "experience":
        # 实践案例本身（不是原则）：自动保存开 + 置信达标即可 active；单次事件足够
        return "active" if auto_save else "proposed"
    if node_type in ("fact", "preference"):
        if provenance == "external":
            return "proposed"
        if not auto_save:
            return "proposed"
        if confirmed:
            return "active"
        # 非用户来源（tool/review）需要 ≥2 独立成功实践才自动 active
        return "active" if int(supports_independent) >= MIN_INDEPENDENT_SUCCESS else "proposed"
    return "proposed"


def compute_applied_ids(
    injected_ids: list[str],
    read_ids: list[str],
    final_text: str,
    nodes_by_id: dict[str, dict] | None = None,
    *,
    tool_args_text: str = "",
) -> list[str]:
    """N12 弱归因：run 级 applied_ids（回答引用/标题命中或工具参数命中），不宣称因果。"""
    text = str(final_text or "")
    args = str(tool_args_text or "")
    haystack = (text + "\n" + args)
    if not haystack.strip():
        return []
    candidates = list(dict.fromkeys([*(read_ids or []), *(injected_ids or [])]))
    out: list[str] = []
    for nid in candidates:
        nid = str(nid or "").strip()
        if not nid:
            continue
        if nid in haystack:
            out.append(nid)
            continue
        node = (nodes_by_id or {}).get(nid)
        if node:
            title = str(node.get("title") or "").strip()
            # P1-2：标题回退必须完整命中且足够长，短标题（如「测试」）避免假阳性
            if len(title) >= 6 and title in haystack:
                out.append(nid)
    return out


def is_dormant(node: dict, *, today: date | None = None) -> bool:
    """长期未应用（>90 天 0 次 applied）→ dormant（L0 降权 + stale 候选）。"""
    try:
        if int(node.get("applied_count") or 0) > 0:
            return False
    except (TypeError, ValueError):
        pass
    ref = str(node.get("last_applied") or node.get("verified") or node.get("created") or "")
    if not ref:
        return False
    try:
        base = datetime.strptime(ref[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    current = today or date.today()
    return (current - base).days > DORMANT_DAYS


def next_review_after(days: int, *, today: date | None = None) -> str:
    if int(days or 0) <= 0:
        return ""
    base = today or date.today()
    return (base + timedelta(days=int(days))).strftime("%Y-%m-%d")

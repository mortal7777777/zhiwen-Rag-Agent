"""会话滚动摘要的窗口行为：粘滞起点 + 高水位触发（缓存前缀稳定性回归）。

背景：压缩会把窗口起点前移、改写历史开头，provider 前缀缓存从第一行起
失效。修复前每轮都丢几条最旧消息，导致每轮缓存断链；本文件锁定
"未触发时窗口逐字节不变、触发时一次回收足够多"的行为。
"""

from __future__ import annotations

import pytest

from app.agent import context as context_mod
from app.agent.context import ContextService


class FakeSettings:
    history_max_messages = 60
    history_max_tokens = 32000
    summary_max_chars = 800
    history_budget_general = 32000
    history_budget_knowledge = 24000
    history_budget_coding = 36000
    history_budget_writing = 36000
    history_budget_translate = 24000


def make_rows(n: int, start_id: int = 1, content: str = "消息"):
    return [
        {
            "id": start_id + i,
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"{content}{i}",
        }
        for i in range(n)
    ]


@pytest.fixture
def svc_state(monkeypatch):
    state = {"rows": [], "summary": None, "up_to": 0, "saved": []}
    monkeypatch.setattr(
        context_mod.repo,
        "list_messages_with_id",
        lambda db, cid, limit=500: list(state["rows"]),
    )
    monkeypatch.setattr(
        context_mod.repo, "get_summary_state", lambda db, cid: (state["summary"], state["up_to"])
    )
    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: None)

    def save_summary(db, cid, summary, up_to_id):
        state["summary"] = summary
        state["up_to"] = up_to_id
        state["saved"].append((summary, up_to_id))

    monkeypatch.setattr(context_mod.repo, "save_summary", save_summary)
    svc = ContextService(FakeSettings(), chat=None)
    monkeypatch.setattr(
        svc, "_summarize", lambda batch, existing, limit=None: "摘要"
    )
    return svc, state


def test_no_compaction_below_high_water(svc_state):
    """窗口 80 条 < 1.5×上限(90)：不压缩、不写摘要。"""
    svc, state = svc_state
    state["rows"] = make_rows(80)
    summary, window = svc.compact_conversation(None, 1)
    assert summary is None
    assert len(window) == 80
    assert state["saved"] == []


def test_compaction_at_high_water_keeps_max(svc_state):
    """窗口 91 条 > 90：压到上限 60 条，摘要边界推进到被丢弃的最后一条。"""
    svc, state = svc_state
    state["rows"] = make_rows(91)
    summary, window = svc.compact_conversation(None, 1)
    assert summary == "摘要"
    assert len(window) == 60
    assert state["up_to"] == 31  # rows[30] 的 id，即被并入摘要的最后一条
    assert state["saved"] == [("摘要", 31)]
    assert window[0]["id"] == 32


def test_window_sticky_across_turns(svc_state):
    """压缩后多轮内窗口起点不变（回归：修复前每轮前移导致缓存每轮失效）。"""
    svc, state = svc_state
    state["rows"] = make_rows(91)
    _, first = svc.compact_conversation(None, 1)
    front = first[0]["id"]

    # 之后两轮各新增 20/30 条，窗口仍不超过 1.5 倍上限 -> 起点必须不变
    state["rows"] = make_rows(111)
    _, second = svc.compact_conversation(None, 1)
    assert second[0]["id"] == front
    state["rows"] = make_rows(121)  # 窗口恰好 90 条，等于高水位不触发
    _, third = svc.compact_conversation(None, 1)
    assert third[0]["id"] == front
    assert len(state["saved"]) == 1  # 只有第一次压缩写了摘要


def test_compaction_resumes_past_high_water(svc_state):
    """再超水位时压缩继续推进，且只总结新增区间、不重复总结。"""
    svc, state = svc_state
    state["rows"] = make_rows(91)
    svc.compact_conversation(None, 1)
    state["rows"] = make_rows(152)  # 窗口 121 条 > 90
    summary, window = svc.compact_conversation(None, 1)
    assert len(window) == 60
    assert window[0]["id"] == 93  # 152-60+1
    assert state["up_to"] == 92
    assert len(state["saved"]) == 2


def test_token_high_water_triggers_compaction(svc_state):
    """条数未超但 token 超自动压缩阈值（预算 90%）：按 token 目标保留最近一段。"""
    svc, state = svc_state
    state["rows"] = make_rows(70, content="字" * 1200)  # 每条约 800 token
    summary, window = svc.compact_conversation(None, 1)
    assert summary == "摘要"
    # 预算 32K、阈值 90% 时保留目标 23040（≈28 条），而不是按 max_messages 留 60 条
    assert len(window) == 28
    assert state["up_to"] == 42  # rows[41] 的 id
    assert len(state["saved"]) == 1


def test_few_giant_rows_compact_by_token(svc_state):
    """条数未到上限但 token 超水位：按 token 保留最近一段并生成摘要。

    回归：旧实现 cutoff=0 直接返回，导致长会话每轮被 trim 静默丢历史、
    永远不生成摘要（2026-11-09）。
    """
    svc, state = svc_state
    state["rows"] = make_rows(20, content="字" * 12000)  # 每条约 8000 token
    summary, window = svc.compact_conversation(None, 1)
    assert summary == "摘要"
    assert len(window) == 2  # 预算 32K、阈值 90% 时保留目标 23040 / 每条约 8K
    assert state["up_to"] == 18  # rows[17] 的 id
    assert state["saved"] == [("摘要", 18)]


def test_trim_keeps_newest_even_if_over_budget():
    """最近一条本身超预算：trim 至少保留它，不能返回空历史。"""
    from app.agent.context import trim_history_for_budget

    rows = [{"content": "x" * 400}, {"content": "x" * 40000}]
    assert trim_history_for_budget(rows, 1000) == [rows[-1]]


def test_token_cutoff_keeps_recent_within_budget():
    from app.agent.context.compact import _token_cutoff

    rows = [{"content": "x" * 400} for _ in range(6)]  # 每条 100 token
    assert _token_cutoff(rows, 250) == 4  # 保留最近 2 条（200），至少压 1 条
    assert _token_cutoff(rows, 1000) == 0  # 全部装得下：无需压缩
    assert _token_cutoff(rows, 0) == 0


def test_summarize_failure_does_not_advance(svc_state, monkeypatch):
    """摘要生成失败：边界不推进（窗口不截断、不写库），避免静默丢历史。"""
    svc, state = svc_state
    monkeypatch.setattr(
        svc, "_summarize", lambda batch, existing, limit=None: None
    )
    state["rows"] = make_rows(91)
    summary, window = svc.compact_conversation(None, 1)
    assert summary is None
    assert len(window) == 91
    assert state["saved"] == []


def make_tool_rows(n: int, chars: int, start_id: int = 1):
    return [
        {
            "id": start_id + i,
            "role": "tool",
            "content": "字" * chars,
            "tool_trace": [{"name": "web_search"}],
        }
        for i in range(n)
    ]


def test_degrade_tool_rows_avoids_summary(svc_state, monkeypatch):
    """token 超水位但条数未触发：先折叠旧工具输出（零 LLM），够降就免摘要。"""
    svc, state = svc_state
    updates = {}
    monkeypatch.setattr(
        context_mod.repo,
        "update_message_contents",
        lambda db, mapping: updates.update(mapping),
    )
    state["rows"] = make_tool_rows(70, 900)  # 每条约 600 token，总 42K；折叠后 ~26.6K < 28800
    summary, window = svc.compact_conversation(object(), 1)
    assert summary is None  # 折叠后回到水位下，不调用摘要模型
    assert state["saved"] == []
    assert len(updates) == 30  # 单次折叠上限
    assert "历史工具输出已折叠" in window[0]["content"]
    assert window[-1]["content"].startswith("字")  # 最近 40% 保持原样
    assert len(window) == 70


def test_degrade_then_summarize_when_still_over(svc_state, monkeypatch):
    """折叠后仍超水位：继续按 token 路径生成摘要（折叠不替代摘要）。"""
    svc, state = svc_state
    updates = {}
    monkeypatch.setattr(
        context_mod.repo,
        "update_message_contents",
        lambda db, mapping: updates.update(mapping),
    )
    monkeypatch.setattr(
        svc, "_summarize", lambda batch, existing, limit=None: "摘要"
    )
    state["rows"] = make_tool_rows(70, 1600)  # 每条约 1067 token，总 ~74.7K
    summary, window = svc.compact_conversation(object(), 1)
    assert summary == "摘要"
    assert updates  # 折叠执行过
    assert len(window) < 70  # 摘要切掉了最早的一段
    assert len(state["saved"]) == 1


class BudgetSettings:
    history_max_messages = 400
    history_max_tokens = 64000
    history_budget_general = 64000
    history_budget_knowledge = 64000
    history_budget_coding = 96000
    history_budget_writing = 96000
    history_budget_translate = 64000
    summary_max_chars = 800
    context_window_reserve = 0  # 本组测试不模拟预留；窗口夹紧见 WindowSettings


class WindowSettings(BudgetSettings):
    model_context_window = 128000
    context_window_reserve = 64000


class BigWindowSettings(BudgetSettings):
    model_context_window = 1_000_000
    context_window_reserve = 64000


def test_token_high_water_is_capped_by_model_window():
    """压缩触发线 = 预算 auto_compact_at_pct%（默认 90%），且不得超过窗口可用上限。"""
    svc = ContextService(WindowSettings(), chat=None)
    assert svc.context_ceiling() == 64000
    assert svc._clamp_to_context_window(400000) == 64000
    assert svc.token_high_water(64000) == 57600  # 64K × 90%，低于窗口可用上限
    assert svc.token_high_water(32000) == 28800  # 32K × 90%
    assert svc.token_compact_target(64000) == 46080  # 阈值 × 80%
    assert svc.token_compact_target(32000) == 23040


def test_auto_compact_at_pct_is_configurable():
    """Auto-compact at 阈值可调：触发水位与保留目标同步缩放，余量比例维持 1.25×。"""

    class LowThresholdSettings(WindowSettings):
        auto_compact_at_pct = 60

    svc = ContextService(LowThresholdSettings(), chat=None)
    assert svc.token_high_water(64000) == 38400  # 64K × 60%
    assert svc.token_compact_target(64000) == 30720  # 38400 × 80%

    class ClampedSettings(WindowSettings):
        auto_compact_at_pct = 120

    clamped = ContextService(ClampedSettings(), chat=None)
    assert clamped.auto_compact_at_pct() == 100  # 超出 50~100 夹紧
    assert clamped.token_high_water(64000) == 64000


def test_token_high_water_keeps_headroom_on_big_window():
    svc = ContextService(BigWindowSettings(), chat=None)
    assert svc._clamp_to_context_window(400000) == 400000
    assert svc.token_high_water(400000) == 360000  # 400K × 90%
    assert svc.token_compact_target(400000) == 288000


def test_history_budget_follows_template_category(monkeypatch):
    """模板类别 -> 预算：coding 用更大预算（压缩与裁剪同一口径）。"""
    svc = ContextService(BudgetSettings(), chat=None)

    class _Conv:
        template_id = 3

    class _Tpl:
        category = "coding"

    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: _Conv())
    monkeypatch.setattr(context_mod.repo, "get_template", lambda db, tid: _Tpl())
    assert svc.history_budget_for(None, 1) == 96000


def test_history_budget_override(monkeypatch):
    """上下文面板「上下文窗口」快捷值：>0 直接作为历史预算（仍受模型窗口钳制）。"""

    class OverrideSettings(BigWindowSettings):
        context_budget_override = 500000

    svc = ContextService(OverrideSettings(), chat=None)
    assert svc.context_budget_override() == 500000
    assert svc.history_budget_for(None, 1) == 500000
    assert svc.history_budget_source(None, 1) == "手动上下文窗口 500000 tokens"
    assert svc.token_high_water(500000) == 450000

    class ClampedOverrideSettings(WindowSettings):
        context_budget_override = 1_000_000

    clamped = ContextService(ClampedOverrideSettings(), chat=None)
    assert clamped.history_budget_for(None, 1) == 64000  # 1M 被 128K 窗口 − 预留夹紧
    assert clamped.token_high_water(64000) == 57600

    class AutoSettings(BigWindowSettings):
        context_budget_override = 0

    auto = ContextService(AutoSettings(), chat=None)
    assert auto.history_budget_for(None, 1) == 64000  # 0=自动，回退模板类别/兜底
    assert auto.history_budget_source(None, 1) == "设置 history_max_tokens"


def test_history_budget_prefers_locked_category(monkeypatch):
    """锁定 bundle 的 category 优先于当前模板（编辑模板分类不应漂移预算）。"""
    import json

    svc = ContextService(BudgetSettings(), chat=None)

    class _Conv:
        template_id = 9
        prompt_bundle = json.dumps({"template_category": "coding"})

    class _Tpl:
        category = "learning"

    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: _Conv())
    monkeypatch.setattr(context_mod.repo, "get_template", lambda db, tid: _Tpl())
    assert svc.history_budget_for(None, 1) == 96000


def test_history_budget_falls_back_without_template(monkeypatch):
    """无模板 / 未知类别 -> 兜底 history_max_tokens。"""
    svc = ContextService(BudgetSettings(), chat=None)
    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: None)
    assert svc.history_budget_for(None, 1) == 64000

    class _Conv:
        template_id = 9

    class _Tpl:
        category = "unknown_cat"

    monkeypatch.setattr(context_mod.repo, "get_template", lambda db, tid: _Tpl())
    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: _Conv())
    assert svc.history_budget_for(None, 1) == 64000


def test_history_budget_supports_learning_category(monkeypatch):
    """P1-10：learning 模板类别纳入预算表（不再静默回退到兜底值）。"""

    class LearningSettings(BudgetSettings):
        history_budget_learning = 48000

    svc = ContextService(LearningSettings(), chat=None)

    class _Conv:
        template_id = 9

    class _Tpl:
        category = "learning"

    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: _Conv())
    monkeypatch.setattr(context_mod.repo, "get_template", lambda db, tid: _Tpl())
    assert svc.history_budget_for(None, 1) == 48000


class SummarySettings(BudgetSettings):
    summary_max_chars_general = 800
    summary_max_chars_coding = 1500
    summary_max_chars_learning = 1100


def test_summary_limit_follows_template_category(monkeypatch):
    """摘要长度按模板类别取：coding 给 1500，未分类回退默认 800。"""
    svc = ContextService(SummarySettings(), chat=None)

    class _Conv:
        template_id = 3

    class _Tpl:
        category = "coding"

    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: _Conv())
    monkeypatch.setattr(context_mod.repo, "get_template", lambda db, tid: _Tpl())
    assert svc._summary_limit(object(), 1) == 1500

    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: None)
    assert svc._summary_limit(object(), 1) == 800

    class _LearnTpl:
        category = "learning"

    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: _Conv())
    monkeypatch.setattr(context_mod.repo, "get_template", lambda db, tid: _LearnTpl())
    assert svc._summary_limit(object(), 1) == 1100


def _tool_call_row(i: int, cid: str) -> dict:
    return {
        "id": i,
        "role": "assistant",
        "content": '{"__tool_calls__": [{"name": "read_file", "args": {}, "id": "%s"}]}' % cid,
    }


def _tool_row(i: int, cid: str) -> dict:
    return {
        "id": i,
        "role": "tool",
        "content": "字" * 800,
        "tool_trace": [{"tool_call_id": cid, "name": "read_file"}],
    }


def test_trim_never_splits_tool_round_group():
    """P1-9：裁剪以工具轮原子组为单位，不产生孤立 ToolMessage。"""
    from app.agent.context import trim_history_for_budget

    # 旧：user(小)+assistant(小)+tool_call+tool(大)；新：user(中)
    rows = [
        {"id": 1, "role": "user", "content": "旧问题"},
        {"id": 2, "role": "assistant", "content": "旧回答"},
        _tool_call_row(3, "c1"),
        _tool_row(4, "c1"),
        {"id": 5, "role": "user", "content": "字" * 200},  # ~50 token
    ]
    # 预算只够最后一条 user + tool 组的一部分 → 不允许只保留 tool 行
    trimmed = trim_history_for_budget(rows, 400)
    if trimmed and trimmed[0]["role"] == "tool":
        raise AssertionError("裁剪后首行是孤立 tool 行")
    # 预算足够容下 user + 整个工具轮组
    trimmed2 = trim_history_for_budget(rows, 1200)
    roles = [r["role"] for r in trimmed2]
    assert "tool" not in roles or roles.index("tool") > 0
    assert not (roles and roles[0] == "tool")


def test_token_cutoff_aligns_to_tool_group():
    from app.agent.context.compact import _token_cutoff

    rows = [
        {"role": "user", "content": "x" * 400},   # 100
        _tool_call_row(2, "c1"),                    # 小（marker 文本 ~ 60 字符）
        _tool_row(3, "c1"),                         # 200 token
        {"role": "user", "content": "x" * 400},    # 100
        {"role": "assistant", "content": "x" * 400},
    ]
    # budget 250：最近 2 条（user+assistant=200）装得下；下一组是工具轮整体
    # （tool_call+tool ≈ 215）放不下 → 切点在索引 3（组起点），绝不落在 2/3 中间
    cutoff = _token_cutoff(rows, 250)
    assert cutoff == 3  # 保留区从索引 3（user）开始：工具轮整组进摘要
    assert rows[cutoff]["role"] != "tool"


def test_compact_conversation_cutoff_never_splits_tool_round(svc_state):
    """P1-9：条数切点落在工具轮中间时回退到组起点，窗口保留完整工具轮。"""
    svc, state = svc_state
    rows = make_rows(55)  # id 1..55
    rows.append(_tool_call_row(56, "c1"))
    for k, cid in enumerate(("c1", "c2", "c3", "c4")):
        rows.append(_tool_row(57 + k, cid))
    rows.append({"id": 61, "role": "assistant", "content": "最终回答"})
    state["rows"] = rows  # 61 条
    svc.settings.history_max_messages = 4  # 高水位 6 → 触发；保留目标 4
    # 原始切点 len-4=57 落在工具轮组（索引 55..59，id 56..60）中间
    summary, window = svc.compact_conversation(None, 1)
    assert summary == "摘要"
    ids = [r["id"] for r in window]
    assert ids == [56, 57, 58, 59, 60, 61]  # 工具轮整组保留（切点回退到组起点）
    assert window[0]["role"] == "assistant" and window[1]["role"] == "tool"


def test_rows_to_history_drops_incomplete_tool_round_whole():
    """P1-9：不完整配对的工具轮整组丢弃，不原地改写 AIMessage.tool_calls。"""
    from app.agent.utils import _rows_to_history

    rows = [
        {"role": "user", "content": "读文件"},
        {
            "role": "assistant",
            "content": '{"__tool_calls__": [{"name": "read_file", "args": {}, "id": "c1"}, {"name": "read_file", "args": {}, "id": "c2"}]}',
        },
        {"role": "tool", "content": "结果1", "tool_trace": [{"tool_call_id": "c1", "name": "read_file"}]},
        {"role": "tool", "content": "孤儿", "tool_trace": [{"tool_call_id": "c9", "name": "read_file"}]},
        {"role": "user", "content": "继续"},
    ]
    rebuilt = _rows_to_history(rows, [])
    types = [type(m).__name__ for m in rebuilt]
    assert types == ["HumanMessage", "HumanMessage"]  # 不完整工具轮 + 孤儿 tool 全部丢弃
    assert not any(getattr(m, "tool_calls", None) for m in rebuilt)


def test_rows_to_history_keeps_complete_tool_round_unchanged():
    from app.agent.utils import _rows_to_history

    rows = [
        {"role": "user", "content": "读文件"},
        {
            "role": "assistant",
            "content": '{"__tool_calls__": [{"name": "read_file", "args": {}, "id": "c1"}]}',
        },
        {"role": "tool", "content": "结果1", "tool_trace": [{"tool_call_id": "c1", "name": "read_file"}]},
        {"role": "assistant", "content": "完成"},
    ]
    rebuilt = _rows_to_history(rows, [])
    ai = [m for m in rebuilt if type(m).__name__ == "AIMessage" and getattr(m, "tool_calls", None)]
    assert len(ai) == 1 and ai[0].tool_calls[0]["id"] == "c1"
    assert [m.tool_call_id for m in rebuilt if type(m).__name__ == "ToolMessage"] == ["c1"]


def _midturn_body(groups: int, tool_chars: int = 1600) -> list:
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    body = []
    for i in range(groups):
        body.append(HumanMessage(content=f"步骤{i}"))
        body.append(
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_file", "args": {"path": f"f{i}.py"}, "id": f"c{i}"}
                ],
            )
        )
        body.append(
            ToolMessage(content="字" * tool_chars, tool_call_id=f"c{i}", name="read_file")
        )
    return body


def test_compact_midturn_no_trigger_returns_body(svc_state):
    svc, _state = svc_state
    called = []
    svc._summarize = lambda *a, **k: called.append(1) or "摘要"
    body = _midturn_body(2, tool_chars=20)
    visible, st = svc.compact_midturn(body, None, db=None, conversation_id=1)
    assert visible == body and st is None and not called


def test_compact_midturn_drops_oldest_and_keeps_tool_groups(svc_state):
    from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

    from app.agent.context.compact import _msg_tokens

    svc, _state = svc_state
    calls = []

    def fake_summarize(batch, existing, limit=None):
        calls.append((len(batch), existing))
        return "轮内摘要"

    svc._summarize = fake_summarize
    body = _midturn_body(30)
    visible, st = svc.compact_midturn(
        body, None, db=None, conversation_id=1, existing_summary="旧摘要"
    )
    assert st and not st.get("failed")
    assert st["summary"] == "轮内摘要" and st["up_to"] > 0
    assert calls and calls[0][1] == "旧摘要"
    assert isinstance(visible[0], SystemMessage)
    assert "轮内摘要" in visible[0].content
    # 保留的最近一段不拆散工具轮：不能以孤立 ToolMessage 开头
    assert not isinstance(visible[1], ToolMessage)
    tail = visible[1:]
    for i, msg in enumerate(tail):
        if isinstance(msg, AIMessage) and msg.tool_calls:
            assert isinstance(tail[i + 1], ToolMessage)
    budget = svc.history_budget_for(None, 1)
    assert sum(_msg_tokens(m) for m in visible) <= svc.token_compact_target(budget) + 1200


def test_compact_midturn_merges_existing_summary_on_next_trigger(svc_state):
    svc, _state = svc_state
    calls = []

    def fake_summarize(batch, existing, limit=None):
        calls.append(existing)
        return f"摘要{len(calls)}"

    svc._summarize = fake_summarize
    body = _midturn_body(30)
    _visible, st = svc.compact_midturn(body, None, db=None, conversation_id=1)
    assert st and st["summary"] == "摘要1"
    # 追加更多工具轮直到再次超水位：摘要应基于上一份轮内摘要继续合并
    body2 = body + _midturn_body(20)
    # 后 20 组的 id 与前 30 组重复不影响分组；补齐唯一 id 仅用于配对检查
    visible2, st2 = svc.compact_midturn(
        body2, st, db=None, conversation_id=1, existing_summary=None
    )
    assert st2 and st2["up_to"] > st["up_to"]
    assert calls[-1] == "摘要1"
    assert st2["summary"] == f"摘要{len(calls)}"
    assert visible2[0].content.endswith(st2["summary"])


def test_compact_midturn_failure_does_not_advance_or_retry(svc_state):
    svc, _state = svc_state
    calls = []
    svc._summarize = lambda batch, existing, limit=None: calls.append(1) or None
    body = _midturn_body(30)
    visible, st = svc.compact_midturn(body, None, db=None, conversation_id=1)
    assert visible == body
    assert st and st.get("failed") is True and st["up_to"] == 0
    visible2, st2 = svc.compact_midturn(body, st, db=None, conversation_id=1)
    assert visible2 == body and st2 == st and len(calls) == 1


def test_midturn_summary_boundary_mapping():
    from app.agent.nodes.finalize import _midturn_summary_boundary

    assert _midturn_summary_boundary([10, 20, 30], 3, 0, {}) is None
    # 折叠边界落在历史前缀内
    assert _midturn_summary_boundary([10, 20, 30], 3, 2, {}) == 20
    # 历史前缀与行 id 数量不一致时不猜，交由兜底压缩
    assert _midturn_summary_boundary([10, 20], 3, 2, {}) is None
    # 折叠边界落到本轮新增消息（chain 下标 = up_to - prefix_len - 1）
    assert _midturn_summary_boundary([10, 20, 30], 3, 5, {0: 101, 1: 102}) == 102
    assert _midturn_summary_boundary([10, 20, 30], 3, 6, {0: 101, 1: 102}) is None

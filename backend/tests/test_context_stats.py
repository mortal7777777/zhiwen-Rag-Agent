"""上下文统计（context_stats）回归：/context 面板字段与窗口口径。

回归背景：context_stats 内嵌的局部变量曾命名为 `effective`，遮蔽了
runtime_config.effective()；由于 Python 静态作用域，函数里任何
effective(...) 调用都会 UnboundLocalError：
"cannot access local variable 'effective' where it is not associated
with a value" → GET /api/agent/context/{id} 500（上下文面板报
"统计失败"）。本文件锁定该接口的返回值与压缩触发口径。
"""

from __future__ import annotations

import pytest

from app.agent import context as context_mod
from app.agent.context import ContextService


class FakeSettings:
    history_max_messages = 10
    history_max_tokens = 32000
    summary_max_chars = 800
    history_budget_general = 32000
    history_budget_knowledge = 24000
    history_budget_coding = 36000
    history_budget_writing = 36000
    history_budget_translate = 24000


def make_rows(n: int, start_id: int = 1):
    return [
        {"id": start_id + i, "role": "user", "content": f"消息{i}"}
        for i in range(n)
    ]


@pytest.fixture
def svc_state(monkeypatch):
    state = {"rows": [], "summary": None, "up_to": 0}
    monkeypatch.setattr(
        context_mod.repo,
        "list_messages_with_id",
        lambda db, cid, limit=500: list(state["rows"]),
    )
    monkeypatch.setattr(
        context_mod.repo, "get_summary_state", lambda db, cid: (state["summary"], state["up_to"])
    )
    monkeypatch.setattr(context_mod.repo, "get_conversation", lambda db, cid: None)
    monkeypatch.setattr(context_mod.repo, "list_agent_runs", lambda db, **kw: [])
    svc = ContextService(FakeSettings(), chat=None)
    return svc, state


def test_context_stats_below_high_water(svc_state):
    """未触发压缩：发送窗口 = 全部未摘要消息（追溯摘要边界）。"""
    svc, state = svc_state
    state["rows"] = make_rows(12)
    state["summary"] = "旧摘要"
    state["up_to"] = 2

    stats = svc.context_stats(None, 1)

    assert stats["message_count"] == 12
    assert stats["summary_covered_messages"] == 2
    assert stats["effective_history_messages"] == 10  # id>2 共 10 条，未压缩
    assert stats["history_max_messages"] == 10
    assert stats["history_high_water_messages"] == 15
    assert stats["compaction_would_trigger"] is False
    assert stats["estimated_tokens"] > 0
    assert stats["sent_estimate_tokens"] == stats["estimated_tokens"]
    assert stats["trimmed_messages"] == 0
    assert stats["budget_source"] == "设置 history_max_tokens"
    assert stats["auto_compact_at_pct"] == 90
    assert stats["history_high_water_tokens"] == 28800  # 32000 × 90%
    assert stats["auto_compact_target_tokens"] == 23040  # 阈值 × 80%（保留 1.25 倍余量）
    assert stats["context_budget_override"] == 0
    assert stats["recent_runs"] == 0
    assert stats["recent_cache_hit_rate"] is None


def test_context_stats_reports_budget_override(svc_state):
    """上下文窗口快捷值：统计里的预算/水位/来源同步按覆盖值计算。"""

    svc, state = svc_state
    svc.settings = type(
        "OverrideSettings",
        (FakeSettings,),
        {"context_budget_override": 16000},
    )()
    state["rows"] = make_rows(3)

    stats = svc.context_stats(None, 1)

    assert stats["context_budget_override"] == 16000
    assert stats["token_budget"] == 16000
    assert stats["budget_source"] == "手动上下文窗口 16000 tokens"
    assert stats["history_high_water_tokens"] == 14400  # 16000 × 90%


def test_context_stats_trigger_reports_post_compaction_count(svc_state):
    """超过 1.5× 高水位：effective = 压缩后保留条数 max(4, 上限)。"""
    svc, state = svc_state
    state["rows"] = make_rows(40)

    stats = svc.context_stats(None, 1)

    assert stats["compaction_would_trigger"] is True
    # 40 条触发压缩 → 保留 max(4, 10) = 10 条
    assert stats["effective_history_messages"] == 10
    assert stats["sent_estimate_tokens"] <= stats["estimated_tokens"]


def test_context_stats_token_trigger_below_message_cap(svc_state):
    """条数未到上限但 token 超水位：统计应反映按 token 压缩后的发送窗口。"""
    svc, state = svc_state
    # 9 条 × 20000 字符 ≈ 45000 token，超过 32000×90%=28800 压缩水位
    state["rows"] = [
        {"id": i + 1, "role": "user", "content": "x" * 20000} for i in range(9)
    ]

    stats = svc.context_stats(None, 1)

    assert stats["compaction_would_trigger"] is True
    assert stats["estimated_tokens"] == 45000  # 压缩前整窗
    assert stats["sent_estimate_tokens"] == 20000  # 保留最近 4 条（目标 23040）
    assert stats["effective_history_messages"] == 4
    assert stats["trimmed_messages"] == 5
    assert stats["trimmed_tokens"] == 25000


def test_context_breakdown_uses_last_run_and_injections(svc_state, monkeypatch):
    """分项估算：系统提示词/工具来自最近 run，注入取最后 user 之后的 system 行。"""
    svc, state = svc_state
    state["rows"] = [
        {"id": 1, "role": "user", "content": "问题一"},
        {"id": 2, "role": "assistant", "content": "回答"},
        {"id": 3, "role": "user", "content": "最新问题"},
        {"id": 4, "role": "system", "content": "【项目记忆】" + "x" * 400},
    ]
    monkeypatch.setattr(
        context_mod.repo,
        "list_agent_runs",
        lambda db, **kw: [
            {
                "token_usage": {
                    "tools_chars": 400,
                    "prompt": {"template_chars": 200, "fragment_chars": 100},
                }
            }
        ],
    )

    stats = svc.context_stats(None, 1)
    b = stats["context_breakdown"]

    assert b["estimated"] is True
    assert b["system_prompt"]["tokens"] == 150  # 300 chars / 2
    assert b["tools"]["tokens"] == 100  # 400 chars / 4
    assert b["question"]["chars"] == len("最新问题")
    assert b["context_injections"]["messages"] == 1
    assert b["context_injections"]["tokens"] > 0
    assert b["context_injections"]["kinds"]["project_memory"]["tokens"] > 0
    assert b["skills_catalog"]["tokens"] == 0
    assert b["kb_inventory"]["tokens"] == 0
    assert b["history"]["tokens"] >= 0
    assert b["total"] == sum(
        b[key]["tokens"]
        for key in (
            "system_prompt",
            "tools",
            "skills_catalog",
            "kb_inventory",
            "context_injections",
            "history",
            "question",
        )
    )


def test_breakdown_classifies_injections_before_question(svc_state):
    """真实落库顺序：D 块 system 行排在最新 user 之前（旧口径会全算进 history）。"""
    svc, state = svc_state
    state["rows"] = [
        {"id": 1, "role": "user", "content": "第一问"},
        {"id": 2, "role": "assistant", "content": "回答一"},
        {
            "id": 3,
            "role": "system",
            "content": "# 当前任务清单（硬约束，跨轮跟踪，用 todo_update 维护）\n- [ ] 步骤一",
        },
        {
            "id": 4,
            "role": "system",
            "content": "当前时间：2026-12-15 10:00（星期二，Asia/Shanghai）。",
        },
        {
            "id": 5,
            "role": "system",
            "content": "以下是对本会话早期内容的摘要（供参考）：旧摘要",
        },
        {"id": 6, "role": "user", "content": "最新问题"},
        {"id": 7, "role": "assistant", "content": "最新回答"},
    ]

    stats = svc.context_stats(None, 1)
    b = stats["context_breakdown"]

    inj = b["context_injections"]
    assert inj["messages"] == 3
    assert inj["kinds"]["todos"]["messages"] == 1
    assert inj["kinds"]["runtime_time"]["messages"] == 1
    assert inj["kinds"]["summary"]["messages"] == 1
    assert inj["kinds"]["turn_notices"]["messages"] == 0
    # 历史消息只含非 system 行（除最新提问）：第一问 + 回答一 + 最新回答
    assert b["history"]["messages"] == 3
    assert b["history"]["by_role"]["user"]["messages"] == 1
    assert b["history"]["by_role"]["assistant"]["messages"] == 2
    assert b["question"]["chars"] == len("最新问题")
    # 注入 + 历史 + 问题 = 发送窗口整窗估算（逐行无遗漏）
    assert (
        inj["tokens"] + b["history"]["tokens"] + b["question"]["tokens"]
        == stats["sent_estimate_tokens"]
    )


def test_breakdown_prefers_latest_run_with_telemetry(svc_state, monkeypatch):
    """最后一条 run 早退无遥测时，分项应回退到更早一条带遥测的记录。"""
    svc, state = svc_state
    state["rows"] = make_rows(3)
    monkeypatch.setattr(
        context_mod.repo,
        "list_agent_runs",
        lambda db, **kw: [
            {"token_usage": {}, "status": "error"},
            {
                "token_usage": {
                    "system_core_chars": 2400,
                    "tools_chars": 800,
                    "tools_breakdown": {
                        "core_chars": 600,
                        "mcp_chars": 200,
                        "count": 12,
                        "mcp_count": 2,
                    },
                    "skills_catalog_chars": 1000,
                    "skills_index": {"visible": 7, "names_only": False},
                    "kb_inventory_chars": 600,
                    "kb_inventory": {"shown": 3, "total": 9},
                    "prompt": {"template_chars": 100},
                    "cache_hit_tokens": 800,
                    "cache_miss_tokens": 200,
                    "llm_calls": 3,
                    "model": "deepseek-v4.1-flash",
                    "prompt_tokens": 1200,
                    "completion_tokens": 300,
                },
            },
        ],
    )

    stats = svc.context_stats(None, 1)
    b = stats["context_breakdown"]

    assert b["system_prompt"]["chars"] == 2400
    assert b["system_prompt"]["tokens"] == 1200
    assert b["tools"]["core_chars"] == 600 and b["tools"]["mcp_chars"] == 200
    assert b["tools"]["count"] == 12 and b["tools"]["mcp_count"] == 2
    assert b["skills_catalog"]["chars"] == 1000
    assert b["skills_catalog"]["visible"] == 7
    assert b["kb_inventory"]["chars"] == 600
    assert b["kb_inventory"]["documents_shown"] == 3
    assert b["kb_inventory"]["documents_total"] == 9
    assert stats["last_run"]["status"] == "error"
    assert stats["recent_cache_hit_rate"] == 0.8
    assert stats["context_window"] >= 0 and stats["context_ceiling"] >= 0


def test_agent_compact_rejects_running_conversation(monkeypatch):
    """运行中手动压缩 → 409，避免改写发送窗口与在跑的 run 争抢历史。"""
    from fastapi import HTTPException

    from app.api import agent as agent_api

    class DummyService:
        context = None

    monkeypatch.setattr(agent_api.repo, "get_conversation", lambda db, cid: object())
    monkeypatch.setattr(agent_api, "is_conversation_active", lambda cid: True)
    with pytest.raises(HTTPException) as exc:
        agent_api.agent_compact(1, DummyService(), db=None)
    assert exc.value.status_code == 409


def test_context_breakdown_degrades_without_runs(svc_state):
    """没有运行记录时仍返回分项结构，提示词/工具为 0，不抛错。"""
    svc, state = svc_state
    state["rows"] = make_rows(3)

    b = svc.context_stats(None, 1)["context_breakdown"]

    assert b["system_prompt"]["tokens"] == 0
    assert b["tools"]["tokens"] == 0
    assert b["history"]["tokens"] >= 0
    assert b["total"] >= b["question"]["tokens"]


def test_kb_inventory_fallback_for_legacy_runs(svc_state, monkeypatch):
    """升级前的 run 没有 kb_inventory_chars 遥测：按当前知识库清单估算，避免长期 0。"""
    svc, state = svc_state
    state["rows"] = make_rows(3)
    monkeypatch.setattr(
        context_mod.repo,
        "list_agent_runs",
        lambda db, **kw: [
            {
                "token_usage": {
                    "prompt": {"template_chars": 100, "fragment_chars": 50},
                    "skills_index": {"chars": 1200, "visible": 3, "names_only": False},
                    "tools_chars": 400,
                }
            }
        ],
    )
    monkeypatch.setattr(context_mod.repo, "list_document_meta", lambda db: {})

    class FakeRag:
        def list_documents(self):
            return [
                {"name": "高等数学.pdf", "relative_path": "高等数学.pdf", "modified": "2026-01-01"},
                {"name": "线性代数.pdf", "relative_path": "线性代数.pdf", "modified": "2026-02-01"},
            ]

    # 旧 run 没有 static_dynamic_chars / kb_inventory_chars，走回退估算
    b = svc.context_stats(object(), 1, rag=FakeRag())["context_breakdown"]
    assert b["kb_inventory"]["chars"] > 0
    assert b["kb_inventory"]["tokens"] > 0
    assert b["kb_inventory"]["documents_shown"] == 2
    assert b["kb_inventory"]["documents_total"] == 2
    # 技能目录同样回退到 skills_index.chars
    assert b["skills_catalog"]["chars"] == 1200
    assert b["skills_catalog"]["tokens"] == 600


def test_kb_inventory_new_run_does_not_use_fallback(svc_state, monkeypatch):
    """新 run 明确记录 static_dynamic_chars（如关闭知识库时 kb=0），不应用当前库回退。"""
    svc, state = svc_state
    state["rows"] = make_rows(3)
    monkeypatch.setattr(
        context_mod.repo,
        "list_agent_runs",
        lambda db, **kw: [
            {
                "token_usage": {
                    "static_dynamic_chars": 1200,
                    "skills_catalog_chars": 1200,
                    "kb_inventory_chars": 0,
                    "kb_inventory": {"shown": 0, "total": 0},
                }
            }
        ],
    )

    def _boom(*a, **kw):
        raise AssertionError("新 run 不应触发回退")

    monkeypatch.setattr(
        context_mod.compact, "_kb_inventory_fallback", _boom
    )

    b = svc.context_stats(object(), 1, rag=object())["context_breakdown"]
    assert b["kb_inventory"]["chars"] == 0
    assert b["kb_inventory"]["documents_shown"] == 0


def test_breakdown_dedupes_static_and_cognition_rows(svc_state, monkeypatch):
    """P1-10：知识库清单/方法论索引的窗口行归入各自分项，不在 injections 里双计。"""
    from app.agent.context import estimate_tokens

    svc, state = svc_state
    kb_text = "# 知识库文档清单（当前已建立索引的文档）\n- 书A.pdf"
    methods = "方法论索引（L0 目录；细节 memory_read/skill_view）\n- 技能目录"
    state["rows"] = [
        {"id": 1, "role": "system", "content": kb_text},
        {"id": 2, "role": "system", "content": methods},
        {"id": 3, "role": "system", "content": "会话进程通知（测试）：事件"},
        {"id": 4, "role": "user", "content": "问题"},
        {"id": 5, "role": "assistant", "content": "回答"},
    ]
    monkeypatch.setattr(
        context_mod.repo,
        "list_agent_runs",
        lambda db, **kw: [
            {
                "token_usage": {
                    "system_core_chars": 0,
                    "tools_chars": 0,
                    "skills_catalog_chars": len(methods),
                    "kb_inventory_chars": len(kb_text),
                    "static_dynamic_chars": len(kb_text),
                    "skills_index": {"chars": len(methods), "visible": 1},
                    "kb_inventory": {"shown": 1, "total": 1},
                }
            }
        ],
    )

    stats = svc.context_stats(None, 1)
    b = stats["context_breakdown"]
    # 知识库清单与方法论索引：按窗口真实行估算（与 sent_estimate_tokens 同口径）
    assert b["kb_inventory"]["tokens"] == estimate_tokens(kb_text)
    assert b["skills_catalog"]["tokens"] == estimate_tokens(methods)
    # 不再计入 context_injections（进程通知仍属注入）
    inj = b["context_injections"]
    assert inj["messages"] == 1
    assert inj["kinds"]["process_events"]["messages"] == 1
    assert inj["kinds"]["static_dynamic"]["messages"] == 0
    assert inj["kinds"]["cognition_methods"]["messages"] == 0
    # 逐行无遗漏且无双计：inj + skills + kb + history + question == 整窗估算
    assert (
        inj["tokens"]
        + b["skills_catalog"]["tokens"]
        + b["kb_inventory"]["tokens"]
        + b["history"]["tokens"]
        + b["question"]["tokens"]
        == stats["sent_estimate_tokens"]
    )
    # total 等于各分项之和（不再把 skills/kb 遥测与窗口行算两遍）
    assert b["total"] == (
        b["system_prompt"]["tokens"]
        + b["tools"]["tokens"]
        + b["skills_catalog"]["tokens"]
        + b["kb_inventory"]["tokens"]
        + inj["tokens"]
        + b["history"]["tokens"]
        + b["question"]["tokens"]
    )

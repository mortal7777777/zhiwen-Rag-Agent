"""认知库 / 学习闭环 V2 评审修复回归（P0-1..8 + P1 关键项）。

覆盖：
- P0-1 methods 索引按 scope 过滤、root 不再重复渲染 method；
- P0-2 失败归因（模型/环境错误计 environment；challenge 只给 read/applied）；
- P0-3 N10 证据链（review/manual 链接游标区间事件；feedback 按 run 精确关联）；
- P0-4 总开关拦截 feedback 写入与 worker 处理；
- P0-5 未回填 message_id 的 tool 记录超时取消 / finalize 取消；
- P0-6 自创技能来源原则按技能启用状态判定注入；
- P0-7 verified_in 只由用户 apply/confirm 写入并按当前 scope 渲染；
- P0-8 多文件动作回滚 / partial 可撤销；
- P1-9 applying 动作启动恢复、P1-10 非法 scope 拒绝、P1-11 范围与 hash 校验；
- P1-14 semantic_fallback 超时。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.cognition.render import (
    principle_injectable,
    render_cognition_blocks,
    render_methods_text,
)
from app.cognition.schema import normalize_node
from app.cognition.search import semantic_fallback
from app.cognition.store import CognitionError, CognitionStore
from app.db import models  # noqa: F401 - 注册全部表
from app.db.database import Base
from app.db.models import (
    AgentRun,
    Conversation,
    LearningAction,
    LearningRecord,
)
from app.learning import repository as lrepo
from app.learning.cleanup import apply_learning_maintenance
from app.learning.evidence import classify_failure, decide_file_status
from app.learning.feedback import set_message_feedback_with_learning
from app.learning.service import LearningService, recover_applying_actions
from app.learning.worker import (
    maybe_create_review_record,
    on_finalize,
    process_record,
    record_practice_event,
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    monkeypatch.setenv("COGNITION_DIR", str(tmp_path / "cognition"))
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = SimpleNamespace(
        data_dir=str(tmp_path / "data"),
        meta_dir=str(tmp_path / "meta"),
        project_memory_file=str(tmp_path / "AGENTS.md"),
        cognition_enabled=True,
        learning_enabled=True,
        learning_review_enabled=True,
        learning_review_on_task_end=True,
        learning_review_on_session_idle=True,
        learning_review_idle_minutes=30,
        learning_review_min_new_messages=2,
        learning_review_max_per_day=10,
        learning_auto_save_memory=True,
        learning_auto_enable_skills=True,
        learning_auto_save_knowledge=False,
        learning_review_days=180,
        learning_preference_review_days=365,
        learning_retention_days=180,
        learning_skill_digest_enabled=False,
        cognition_index_max_chars=12000,
        cognition_semantic_fallback=False,
    )
    store = CognitionStore(tmp_path / "cognition")
    return SimpleNamespace(
        db=db, settings=settings, store=store, tmp_path=tmp_path, monkeypatch=monkeypatch
    )


def _conv(env):
    conv = Conversation(title="t")
    env.db.add(conv)
    env.db.commit()
    env.db.refresh(conv)
    return conv


def _msg(env, conv_id, role="assistant", content="回答"):
    from app.db import repository as repo

    row = repo.add_message(env.db, conv_id, role, content)
    env.db.commit()
    return row


def _method(**over):
    data = {
        "type": "method",
        "title": "原则",
        "content": "原则正文",
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.9,
        "context": "测试语境",
    }
    data.update(over)
    return data


def _fact(**over):
    data = {
        "type": "fact",
        "title": "事实",
        "content": "事实内容",
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.9,
        "context": "测试语境",
    }
    data.update(over)
    return data


def _run(env, conv_id, message_id=None):
    run = AgentRun(
        conversation_id=conv_id,
        question="q",
        status="ok",
        latency_ms=1,
        answer_len=1,
        message_id=message_id,
        created_at=datetime.now(),
    )
    env.db.add(run)
    env.db.commit()
    return run


# ---------------- P0-1 / P0-6 / P0-7 render ----------------


def test_methods_scope_isolation_and_root_no_method_duplicate(env):
    settings = env.settings
    store = env.store
    cur = env.tmp_path / "curproj"
    other = env.tmp_path / "otherproj"
    cur.mkdir()
    other.mkdir()
    cur_slug = store.register_project(cur)
    other_slug = store.register_project(other)
    store.add_node(_method(id="method-glob0001", title="全局原则甲"))
    store.add_node(_method(id="method-othe0001", title="别的项目原则乙", scope=f"project:{other_slug}"))
    store.add_node(_method(id="method-cur00001", title="当前项目原则丙", scope=f"project:{cur_slug}"))
    store.add_node(_method(id="method-task0001", title="任务原则丁", scope="task:debugging"))
    store.add_node(
        _method(id="method-unspec01", title="未定项目原则戊", scope="project:unspecified", scope_note="待确认")
    )
    rendered = render_cognition_blocks(
        settings,
        store,
        project_dir=str(cur),
        fragments={},
        enabled_skill_names=set(),
        enabled_skills=[],
        has_agents_md=False,
    )
    methods = rendered["methods_text"]
    root = rendered["root_text"]
    assert "全局原则甲" in methods and "当前项目原则丙" in methods and "任务原则丁" in methods
    assert "别的项目原则乙" not in methods and "method-othe0001" not in methods
    assert "未定项目原则戊" not in methods
    # root 不再渲染 method（避免与 methods 重复注入）
    assert "全局原则甲" not in root and "当前项目原则丙" not in root
    assert "method-glob0001" not in root
    ids = rendered["injected_ids"]
    assert "method-glob0001" in ids and "method-cur00001" in ids and "method-task0001" in ids
    assert "method-othe0001" not in ids and "method-unspec01" not in ids
    # 无项目上下文：只注入 global + task:*
    snap = store.scan(force=True)
    text_none = render_methods_text(snap, project_scope=None, enabled_skills=[])
    assert "全局原则甲" in text_none and "任务原则丁" in text_none
    assert "当前项目原则丙" not in text_none and "别的项目原则乙" not in text_none
    # 其他项目上下文：只看到自己项目 + global/task
    text_other = render_methods_text(snap, project_scope=f"project:{other_slug}", enabled_skills=[])
    assert "别的项目原则乙" in text_other and "当前项目原则丙" not in text_other


def test_self_skill_principle_injectable_by_enabled_state(env):
    store = env.store
    store.add_node(
        _method(
            id="method-skl00001",
            title="自创技能原则",
            links={"sources": ["skill:agent/demo-skill"]},
        )
    )
    snap = store.scan(force=True)
    node = snap.nodes["method-skl00001"]
    assert principle_injectable(node, snap, enabled_skill_keys=set(), project_scope=None) is False
    enabled = [{"name": "demo-skill", "primary_source": "agent"}]
    assert principle_injectable(
        node, snap, enabled_skill_keys={"demoskill"}, enabled_skills=enabled, project_scope=None
    ) is True
    assert "自创技能原则" in render_methods_text(snap, enabled_skills=enabled)
    assert "自创技能原则" not in render_methods_text(snap, enabled_skills=[])


def test_verified_in_render_matches_current_scope_only(env):
    store = env.store
    cur = env.tmp_path / "curproj"
    other = env.tmp_path / "otherproj"
    cur.mkdir()
    other.mkdir()
    cur_slug = store.register_project(cur)
    other_slug = store.register_project(other)
    store.add_node(
        _method(
            id="method-extp0001",
            title="外部项目原则",
            provenance="external",
            origin="codex",
            validation="unverified",
            verified_in=[{"scope": f"project:{other_slug}", "date": "2026-12-01", "record_id": None}],
        )
    )
    store.add_node(
        _method(
            id="method-extg0001",
            title="外部全局原则",
            provenance="external",
            origin="codex",
            validation="unverified",
            verified_in=[{"scope": "global", "date": "2026-12-01", "record_id": None}],
        )
    )
    snap = store.scan(force=True)
    assert principle_injectable(
        snap.nodes["method-extp0001"], snap, enabled_skill_keys=set(), project_scope=f"project:{cur_slug}"
    ) is False
    assert principle_injectable(
        snap.nodes["method-extp0001"], snap, enabled_skill_keys=set(), project_scope=f"project:{other_slug}"
    ) is True
    assert principle_injectable(
        snap.nodes["method-extg0001"], snap, enabled_skill_keys=set(), project_scope=f"project:{cur_slug}"
    ) is True
    text_cur = render_methods_text(snap, project_scope=f"project:{cur_slug}", enabled_skills=[])
    assert "外部项目原则" not in text_cur
    assert "外部全局原则" in text_cur
    text_other = render_methods_text(snap, project_scope=f"project:{other_slug}", enabled_skills=[])
    assert "外部项目原则" in text_other


# ---------------- P0-7 写入限制：模型不能自称 verified_in ----------------


def test_model_cannot_claim_verified_in_confirm_and_method_add(env, monkeypatch):
    store = env.store
    conv = _conv(env)
    msg = _msg(env, conv.id)
    store.add_node(
        _method(
            id="method-extm0001",
            title="外部原则",
            provenance="external",
            origin="codex",
            validation="unverified",
            status="stale",
        )
    )
    store.add_node(
        {
            "id": "digest-extd0001",
            "type": "skill_digest",
            "title": "外部摘要",
            "content": "外部摘要内容",
            "scope": "global",
            "status": "active",
            "provenance": "external",
            "origin": "codex",
            "confidence": 0.8,
            "context": "性能",
            "skill_name": "perf",
            "skill_source": "codex",
        }
    )
    svc = LearningService(env.settings, store=store)
    rec = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="feedback", status="pending",
        message_id=msg.id, rating=1,
    )
    env.db.commit()
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_confirm",
                    "target_id": "method-extm0001",
                    "validated_in_current_scope": True,
                    "scope": "global",
                },
                {
                    "type": "method_add",
                    "title": "外部新原则",
                    "content": "外部新原则正文",
                    "scope": "global",
                    "context": "性能",
                    "sources": ["digest-extd0001"],
                    "confidence": 0.95,
                    "verified_in": [{"scope": "global", "date": "2026-12-28"}],
                    "user_accepted": True,
                },
            ]
        },
        db=env.db,
    )
    env.db.commit()
    confirmed = store.node_by_id("method-extm0001")
    assert confirmed["status"] == "active"
    assert confirmed.get("verified_in") == []
    states = {r["type"]: r for r in res["results"]}
    # 外部-only 原则仍 proposed（模型不能靠自称 verified_in 直接生效）
    assert states["method_add"]["status"] == "proposed"
    action = env.db.get(LearningAction, states["method_add"]["action_id"])
    payload = json.loads(action.payload_after)
    assert payload["node"].get("verified_in") == []
    # 用户 apply → 写入绑定节点自身 scope 的 verified_in
    applied = svc.apply_proposed_action(env.db, action)
    env.db.commit()
    assert applied["status"] == "applied"
    node = store.node_by_id(action.target_id)
    assert node["status"] == "active"
    assert [v["scope"] for v in node["verified_in"]] == ["global"]


# ---------------- P0-2 失败归因 ----------------


def test_failure_classification_defaults_to_environment():
    assert classify_failure("failed", {"llm_error": True}) == "environment"
    assert classify_failure("failed", {"stream_error": True}) == "environment"
    assert classify_failure("failed", {"llm_stall": True}) == "environment"
    assert classify_failure("failed", {"empty_answer": True}) == "environment"
    # 未知失败不再默认 principle
    assert classify_failure("failed", {}) == "environment"
    # P2-1：👎 负反馈/用户纠正不作为运行时降级信号（挑战只来自 verify_failed/readback_failed）
    assert classify_failure("failed", {"user_rating": -1}) == "environment"
    assert classify_failure("failed", {"user_corrected": True}) == "environment"
    assert classify_failure("failed", {"verify_failed": True}) == "principle"
    assert classify_failure("failed", {"readback_failed": True}) == "principle"


def test_llm_error_does_not_challenge_nodes_and_challenges_only_read_nodes(env):
    store = env.store
    conv = _conv(env)
    store.add_node(_fact(id="fact-n0000001", title="节点A", content="A"))
    store.add_node(_fact(id="fact-n0000002", title="节点B", content="B"))
    # 1) 模型错误：两次 failed 都是 environment → 不写 contradicts、不 stale
    for _ in range(2):
        ev = record_practice_event(
            env.settings,
            env.db,
            store,
            conversation_id=conv.id,
            run_id=None,
            state={"project_dir": None},
            rt={
                "status": "error",
                "error": "模型调用中断：ReadTimeout",
                "cognition_injected_ids": ["fact-n0000001", "fact-n0000002"],
                "cognition_read_ids": [],
            },
            final_text="",
        )
        assert ev["outcome"] == "failed" and ev["failure_kind"] == "environment"
    assert store.node_by_id("fact-n0000001")["status"] == "active"
    assert not (store.node_by_id("fact-n0000001").get("evidence") or {}).get("contradicts")
    env.db.commit()
    # 2) 明确原则失败（写后验证失败）：challenge 只打给 applied_ids（回答实际引用的节点），
    #    读取但未应用的节点不连坐
    for _ in range(2):
        ev = record_practice_event(
            env.settings,
            env.db,
            store,
            conversation_id=conv.id,
            run_id=None,
            state={"project_dir": None},
            rt={
                "status": "error",
                "error": "verify failed",
                "patches": {"verify_fail": True},
                "cognition_injected_ids": ["fact-n0000001", "fact-n0000002"],
                "cognition_read_ids": ["fact-n0000001", "fact-n0000002"],
            },
            final_text="依据 fact-n0000001 的结果完成",
        )
        assert ev["outcome"] == "failed" and ev["failure_kind"] == "principle"
        env.db.commit()
    node_a = store.node_by_id("fact-n0000001")
    node_b = store.node_by_id("fact-n0000002")
    assert node_a["status"] == "stale"
    assert node_a["evidence"]["contradicts"]
    assert node_b["status"] == "active"
    assert not (node_b.get("evidence") or {}).get("contradicts")


# ---------------- P0-3 N10 证据链 ----------------


def test_review_record_links_practice_events_since_cursor(env):
    store = env.store
    conv = _conv(env)
    m1 = _msg(env, conv.id)
    run1 = _run(env, conv.id, message_id=m1.id)
    ev1 = record_practice_event(
        env.settings, env.db, store, conversation_id=conv.id, run_id=run1.id,
        state={"project_dir": None}, rt={"status": "ok"}, final_text="ok",
    )
    env.db.commit()
    state = lrepo.get_or_create_state(env.db, conv.id)
    state.last_reviewed_message_id = 0
    env.db.commit()
    rec = maybe_create_review_record(env.settings, env.db, conv.id, trigger="manual")
    env.db.commit()
    assert rec is not None
    assert json.loads(rec.practice_event_ids) == [ev1["id"]]
    # 游标推进到 m1 之后：旧事件不再关联
    rec.status = "cancelled"
    state.last_reviewed_message_id = m1.id
    env.db.commit()
    m2 = _msg(env, conv.id)
    run2 = _run(env, conv.id, message_id=m2.id)
    ev2 = record_practice_event(
        env.settings, env.db, store, conversation_id=conv.id, run_id=run2.id,
        state={"project_dir": None}, rt={"status": "ok"}, final_text="ok",
    )
    env.db.commit()
    rec2 = maybe_create_review_record(env.settings, env.db, conv.id, trigger="manual")
    env.db.commit()
    assert json.loads(rec2.practice_event_ids) == [ev2["id"]]


def test_feedback_links_event_of_message_run_not_latest(env):
    store = env.store
    conv = _conv(env)
    m1 = _msg(env, conv.id)
    m2 = _msg(env, conv.id)
    run1 = _run(env, conv.id, message_id=m1.id)
    ev1 = record_practice_event(
        env.settings, env.db, store, conversation_id=conv.id, run_id=run1.id,
        state={"project_dir": None}, rt={"status": "ok"}, final_text="ok",
    )
    run2 = _run(env, conv.id, message_id=m2.id)
    ev2 = record_practice_event(
        env.settings, env.db, store, conversation_id=conv.id, run_id=run2.id,
        state={"project_dir": None}, rt={"status": "ok"}, final_text="ok",
    )
    env.db.commit()
    assert ev1["id"] != ev2["id"]
    res = set_message_feedback_with_learning(
        env.db,
        conversation_id=conv.id,
        message_id=m1.id,
        rating=1,
        reason="好",
        settings=env.settings,
    )
    rec = env.db.get(LearningRecord, res["learning"]["record_id"])
    assert json.loads(rec.practice_event_ids) == [ev1["id"]]


def test_review_record_two_success_events_gate_to_active(env):
    store = env.store
    conv = _conv(env)
    m1 = _msg(env, conv.id)
    m2 = _msg(env, conv.id)
    r1 = _run(env, conv.id, message_id=m1.id)
    r2 = _run(env, conv.id, message_id=m2.id)
    ev1 = record_practice_event(
        env.settings, env.db, store, conversation_id=conv.id, run_id=r1.id,
        state={"project_dir": None}, rt={"status": "ok"}, final_text="ok",
    )
    ev2 = record_practice_event(
        env.settings, env.db, store, conversation_id=conv.id, run_id=r2.id,
        state={"project_dir": None}, rt={"status": "ok"}, final_text="ok",
    )
    env.db.commit()
    svc = LearningService(env.settings, store=store)
    action = {
        "type": "node_add",
        "node_type": "fact",
        "title": "自动晋升事实",
        "content": "两次独立成功实践得到的事实。",
        "scope": "global",
        "context": "复盘",
        "confidence": 0.9,
    }
    # 有 2 条独立成功事件 → 自动 active（tool 触发不算用户确认）
    rec = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="tool", status="pending",
        practice_event_ids=[ev1["id"], ev2["id"]],
    )
    env.db.commit()
    res = svc.apply_decision(rec, {"actions": [action]}, db=env.db)
    env.db.commit()
    assert res["applied"] == 1, res
    # 无事件（旧行为）→ 只 proposed
    rec2 = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="tool", status="pending",
        practice_event_ids=[],
    )
    env.db.commit()
    action2 = {**action, "title": "无证据事实", "content": "没有实践事件证据的事实。"}
    res2 = svc.apply_decision(rec2, {"actions": [action2]}, db=env.db)
    env.db.commit()
    assert res2["proposed"] == 1, res2


def test_manual_review_api_links_practice_events(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import learning as learning_api
    from app.db import get_db

    app = FastAPI()
    app.include_router(learning_api.router)
    app.dependency_overrides[get_db] = lambda: env.db
    env.monkeypatch.setattr(learning_api, "_settings", lambda: env.settings)
    client = TestClient(app)
    conv = _conv(env)
    m1 = _msg(env, conv.id)
    r1 = _run(env, conv.id, message_id=m1.id)
    ev = record_practice_event(
        env.settings, env.db, env.store, conversation_id=conv.id, run_id=r1.id,
        state={"project_dir": None}, rt={"status": "ok"}, final_text="ok",
    )
    env.db.commit()
    body = client.post(f"/learning/conversations/{conv.id}/review").json()
    assert body["noop"] is False
    rec = env.db.get(LearningRecord, body["record"]["record_id"])
    assert json.loads(rec.practice_event_ids) == [ev["id"]]


# ---------------- P0-4 总开关 ----------------


def test_master_switch_blocks_feedback_path_and_worker(env):
    store = env.store
    conv = _conv(env)
    msg = _msg(env, conv.id)
    off = SimpleNamespace(**{**vars(env.settings), "learning_enabled": False})
    res = set_message_feedback_with_learning(
        env.db,
        conversation_id=conv.id,
        message_id=msg.id,
        rating=1,
        reason="好",
        settings=off,
    )
    env.db.commit()
    assert res["feedback"] is not None and res["feedback"]["rating"] == 1
    assert res["learning"] is None
    assert res.get("learning_disabled") is True
    assert env.db.query(LearningRecord).count() == 0

    # worker：总开关关闭时不调模型，pending 记录置 cancelled
    rec = lrepo.create_record(env.db, conversation_id=conv.id, trigger="feedback", status="pending", message_id=msg.id)
    env.db.commit()

    class _BoomModel:
        def with_structured_output(self, schema):
            raise AssertionError("总开关关闭时不应调用模型")

        def invoke(self, messages):
            raise AssertionError("总开关关闭时不应调用模型")

    out = process_record(off, env.db, rec.id, store=store, model=_BoomModel())
    env.db.commit()
    assert out is not None and out["status"] == "cancelled"
    env.db.refresh(rec)
    assert rec.status == "cancelled"


# ---------------- P0-5 tool 记录堵死 ----------------


def test_unbound_tool_record_cancelled_by_finalize_ttl_and_maintenance(env):
    store = env.store
    conv = _conv(env)
    # finalize 无助手消息 → 同会话 pending 无 message_id 的 tool 记录直接取消
    rec1 = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="tool", status="pending", message_id=None,
        input_payload={"content": "x", "type": "fact", "scope": "global"},
    )
    env.db.commit()
    out = on_finalize(
        env.settings, env.db, store,
        conversation_id=conv.id, state={"project_dir": None},
        rt={"status": "stopped"}, final_text="", message_id=None, run_id=None,
    )
    env.db.commit()
    env.db.refresh(rec1)
    assert rec1.status == "cancelled" and rec1.last_error == "unbound_tool_record"
    assert out["tool_records_cancelled"] == 1

    # 超时未回填：has_unfinished_record 不再被堵死；维护任务置 cancelled
    rec2 = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="tool", status="pending", message_id=None,
    )
    rec2.created_at = datetime.now() - timedelta(hours=48)
    env.db.commit()
    assert lrepo.has_unfinished_record(env.db, conv.id) is False
    result = apply_learning_maintenance(env.settings, store, env.db, now=datetime.now())
    env.db.commit()
    env.db.refresh(rec2)
    assert rec2.status == "cancelled"
    assert result["expired_tool_records"] >= 1
    # 新记录仍视为未完成
    rec3 = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="tool", status="pending", message_id=None,
    )
    env.db.commit()
    assert rec3.id != rec2.id
    assert lrepo.has_unfinished_record(env.db, conv.id) is True


# ---------------- P0-8 / P1-9 原子性与恢复 ----------------


def test_supersede_rollback_on_second_step_failure(env):
    store = env.store
    conv = _conv(env)
    msg = _msg(env, conv.id)
    store.add_node(_fact(id="fact-old10001", title="旧事实", content="旧内容"))
    svc = LearningService(env.settings, store=store)
    rec = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="feedback", status="pending",
        message_id=msg.id, rating=1,
    )
    env.db.commit()
    orig_add = store.add_node

    def _boom_add(fields, **kwargs):
        raise CognitionError("磁盘写入失败")

    env.monkeypatch.setattr(store, "add_node", _boom_add)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_supersede",
                    "target_id": "fact-old10001",
                    "title": "新事实",
                    "node_type": "fact",
                    "content": "新内容",
                    "scope": "global",
                    "context": "语境",
                    "confidence": 0.9,
                }
            ]
        },
        db=env.db,
    )
    env.db.commit()
    env.monkeypatch.setattr(store, "add_node", orig_add)
    assert res["rejected"] == 1, res
    # 旧节点完好（未被置 superseded），不存在孤立的新节点引用
    old = store.node_by_id("fact-old10001")
    assert old["status"] == "active"
    assert not (old.get("links") or {}).get("superseded_by")
    action = env.db.get(LearningAction, res["results"][0]["action_id"])
    assert action.status == "failed"


def test_supersede_leaves_revertible_partial_when_rollback_fails(env):
    store = env.store
    conv = _conv(env)
    msg = _msg(env, conv.id)
    store.add_node(_fact(id="fact-old20001", title="旧事实", content="旧内容"))
    svc = LearningService(env.settings, store=store)
    rec = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="feedback", status="pending",
        message_id=msg.id, rating=1,
    )
    env.db.commit()
    orig_add = store.add_node
    orig_revert = store.revert_snapshot

    def _boom_add(fields, **kwargs):
        raise CognitionError("磁盘写入失败")

    def _boom_revert(snapshot):
        raise CognitionError("回滚也失败")

    env.monkeypatch.setattr(store, "add_node", _boom_add)
    env.monkeypatch.setattr(store, "revert_snapshot", _boom_revert)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_supersede",
                    "target_id": "fact-old20001",
                    "title": "新事实2",
                    "node_type": "fact",
                    "content": "新内容2",
                    "scope": "global",
                    "context": "语境",
                    "confidence": 0.9,
                }
            ]
        },
        db=env.db,
    )
    env.db.commit()
    env.monkeypatch.setattr(store, "add_node", orig_add)
    env.monkeypatch.setattr(store, "revert_snapshot", orig_revert)
    assert res["results"][0].get("partial") is True, res
    action = env.db.get(LearningAction, res["results"][0]["action_id"])
    assert action.status == "partial"
    assert action.before_snapshot
    # 旧节点此时是 superseded 半成品 → 用 partial 快照撤销恢复
    assert store.node_by_id("fact-old20001")["status"] == "superseded"
    svc.revert_action(env.db, action)
    env.db.commit()
    assert action.status == "reverted"
    assert store.node_by_id("fact-old20001")["status"] == "active"


def test_add_principle_multi_file_failure_rolls_back(env):
    store = env.store
    store.add_node(_fact(id="fact-src00001", title="来源事实", content="来源内容"))
    orig_write_raw = store._write_raw
    calls = {"n": 0}

    def _fail_second(rel, new_text, *, backup=True):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("模拟第二个文件写入失败")
        return orig_write_raw(rel, new_text, backup=backup)

    env.monkeypatch.setattr(store, "_write_raw", _fail_second)
    with pytest.raises(OSError):
        store.add_principle(_method(id="method-roll0001", title="回滚原则"), ["fact-src00001"])
    env.monkeypatch.setattr(store, "_write_raw", orig_write_raw)
    # 原则文件已回滚删除，来源节点未被挂上 principle_id
    assert store.node_by_id("method-roll0001") is None
    assert (store.node_by_id("fact-src00001").get("links") or {}).get("principle_id") is None


def test_recover_applying_actions_reconciles_by_file_state(env):
    store = env.store
    conv = _conv(env)
    # 1) 已写入文件但 DB 停在 applying → 恢复为 applied
    store.add_node(_fact(id="fact-rec00001", title="已写入事实", content="已写入内容"))
    a1 = lrepo.insert_action(
        env.db, record_id=None, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="applying", target_id="fact-rec00001",
        payload_after={"id": "fact-rec00001", "type": "fact", "title": "已写入事实", "content": "已写入内容"},
    )
    # 2) 未写入文件 → failed
    a2 = lrepo.insert_action(
        env.db, record_id=None, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="applying", target_id="fact-never0001",
        payload_after={"id": "fact-never0001", "type": "fact", "title": "不存在", "content": "不存在"},
    )
    env.db.commit()
    stats = recover_applying_actions(store, env.db)
    env.db.commit()
    assert stats["applied"] == 1 and stats["failed"] == 1
    row1 = env.db.get(LearningAction, a1)
    row2 = env.db.get(LearningAction, a2)
    assert row1.status == "applied" and row1.error == "recovered_applying"
    assert row2.status == "failed" and row2.error == "interrupted_before_write"


# ---------------- P1-10 / P1-11 ----------------


def test_invalid_scope_is_rejected_not_silently_global(env):
    store = env.store
    node = normalize_node(_fact(scope="project:My Project"))
    assert node["scope"] == "project:My Project"
    with pytest.raises(CognitionError):
        store.add_node(_fact(id="fact-bad00001", scope="project:My Project", scope_note="bad"))


def test_node_update_scope_guard_and_apply_hash_conflict(env):
    store = env.store
    cur = env.tmp_path / "curproj"
    cur.mkdir()
    cur_slug = store.register_project(cur)
    other = env.tmp_path / "otherproj"
    other.mkdir()
    other_slug = store.register_project(other)
    store.add_node(_fact(id="fact-othr0001", title="别项目事实", content="旧", scope=f"project:{other_slug}"))
    store.add_node(_fact(id="fact-mine0001", title="本项目事实", content="旧内容", scope=f"project:{cur_slug}"))
    conv = _conv(env)
    conv.project_dir = str(cur)
    msg = _msg(env, conv.id)
    env.db.commit()
    svc = LearningService(env.settings, store=store)
    rec = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="tool", status="pending", message_id=msg.id,
    )
    env.db.commit()
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {"type": "node_update", "target_id": "fact-othr0001", "content": "越权修改", "confidence": 0.9},
                {"type": "node_update", "target_id": "fact-mine0001", "content": "提案新内容", "confidence": 0.9},
            ]
        },
        db=env.db,
    )
    env.db.commit()
    states = res["results"]
    assert states[0]["status"] in ("rejected", "failed")
    assert store.node_by_id("fact-othr0001")["content"] == "旧"
    assert states[1]["status"] == "proposed"
    # proposed 后节点被手动改 → apply 409（hash 不一致，不覆盖）
    store.replace_node("fact-mine0001", {"content": "用户手改"})
    action = env.db.get(LearningAction, states[1]["action_id"])
    from app.cognition.store import CognitionConflict

    with pytest.raises(CognitionConflict):
        svc.apply_proposed_action(env.db, action)
    assert store.node_by_id("fact-mine0001")["content"] == "用户手改"


# ---------------- P1-14 / P2-17 ----------------


def test_semantic_fallback_timeout_returns_empty(env):
    store = env.store
    store.add_node(_fact(id="fact-sem00001", content="咖啡内容", title="咖啡"))

    class _SlowEmb:
        def embed_query(self, text):
            time.sleep(0.4)
            return [1.0, 0.0]

    rag = SimpleNamespace(
        embeddings=_SlowEmb(),
        acquire_gpu=lambda: None,
        release_gpu=lambda: None,
    )
    snap = store.scan(force=True)
    t0 = time.monotonic()
    res = semantic_fallback(snap, "咖啡", rag, timeout_s=0.05)
    elapsed = time.monotonic() - t0
    assert res == []
    assert elapsed < 0.35


def test_delete_node_cleans_reverse_principle_links(env):
    store = env.store
    store.add_node(_fact(id="fact-lnk00001", title="来源", content="来源内容"))
    store.add_principle(_method(id="method-lnk00001", title="原则"), ["fact-lnk00001"])
    assert store.node_by_id("fact-lnk00001")["links"]["principle_id"] == "method-lnk00001"
    store.delete_node("method-lnk00001")
    assert store.node_by_id("method-lnk00001") is None
    assert (store.node_by_id("fact-lnk00001").get("links") or {}).get("principle_id") is None

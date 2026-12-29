"""学习闭环：反馈事务 / 证据闸门 / 动作落地与撤销 / worker / API / 清理 测试。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.cognition.store import CognitionStore
from app.db import models  # noqa: F401 - 注册全部表
from app.db import repository as repo
from app.db.database import Base
from app.db.models import (
    AgentRun,
    Conversation,
    LearningAction,
    LearningRecord,
    Message,
    MessageFeedback,
    PracticeEvent,
)
from app.learning import repository as lrepo
from app.learning.cleanup import (
    apply_learning_maintenance,
    cleanup_conversation_learning,
    cleanup_rewind_learning,
)
from app.learning.evidence import (
    classify_failure,
    compute_applied_ids,
    decide_file_status,
    evaluate_demotion,
    evidence_counts,
    is_dormant,
    is_protected_content,
)
from app.learning.feedback import feedback_idem_key, set_message_feedback_with_learning
from app.learning.service import LearningService
from app.learning.worker import (
    answer_record,
    dismiss_record,
    mark_running_records_interrupted,
    maybe_create_review_record,
    on_finalize,
    process_record,
    process_pending,
    record_practice_event,
    retry_record,
    scan_idle_conversations,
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


def _conv(env, title="t"):
    conv = Conversation(title=title)
    env.db.add(conv)
    env.db.commit()
    env.db.refresh(conv)
    return conv


def _msg(env, conv_id, role="assistant", content="回答", run_id=None):
    row = repo.add_message(env.db, conv_id, role, content)
    if run_id is not None:
        pass
    return row


class _FakeRag:
    def __init__(self):
        self.llm_acquired = 0
        self.llm_released = 0
        self.gpu_acquired = 0
        self.gpu_released = 0

    def acquire_llm(self):
        self.llm_acquired += 1

    def release_llm(self):
        self.llm_released += 1

    def acquire_gpu(self):
        self.gpu_acquired += 1

    def release_gpu(self):
        self.gpu_released += 1


class _FakeDecisionModel:
    def __init__(self, decision=None, *, error=None, invoke_text=None):
        self.decision = decision
        self.error = error
        self.invoke_text = invoke_text
        self.calls = 0

    def with_structured_output(self, schema):
        outer = self

        class _S:
            def invoke(self, messages):
                outer.calls += 1
                if outer.error:
                    raise outer.error
                return outer.decision

        return _S()

    def invoke(self, messages):
        self.calls += 1
        if self.error:
            raise self.error
        return SimpleNamespace(content=outer_json(self.invoke_text))


def outer_json(value):
    return json.dumps(value, ensure_ascii=False)


# ---------------- evidence gates ----------------


def test_evidence_gates_unit():
    # 单次成功：fact/preference 非用户确认只 proposed；experience 可 active
    assert decide_file_status(node_type="fact", supports_independent=1, auto_save=True) == "proposed"
    assert decide_file_status(node_type="fact", supports_independent=2, auto_save=True) == "active"
    assert decide_file_status(node_type="fact", user_confirmed=True, auto_save=True) == "active"
    assert decide_file_status(node_type="experience", supports_independent=1, auto_save=True) == "active"
    assert decide_file_status(node_type="fact", confidence=0.4, auto_save=True) == "proposed"
    assert decide_file_status(node_type="fact", protected=True, user_confirmed=True) == "proposed"
    # 外部-only 原则永不自动 active；需确认+已验证+用户接受
    ext_base = dict(node_type="method", provenance="external", external_only=True, auto_save=True)
    assert decide_file_status(**ext_base) == "proposed"
    assert decide_file_status(**ext_base, user_confirmed=True) == "proposed"
    assert decide_file_status(**ext_base, user_confirmed=True, verified_in=[{"scope": "global"}], user_accepted=True) == "active"
    # 自创禁用技能来源原则 proposed
    assert decide_file_status(node_type="method", provenance="self", self_skill_enabled=False) == "proposed"
    # note
    assert decide_file_status(node_type="note", auto_save=False) == "proposed"
    assert decide_file_status(node_type="note", auto_save=True) == "active"


def test_is_protected_and_failure_classification():
    assert is_protected_content("参考 https://example.com 的做法")
    assert is_protected_content("```bash\nls\n```")
    assert is_protected_content("rm -rf /tmp/x")
    assert not is_protected_content("用户偏好简洁回答")
    assert classify_failure("failed", {"user_rating": -1}) == "environment"
    assert classify_failure("failed", {"permission_denied": True}) == "environment"
    assert classify_failure("failed", {"tool_errors": 2}) == "environment"
    assert classify_failure("cancelled", {"cancelled": True}) == "condition"
    assert classify_failure("ok", {}) == "none"
    assert classify_failure("failed", {"verify_failed": True}) == "principle"


def test_evidence_counts_streak_and_demotion():
    events = {
        1: {"id": 1, "run_id": "r1", "conversation_id": 1, "outcome": "ok", "failure_kind": "none"},
        2: {"id": 2, "run_id": "r2", "conversation_id": 1, "outcome": "partial", "failure_kind": "principle"},
        3: {"id": 3, "run_id": "r3", "conversation_id": 2, "outcome": "failed", "failure_kind": "principle"},
        4: {"id": 4, "run_id": "r4", "conversation_id": 3, "outcome": "failed", "failure_kind": "environment"},
    }
    counts = evidence_counts(["1", "4"], ["2", "3", "4"], events)
    assert counts["supports_total"] == 1
    assert counts["supports_independent"] == 1
    assert counts["contradicts_total"] == 2  # 环境失败不计
    assert counts["challenge_streak"] == 2
    node = {"evidence": {"supports": ["1"], "contradicts": ["2", "3"]}}
    verdict = evaluate_demotion(node, events)
    assert verdict["should_stale"] is True
    # 一次失败不降级
    assert evaluate_demotion({"evidence": {"contradicts": ["2"]}}, events)["should_stale"] is False
    # 其间有成功 → streak 清零
    node2 = {"evidence": {"supports": ["1", "2"], "contradicts": ["2", "3"]}}
    # 成功事件 2 不是 ok 所以不算；再放一个 ok 后失败
    events[5] = {"id": 5, "run_id": "r5", "conversation_id": 4, "outcome": "ok", "failure_kind": "none"}
    node3 = {"evidence": {"supports": ["1", "5"], "contradicts": ["2", "3"]}}
    assert evaluate_demotion(node3, events)["should_stale"] is False


def test_compute_applied_ids_and_dormant():
    ids = compute_applied_ids(
        ["fact-a", "fact-b"],
        ["fact-c"],
        "根据 fact-c 的建议，fact-a 已执行",
        {"fact-b": {"title": "标题命中测试"}},
    )
    assert "fact-c" in ids and "fact-a" in ids
    assert "fact-b" not in ids
    old = (datetime.now().date() - timedelta(days=120)).strftime("%Y-%m-%d")
    assert is_dormant({"applied_count": 0, "created": old}) is True
    assert is_dormant({"applied_count": 1, "created": old}) is False
    assert is_dormant({"applied_count": 0, "created": old, "last_applied": datetime.now().strftime("%Y-%m-%d")}) is False


# ---------------- feedback transaction ----------------


def test_feedback_idempotent_reset_cancel_and_immutable(env):
    conv = _conv(env)
    msg = _msg(env, conv.id)
    res = set_message_feedback_with_learning(
        env.db, conversation_id=conv.id, message_id=msg.id, rating=1, reason=" 好 "
    )
    rid = res["learning"]["record_id"]
    assert res["learning"]["status"] == "pending"
    assert res["feedback"]["rating"] == 1 and res["feedback"]["reason"] == "好"
    # 幂等：同 rating+reason 返回同 record
    res2 = set_message_feedback_with_learning(
        env.db, conversation_id=conv.id, message_id=msg.id, rating=1, reason="好"
    )
    assert res2["learning"]["record_id"] == rid
    assert env.db.query(LearningRecord).count() == 1
    # 修改原因：旧未完成记录取消，新记录创建
    res3 = set_message_feedback_with_learning(
        env.db, conversation_id=conv.id, message_id=msg.id, rating=-1, reason="引用不对"
    )
    assert res3["learning"]["record_id"] != rid
    old = env.db.get(LearningRecord, rid)
    assert old.status == "cancelled"
    assert res3["cancelled"] == 1
    new_rec = env.db.get(LearningRecord, res3["learning"]["record_id"])
    assert new_rec.rating == -1 and new_rec.reason == "引用不对"
    # 不可变列：反馈行被改/删后记录仍保留 rating/reason
    fb = env.db.execute(
        select(MessageFeedback).where(MessageFeedback.message_id == msg.id)
    ).scalar_one()
    fb.rating = 1
    fb.reason = "被改"
    env.db.commit()
    assert env.db.get(LearningRecord, new_rec.id).rating == -1
    assert env.db.get(LearningRecord, new_rec.id).reason == "引用不对"
    # rating=0：删除反馈 + 取消未完成记录，不回滚已应用
    res0 = set_message_feedback_with_learning(
        env.db, conversation_id=conv.id, message_id=msg.id, rating=0
    )
    assert res0["feedback"] is None
    assert env.db.get(LearningRecord, new_rec.id).status == "cancelled"
    assert env.db.execute(select(MessageFeedback)).scalar_one_or_none() is None


def test_feedback_reuses_cancelled_record_with_epoch_bump(env):
    conv = _conv(env)
    msg = _msg(env, conv.id)
    r1 = set_message_feedback_with_learning(
        env.db, conversation_id=conv.id, message_id=msg.id, rating=1, reason=""
    )["learning"]["record_id"]
    rec = env.db.get(LearningRecord, r1)
    rec.status = "applied"
    rec.summary = "旧结果"
    env.db.commit()
    # 同 key 重新反馈：重置同一行（epoch+1）并清空旧结果
    r2 = set_message_feedback_with_learning(
        env.db, conversation_id=conv.id, message_id=msg.id, rating=1, reason=""
    )["learning"]
    assert r2["record_id"] == r1
    rec = env.db.get(LearningRecord, r1)
    assert rec.status == "pending"
    assert rec.epoch == 2
    assert rec.summary is None


def test_feedback_http_endpoint_and_messages_summary(env):
    from app.api import conversations as conversations_api
    from app.db import get_db

    app = FastAPI()
    app.include_router(conversations_api.router)
    app.dependency_overrides[get_db] = lambda: env.db
    client = TestClient(app)
    conv = _conv(env)
    msg = _msg(env, conv.id, content="答案正文")
    resp = client.put(f"/messages/{msg.id}/feedback", json={"rating": 1, "reason": "好"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["feedback"]["rating"] == 1
    assert body["learning"]["status"] == "pending"
    # 消息列表附 learning 摘要（一次 IN 查询）
    lst = client.get(f"/conversations/{conv.id}/messages").json()
    assistant = [m for m in lst if m["role"] == "assistant"][0]
    assert assistant["learning"]["status"] == "pending"
    assert assistant["learning"]["record_id"] == body["learning"]["record_id"]
    # rating=0 撤销
    resp0 = client.put(f"/messages/{msg.id}/feedback", json={"rating": 0})
    assert resp0.json()["feedback"] is None
    rec = env.db.get(LearningRecord, body["learning"]["record_id"])
    assert rec.status == "cancelled"


# ---------------- service actions ----------------


def _record(env, trigger="feedback", rating=1, message_id=None, conversation_id=None):
    conv = _conv(env)
    msg = _msg(env, conv.id) if message_id is None else None
    rec = lrepo.create_record(
        env.db,
        conversation_id=conversation_id or conv.id,
        trigger=trigger,
        status="pending",
        message_id=message_id if message_id is not None else msg.id,
        rating=rating,
    )
    env.db.commit()
    return rec


def test_service_node_add_preference_revert_and_gate(env):
    svc = LearningService(env.settings, store=env.store)
    rec = _record(env, trigger="feedback", rating=1)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_add",
                    "node_type": "preference",
                    "title": "偏好简洁回答",
                    "content": "用户喜欢先给结论再展开。",
                    "scope": "global",
                    "context": "日常问答",
                    "confidence": 0.9,
                    "reason": "用户反馈",
                }
            ]
        },
        db=env.db,
    )
    assert res["applied"] == 1 and res["results"][0]["status"] == "applied"
    action_id = res["results"][0]["action_id"]
    node_id = res["results"][0]["target_id"]
    node = env.store.node_by_id(node_id)
    assert node["content"] == "用户喜欢先给结论再展开。"
    assert node.get("evidence", {}).get("supports", []) == []
    # 撤销：动作 reverted，节点文件移除
    action = env.db.get(LearningAction, action_id)
    svc.revert_action(env.db, action)
    env.db.commit()
    assert action.status == "reverted"
    assert env.store.node_by_id(node_id) is None
    # 二次撤销 409
    from app.cognition.store import CognitionConflict

    with pytest.raises(CognitionConflict):
        svc.revert_action(env.db, action)


def test_service_gate_tool_single_success_proposed_and_apply(env):
    svc = LearningService(env.settings, store=env.store)
    rec = _record(env, trigger="tool", rating=None)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_add",
                    "node_type": "fact",
                    "title": "项目端口",
                    "content": "demo 项目前端跑在 5173 端口。",
                    "scope": "global",
                    "context": "demo 开发",
                    "confidence": 0.9,
                }
            ]
        },
        db=env.db,
    )
    assert res["proposed"] == 1 and res["applied"] == 0
    action = env.db.get(LearningAction, res["results"][0]["action_id"])
    assert action.status == "proposed"
    assert env.store.scan(force=True).nodes == {}
    # 用户 apply：落地为 active
    applied = svc.apply_proposed_action(env.db, action)
    env.db.commit()
    assert applied["status"] == "applied"
    node = env.store.node_by_id(action.target_id)
    assert node is not None and node["status"] == "active"
    assert node["content"] == "demo 项目前端跑在 5173 端口。"


def test_service_experience_single_success_active_and_protected_rejected(env):
    svc = LearningService(env.settings, store=env.store)
    rec = _record(env, trigger="tool", rating=None)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_add",
                    "node_type": "experience",
                    "title": "先写测试再改",
                    "content": "修改核心模块前先补回归测试，避免回归。",
                    "scope": "global",
                    "context": "编码任务",
                    "confidence": 0.8,
                },
                {
                    "type": "node_add",
                    "node_type": "fact",
                    "title": "带链接内容",
                    "content": "访问 https://example.com 下载工具。",
                    "scope": "global",
                    "context": "工具安装",
                    "confidence": 0.9,
                },
            ]
        },
        db=env.db,
    )
    assert res["applied"] == 1 and res["proposed"] == 1
    # 防护内容（URL/code/命令）不自动生效
    statuses = {r["type"]: r["status"] for r in res["results"]}
    assert statuses["node_add"] == "proposed"


def test_service_source_protected_content_proposed(env):
    svc = LearningService(env.settings, store=env.store)
    rec = _record(env, trigger="feedback", rating=1)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_add",
                    "node_type": "fact",
                    "title": "命令",
                    "content": "rm -rf /tmp/foo",
                    "scope": "global",
                    "context": "清理",
                    "confidence": 0.9,
                }
            ]
        },
        db=env.db,
    )
    assert res["proposed"] == 1 and env.store.scan(force=True).nodes == {}


def test_service_node_update_and_evidence_merge(env):
    svc = LearningService(env.settings, store=env.store)
    node, _ = env.store.add_node(
        {
            "id": "fact-upd00001",
            "type": "fact",
            "title": "偏好",
            "content": "旧内容",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "语境",
            "evidence": {"supports": []},
        }
    )
    rec = _record(env, trigger="feedback", rating=1)
    # 构造一条成功实践事件
    conv = env.db.get(Conversation, rec.conversation_id)
    run = AgentRun(conversation_id=conv.id, question="q", status="ok", latency_ms=10, answer_len=1, created_at=datetime.now())
    env.db.add(run)
    env.db.commit()
    ev = record_practice_event(
        env.settings, env.db, env.store, conversation_id=conv.id, run_id=run.id,
        state={"project_dir": None}, rt={"status": "ok", "final_text": "ok"}, final_text="ok",
    )
    rec.practice_event_ids = json.dumps([ev["id"]])
    env.db.commit()
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {"type": "node_update", "target_id": "fact-upd00001", "content": "新内容", "confidence": 0.9}
            ]
        },
        db=env.db,
    )
    assert res["applied"] == 1
    node = env.store.node_by_id("fact-upd00001")
    assert node["content"] == "新内容"
    assert str(ev["id"]) in node["evidence"]["supports"]


def test_service_method_external_only_proposed_and_apply(env):
    svc = LearningService(env.settings, store=env.store)
    digest, _ = env.store.add_node(
        {
            "id": "digest-ext00001",
            "type": "skill_digest",
            "title": "外部技能摘要",
            "content": "核心原则：先测量。",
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
    rec = _record(env, trigger="feedback", rating=1)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "method_add",
                    "principle_id": "method-ext11111",
                    "title": "先测量再优化",
                    "content": "优化前先做基线测量。",
                    "scope": "global",
                    "context": "性能优化",
                    "sources": ["digest-ext00001"],
                    "confidence": 0.95,
                }
            ]
        },
        db=env.db,
    )
    assert res["proposed"] == 1, res
    pid = res["results"][0]["target_id"]
    action = env.db.get(LearningAction, res["results"][0]["action_id"])
    assert action.status == "proposed"
    assert env.store.node_by_id(pid) is None
    # apply → 写文件、挂来源
    applied = svc.apply_proposed_action(env.db, action)
    env.db.commit()
    assert applied["status"] == "applied"
    node = env.store.node_by_id(pid)
    assert node is not None
    assert node["provenance"] == "external"
    assert "digest-ext00001" in node["links"]["sources"]
    assert env.store.node_by_id("digest-ext00001")["principle_id"] == pid
    # revert 恢复（删除原则 + 取消 digest 链接）
    svc.revert_action(env.db, action)
    env.db.commit()
    assert env.store.node_by_id(pid) is None
    assert env.store.node_by_id("digest-ext00001")["principle_id"] is None


def test_service_note_add_proposed_then_apply_and_method_link(env):
    svc = LearningService(env.settings, store=env.store)
    env.store.add_node(
        {
            "id": "method-mmm00001",
            "type": "method",
            "title": "原则甲",
            "content": "原则正文",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "测试",
        }
    )
    env.store.add_node(
        {
            "id": "digest-nnn00002",
            "type": "skill_digest",
            "title": "摘要乙",
            "content": "内容",
            "scope": "global",
            "status": "active",
            "provenance": "external",
            "origin": "codex",
            "confidence": 0.8,
            "context": "测试",
            "skill_name": "skill-b",
            "skill_source": "codex",
        }
    )
    rec = _record(env, trigger="feedback", rating=1)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "note_add",
                    "title": "笔记一",
                    "content": "一段知识笔记",
                    "sources": ["digest-nnn00002"],
                    "confidence": 0.9,
                },
                {"type": "method_link", "target_id": "method-mmm00001", "source_id": "digest-nnn00002"},
            ]
        },
        db=env.db,
    )
    states = {r["type"]: r for r in res["results"]}
    assert states["note_add"]["status"] == "proposed"
    assert states["method_link"]["status"] == "applied"
    env.store.replace_node("method-mmm00001", {"links": {"sources": [states["method_link"]["target_id"]]}})
    # note apply
    note_action = env.db.get(LearningAction, states["note_add"]["action_id"])
    applied = svc.apply_proposed_action(env.db, note_action)
    env.db.commit()
    assert applied["status"] == "applied"
    note_node = env.store.node_by_id(note_action.target_id)
    assert note_node and note_node["type"] == "note"
    assert env.store.read_file(f"notes/{note_action.target_id}.md")


def test_service_node_supersede(env):
    env.store.add_node(
        {
            "id": "fact-old00001",
            "type": "fact",
            "title": "旧事实",
            "content": "旧内容",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "语境",
        }
    )
    svc = LearningService(env.settings, store=env.store)
    rec = _record(env, trigger="feedback", rating=1)
    res = svc.apply_decision(
        rec,
        {
            "actions": [
                {
                    "type": "node_supersede",
                    "target_id": "fact-old00001",
                    "title": "新事实",
                    "node_type": "fact",
                    "content": "新内容",
                    "scope": "global",
                    "context": "语境",
                    "confidence": 0.9,
                    "reason": "纠正",
                }
            ]
        },
        db=env.db,
    )
    assert res["applied"] == 1, res
    new_id = res["results"][0]["target_id"]
    old = env.store.node_by_id("fact-old00001")
    assert old["status"] == "superseded"
    assert old["links"]["superseded_by"] == new_id
    new = env.store.node_by_id(new_id)
    assert new["content"] == "新内容"
    # 撤销恢复旧节点并删除新节点
    action = env.db.get(LearningAction, res["results"][0]["action_id"])
    svc.revert_action(env.db, action)
    env.db.commit()
    assert env.store.node_by_id(new_id) is None
    assert env.store.node_by_id("fact-old00001")["status"] == "active"


# ---------------- worker / practice events ----------------


def test_worker_process_record_applied_need_info_answer_dismiss_retry(env):
    conv = _conv(env)
    msg = _msg(env, conv.id, content="回答")
    rec = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="feedback", status="pending",
        message_id=msg.id, rating=1, question=None,
    )
    env.db.commit()
    model = _FakeDecisionModel(
        {
            "need_info": None,
            "skip_reason": None,
            "actions": [
                {
                    "type": "node_add",
                    "node_type": "preference",
                    "title": "偏好测试",
                    "content": "用户偏好先写测试。",
                    "scope": "global",
                    "context": "编码",
                    "confidence": 0.9,
                }
            ],
        }
    )
    rag = _FakeRag()
    out = process_record(
        env.settings, env.db, rec.id, store=env.store, model=model, rag=rag
    )
    assert out["status"] == "applied", out
    env.db.refresh(rec)
    assert rec.status == "applied"
    assert rec.summary
    assert rag.llm_acquired >= 1 and rag.llm_released == rag.llm_acquired

    # need_info → asked（仅 feedback 触发，且无动作）
    rec2 = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="feedback", status="pending",
        message_id=msg.id, rating=-1, reason="没懂",
    )
    env.db.commit()
    model2 = _FakeDecisionModel({"need_info": "用户希望怎样的回答？", "actions": []})
    out2 = process_record(env.settings, env.db, rec2.id, store=env.store, model=model2, rag=rag)
    assert out2["status"] == "asked"
    env.db.refresh(rec2)
    assert rec2.question
    # answer → pending (feedback_answer)，非 asked 再答 409 由 API 层处理
    answered = answer_record(env.db, rec2.id, "更简短的回答")
    env.db.commit()
    assert answered.status == "pending" and answered.trigger == "feedback_answer"
    with pytest.raises(ValueError):
        answer_record(env.db, rec2.id, "x")
    # dismiss
    dismissed = dismiss_record(env.db, rec2.id)
    env.db.commit()
    assert dismissed.status == "cancelled"
    # failed + retry
    rec3 = lrepo.create_record(env.db, conversation_id=conv.id, trigger="review", status="pending")
    env.db.commit()
    model_fail = _FakeDecisionModel(error=RuntimeError("模型不可用"))
    out_fail = process_record(env.settings, env.db, rec3.id, store=env.store, model=model_fail, rag=rag)
    assert out_fail["status"] == "failed"
    env.db.refresh(rec3)
    assert rec3.status == "failed" and rec3.last_error
    assert rec3.cooldown_until is not None
    with pytest.raises(ValueError):
        retry_record(env.db, rec3.id)  # 冷却中
    retried = retry_record(env.db, rec3.id, now=datetime.now() + timedelta(minutes=20))
    env.db.commit()
    assert retried.status == "pending"


def test_worker_breaker_and_running_interrupt(env):
    conv = _conv(env)
    for i in range(3):
        rec = lrepo.create_record(env.db, conversation_id=conv.id, trigger="review", status="pending")
        env.db.commit()
        process_record(env.settings, env.db, rec.id, store=env.store, model=_FakeDecisionModel(error=RuntimeError("x")), rag=_FakeRag())
    from app.learning.worker import breaker_paused

    assert breaker_paused(env.db) is True
    # 熔断期间不建 review record
    assert maybe_create_review_record(env.settings, env.db, conv.id, trigger="review") is None
    # 启动恢复：running → failed interrupted
    rec = lrepo.create_record(env.db, conversation_id=conv.id, trigger="review", status="running")
    env.db.commit()
    count = mark_running_records_interrupted(env.db)
    env.db.commit()
    env.db.refresh(rec)
    assert count >= 1 and rec.status == "failed" and rec.last_error == "interrupted"


def test_practice_event_idempotent_attribution_and_dormant_update(env):
    conv = _conv(env)
    env.store.add_node(
        {
            "id": "fact-attr0001",
            "type": "fact",
            "title": "归因事实",
            "content": "内容",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "语境",
            "applied_count": 0,
        }
    )
    run = AgentRun(conversation_id=conv.id, question="q", status="ok", latency_ms=10, answer_len=2, created_at=datetime.now())
    env.db.add(run)
    env.db.commit()
    state = {"project_dir": None}
    rt = {
        "status": "ok",
        "final_text": "依据 fact-attr0001 结论",
        "cognition_injected_ids": ["fact-attr0001"],
        "cognition_read_ids": ["fact-attr0001"],
        "tool_trace": [],
        "calls": [],
    }
    ev1 = record_practice_event(
        env.settings, env.db, env.store, conversation_id=conv.id, run_id=run.id,
        state=state, rt=rt, final_text=rt["final_text"],
    )
    env.db.commit()
    assert ev1["created"] is True and ev1["outcome"] == "ok"
    ev2 = record_practice_event(
        env.settings, env.db, env.store, conversation_id=conv.id, run_id=run.id,
        state=state, rt=rt, final_text=rt["final_text"],
    )
    env.db.commit()
    assert ev2["created"] is False and ev2["id"] == ev1["id"]
    node = env.store.node_by_id("fact-attr0001")
    assert node["applied_count"] >= 1 and node["last_applied"]
    row = env.db.get(PracticeEvent, ev1["id"])
    assert json.loads(row.applied_ids) == ["fact-attr0001"]
    assert json.loads(row.injected_ids) == ["fact-attr0001"]


def test_on_finalize_backfills_tool_record_triggers_review_and_scan_idle(env):
    conv = _conv(env)
    # 创建一条 tool 提议 pending（message_id 空）与对应运行
    rec_tool = lrepo.create_record(
        env.db,
        conversation_id=conv.id,
        trigger="tool",
        status="pending",
        message_id=None,
        input_payload={"content": "x", "type": "fact", "scope": "global"},
    )
    env.db.commit()
    # 复习会话：插入一条 user + 一条 assistant，且 updated_at 足够旧
    u = _msg(env, conv.id, "user", "问题")
    a = _msg(env, conv.id, "assistant", "回答")
    old_time = datetime.now() - timedelta(minutes=60)
    conv.updated_at = old_time
    env.db.commit()
    result = on_finalize(
        env.settings,
        env.db,
        env.store,
        conversation_id=conv.id,
        state={"todos": [{"text": "步骤一", "done": True}], "plan_steps": []},
        rt={"status": "ok", "plan_only": False, "tool_trace": []},
        final_text="回答",
        message_id=a.id,
        run_id=None,
        rag=_FakeRag(),
    )
    env.db.commit()
    assert result["practice_event"] is not None
    assert result["tool_records_backfilled"] == 1
    env.db.refresh(rec_tool)
    assert rec_tool.message_id == a.id
    # 未完成 tool 记录存在时会话互斥：不建 review
    assert result["review_record_id"] is None
    rec_tool.status = "noop"
    env.db.commit()
    result2 = on_finalize(
        env.settings,
        env.db,
        env.store,
        conversation_id=conv.id,
        state={"todos": [{"text": "步骤一", "done": True}], "plan_steps": []},
        rt={"status": "ok", "plan_only": False, "tool_trace": []},
        final_text="回答",
        message_id=a.id,
        run_id=None,
        rag=_FakeRag(),
    )
    env.db.commit()
    assert result2["review_record_id"]
    # 空闲扫描（没有未完成记录 / 有新消息 / 非活跃）
    review_rec = env.db.get(LearningRecord, result2["review_record_id"])
    # 先把未完成 review 取消以测试空闲扫描
    review_rec.status = "cancelled"
    env.db.commit()
    # 游标回退，新增消息在空闲会话
    state = lrepo.get_or_create_state(env.db, conv.id)
    state.last_reviewed_message_id = 0
    env.db.commit()
    # 断言行数条件：最新消息是 assistant 且不活跃
    created = scan_idle_conversations(
        env.settings,
        env.db,
        now=datetime.now() + timedelta(minutes=45),
        is_active=lambda cid: False,
        has_pending_approval=lambda cid: False,
    )
    assert created, "应创建空闲复盘记录"
    rec = env.db.get(LearningRecord, created[0])
    assert rec.trigger == "review"
    # 每日上限 0 = 不限；已创建后未完成则不再建
    env.settings.learning_review_max_per_day = 1
    created2 = scan_idle_conversations(
        env.settings,
        env.db,
        now=datetime.now() + timedelta(minutes=45),
        is_active=lambda cid: False,
        has_pending_approval=lambda cid: False,
    )
    assert created2 == []


def test_process_pending_priority_and_tool_requires_message_id(env):
    conv = _conv(env)
    msg = _msg(env, conv.id)
    tool_no_msg = lrepo.create_record(env.db, conversation_id=conv.id, trigger="tool", status="pending", message_id=None)
    tool_msg = lrepo.create_record(env.db, conversation_id=conv.id, trigger="tool", status="pending", message_id=msg.id)
    review = lrepo.create_record(env.db, conversation_id=conv.id, trigger="review", status="pending")
    env.db.commit()
    # tool 无 message_id 不会出队；先处理有 message_id 的 tool，再 review，最后空
    model = _FakeDecisionModel({"skip_reason": "无动作", "actions": []})
    out1 = process_pending(env.settings, env.db, store=env.store, model=model, rag=_FakeRag(), limit=1)
    assert out1 and out1[0]["record_id"] == tool_msg.id
    # 释放 review 也会被处理；tool 无 message_id 仍在 pending
    out2 = process_pending(env.settings, env.db, store=env.store, model=model, rag=_FakeRag(), limit=1)
    assert any(r["record_id"] == review.id for r in out2)
    env.db.refresh(tool_no_msg)
    assert tool_no_msg.status == "pending"


# ---------------- API ----------------


def _api_client(env):
    from app.api import learning as learning_api
    from app.db import get_db

    app = FastAPI()
    app.include_router(learning_api.router)
    app.dependency_overrides[get_db] = lambda: env.db
    env.monkeypatch.setattr(learning_api, "_settings", lambda: env.settings)
    return TestClient(app)


def test_learning_api_records_answer_dismiss_apply_revert_review_report(env):
    client = _api_client(env)
    conv = _conv(env)
    msg = _msg(env, conv.id, content="回答正文")
    # 反馈记录 → asked → answer / dismiss
    from app.api import conversations as conversations_api
    from app.db import get_db

    app2 = FastAPI()
    app2.include_router(conversations_api.router)
    app2.dependency_overrides[get_db] = lambda: env.db
    c2 = TestClient(app2)
    fb = c2.put(f"/messages/{msg.id}/feedback", json={"rating": 1, "reason": "好"}).json()
    rid = fb["learning"]["record_id"]
    # 列表 + 单条
    lst = client.get("/learning/records", params={"conversation_id": conv.id}).json()
    assert lst["items"][0]["id"] == rid
    one = client.get(f"/learning/records/{rid}").json()
    assert one["status"] == "pending"
    # 非 asked 回答 → 409
    assert client.post(f"/learning/records/{rid}/answer", json={"answer": "x"}).status_code == 409
    rec = env.db.get(LearningRecord, rid)
    rec.status = "asked"
    rec.question = "请补充?"
    env.db.commit()
    ans = client.post(f"/learning/records/{rid}/answer", json={"answer": "补充"})
    assert ans.status_code == 200 and ans.json()["status"] == "pending"
    assert ans.json()["trigger"] == "feedback_answer"
    # dismiss
    dis = client.post(f"/learning/records/{rid}/dismiss")
    assert dis.status_code == 200 and dis.json()["status"] == "cancelled"
    # propose action + apply + revert
    rec2 = lrepo.create_record(env.db, conversation_id=conv.id, trigger="tool", status="pending", message_id=msg.id)
    action_id = lrepo.insert_action(
        env.db,
        record_id=rec2.id,
        trigger="learning",
        conversation_id=conv.id,
        action_type="node_add",
        status="proposed",
        target_id="fact-api00001",
        payload_after={
            "id": "fact-api00001",
            "type": "fact",
            "title": "API 新节点",
            "content": "API 落地内容",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "tool",
            "confidence": 0.9,
            "context": "API 测试",
        },
    )
    env.db.commit()
    applied = client.post(f"/learning/actions/{action_id}/apply")
    assert applied.status_code == 200, applied.text
    assert applied.json()["status"] == "applied"
    assert env.store.node_by_id("fact-api00001") is not None
    # 幂等 apply
    again = client.post(f"/learning/actions/{action_id}/apply")
    assert again.status_code == 200 and again.json()["status"] == "applied"
    rev = client.post(f"/learning/actions/{action_id}/revert")
    assert rev.status_code == 200 and rev.json()["status"] == "reverted"
    assert env.store.node_by_id("fact-api00001") is None
    # 二次撤销 409
    assert client.post(f"/learning/actions/{action_id}/revert").status_code == 409
    # 未知 404
    assert client.post("/learning/actions/99999/apply").status_code == 404
    # 手动复盘：无新消息 noop；有新消息创建 manual
    rec2.status = "cancelled"
    env.db.commit()
    state = lrepo.get_or_create_state(env.db, conv.id)
    state.last_reviewed_message_id = 999999
    env.db.commit()
    noop = client.post(f"/learning/conversations/{conv.id}/review").json()
    assert noop["noop"] is True
    state.last_reviewed_message_id = 0
    env.db.commit()
    # 取消未完成记录以满足会话互斥
    for r in env.db.query(LearningRecord).filter(LearningRecord.conversation_id == conv.id).all():
        if r.status in ("pending", "running", "asked"):
            r.status = "cancelled"
    env.db.commit()
    manual = client.post(f"/learning/conversations/{conv.id}/review").json()
    assert manual["noop"] is False and manual["record"]["trigger"] == "manual"
    # overview + report
    ov = client.get("/learning/overview").json()
    assert "review_count_today" in ov and "recent_records" in ov
    rep = client.get("/learning/report", params={"days": 7}).json()
    assert rep["mode"] == "advice_only" and rep["auto_apply"] is False
    txt = client.get("/learning/report", params={"days": 7, "format": "text"}).json()
    assert isinstance(txt, str) and "认识能力报告" in txt


def test_manual_review_cooldown(env):
    client = _api_client(env)
    conv = _conv(env)
    _msg(env, conv.id, role="user", content="问题")
    _msg(env, conv.id, role="assistant", content="回答")
    first = client.post(f"/learning/conversations/{conv.id}/review")
    assert first.status_code == 200 and first.json()["noop"] is False
    rec = env.db.get(LearningRecord, first.json()["record"]["id"])
    rec.status = "cancelled"
    env.db.commit()
    second = client.post(f"/learning/conversations/{conv.id}/review")
    assert second.status_code == 429 and "冷却" in second.json()["detail"]
    env.settings.learning_manual_cooldown_minutes = 0
    third = client.post(f"/learning/conversations/{conv.id}/review")
    assert third.status_code == 200 and third.json()["noop"] is False


def test_learning_llm_metrics_recorded_and_reported(env):
    from app.learning.report import build_learning_report

    conv = _conv(env)
    msg = _msg(env, conv.id)
    rec = lrepo.create_record(
        env.db, conversation_id=conv.id, trigger="feedback", status="pending",
        message_id=msg.id, rating=1,
    )
    env.db.commit()

    class _UsageModel:
        def with_structured_output(self, schema, **kwargs):
            class _S:
                def invoke(self, messages):
                    return {
                        "parsed": {"skip_reason": "无动作", "actions": []},
                        "raw": SimpleNamespace(
                            usage_metadata={
                                "input_tokens": 10,
                                "output_tokens": 5,
                                "total_tokens": 15,
                            }
                        ),
                        "parsing_error": None,
                    }

            return _S()

    out = process_record(
        env.settings, env.db, rec.id, store=env.store, model=_UsageModel(), rag=_FakeRag()
    )
    assert out["status"] == "noop"
    env.db.refresh(rec)
    assert rec.llm_ms is not None and rec.llm_ms >= 0
    assert rec.llm_tokens == 15
    data = lrepo.record_to_dict(rec)
    assert data["llm_ms"] == rec.llm_ms and data["llm_tokens"] == 15
    report = build_learning_report(
        env.settings, env.db, days=7, now=datetime.now(), store=env.store
    )
    assert report["worker"]["llm"]["calls"] == 1
    assert report["worker"]["llm"]["total_tokens"] == 15
    assert report["worker"]["llm"]["p95_ms"] is not None


# ---------------- cleanup ----------------


def test_cleanup_conversation_delete_keeps_applied_orphaned(env):
    conv = _conv(env)
    msg = _msg(env, conv.id)
    rec = lrepo.create_record(env.db, conversation_id=conv.id, trigger="feedback", status="applied", message_id=msg.id, rating=1)
    env.db.commit()
    applied_id = lrepo.insert_action(
        env.db, record_id=rec.id, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="applied", target_id="fact-keep0001", before_snapshot={"files": []},
    )
    other_id = lrepo.insert_action(
        env.db, record_id=rec.id, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="proposed", target_id="fact-drop0001",
    )
    pending = lrepo.create_record(env.db, conversation_id=conv.id, trigger="review", status="pending")
    lrepo.insert_practice_event(env.db, run_id=101, conversation_id=conv.id, outcome="ok", signals={}, task_class="", scope="global")
    env.db.add(MessageFeedback(conversation_id=conv.id, message_id=msg.id, rating=1))
    env.db.commit()
    stats = cleanup_conversation_learning(env.db, conv.id)
    env.db.commit()
    assert stats["actions_orphaned"] == 1 and stats["actions_deleted"] == 1
    applied = env.db.get(LearningAction, applied_id)
    assert applied.status == "applied" and applied.orphaned_at is not None and applied.record_id is None
    assert env.db.get(LearningAction, other_id) is None
    assert env.db.query(LearningRecord).filter(LearningRecord.conversation_id == conv.id).count() == 0
    assert env.db.query(PracticeEvent).filter(PracticeEvent.conversation_id == conv.id).count() == 0
    assert env.db.query(MessageFeedback).count() == 0


def test_cleanup_rewind_deletes_boundary_and_resets_cursor(env):
    conv = _conv(env)
    m1 = _msg(env, conv.id, "user", "q1")
    m2 = _msg(env, conv.id, "assistant", "a1")
    m3 = _msg(env, conv.id, "user", "q2")
    m4 = _msg(env, conv.id, "assistant", "a2")
    env.db.add(AgentRun(conversation_id=conv.id, question="q2", status="ok", latency_ms=1, answer_len=1, message_id=m4.id, created_at=datetime.now()))
    env.db.commit()
    run = env.db.query(AgentRun).filter(AgentRun.conversation_id == conv.id).first()
    rec_old = lrepo.create_record(env.db, conversation_id=conv.id, trigger="feedback", status="applied", message_id=m2.id, rating=1)
    rec_new = lrepo.create_record(env.db, conversation_id=conv.id, trigger="feedback", status="pending", message_id=m4.id, rating=1)
    env.db.commit()
    act_new_applied = lrepo.insert_action(
        env.db, record_id=rec_new.id, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="applied", target_id="fact-rew00001",
    )
    act_new_prop = lrepo.insert_action(
        env.db, record_id=rec_new.id, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="proposed", target_id="fact-rew00002",
    )
    lrepo.insert_practice_event(env.db, run_id=run.id, conversation_id=conv.id, outcome="ok", signals={}, task_class="", scope="global")
    lrepo.insert_practice_event(env.db, run_id=run.id - 999, conversation_id=conv.id, outcome="ok", signals={}, task_class="", scope="global")
    env.db.add(MessageFeedback(conversation_id=conv.id, message_id=m4.id, rating=-1))
    env.db.add(MessageFeedback(conversation_id=conv.id, message_id=m2.id, rating=1))
    state = lrepo.get_or_create_state(env.db, conv.id)
    state.last_reviewed_message_id = m4.id
    env.db.commit()
    stats = cleanup_rewind_learning(env.db, conv.id, m3.id)
    env.db.commit()
    assert stats["records_deleted"] == 1
    assert env.db.get(LearningRecord, rec_old.id) is not None
    assert env.db.get(LearningRecord, rec_new.id) is None
    kept = env.db.get(LearningAction, act_new_applied)
    assert kept.status == "applied" and kept.orphaned_at is not None and kept.record_id is None
    assert env.db.get(LearningAction, act_new_prop) is None
    # 边界前的反馈保留；边界后的清理
    fbs = env.db.query(MessageFeedback).all()
    assert [fb.message_id for fb in fbs] == [m2.id]
    state = env.db.get(type(state), conv.id)
    assert state.last_reviewed_message_id == m3.id - 1
    # run 对应实践事件清理；其它保留
    events = env.db.query(PracticeEvent).all()
    assert len(events) == 1 and events[0].run_id == run.id - 999


def test_cleanup_retention_keeps_revertible_applied_and_nodes_due_dormant(env):
    conv = _conv(env)
    old = datetime.now() - timedelta(days=400)
    # 可撤销 applied（节点仍存在且匹配 after_hash）
    env.store.add_node(
        {
            "id": "fact-keep0002",
            "type": "fact",
            "title": "保留",
            "content": "保留内容",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "语境",
        }
    )
    # 被动旧节点 / 到期复核节点
    env.store.add_node(
        {
            "id": "fact-due00001",
            "type": "fact",
            "title": "到期",
            "content": "到期内容",
            "scope": "task:review",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "语境",
            "created": old.strftime("%Y-%m-%d"),
            "verified": old.strftime("%Y-%m-%d"),
            "review_after": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
            "applied_count": 0,
        }
    )
    _, snap_keep = env.store.add_node(
        {
            "id": "fact-keep0003",
            "type": "fact",
            "title": "保留2",
            "content": "保留内容2",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "语境",
        }
    )
    rec_keep = lrepo.create_record(env.db, conversation_id=conv.id, trigger="feedback", status="applied", message_id=None, rating=1)
    rec_keep.created_at = old
    act_keep = lrepo.insert_action(
        env.db, record_id=rec_keep.id, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="applied", target_id="fact-keep0003", before_snapshot=snap_keep,
    )
    rec_old = lrepo.create_record(env.db, conversation_id=conv.id, trigger="review", status="noop")
    rec_old.created_at = old
    act_old = lrepo.insert_action(
        env.db, record_id=rec_old.id, trigger="learning", conversation_id=conv.id,
        action_type="node_add", status="applied", target_id="fact-gone0001", before_snapshot={"files": []},
    )
    for aid in (act_keep, act_old):
        env.db.get(LearningAction, aid).created_at = old
    # P2-3：保留动作仍在撤销窗口内（created 200 天前：> retention 180 天 cutoff，< 365 天窗口）
    env.db.get(LearningAction, act_keep).created_at = datetime.now() - timedelta(days=200)
    # asked 过期
    asked = lrepo.create_record(env.db, conversation_id=conv.id, trigger="feedback", status="asked")
    asked.updated_at = old
    # 旧实践事件
    lrepo.insert_practice_event(env.db, run_id=555, conversation_id=conv.id, outcome="ok", signals={}, task_class="", scope="global")
    env.db.execute(
        PracticeEvent.__table__.update().where(PracticeEvent.run_id == 555).values(ts=old)
    )
    env.db.commit()
    result = apply_learning_maintenance(env.settings, env.store, env.db, now=datetime.now())
    env.db.commit()
    assert result["records_cleaned"] >= 1
    assert env.db.get(LearningRecord, rec_keep.id) is not None
    assert env.db.get(LearningAction, act_keep) is not None
    assert env.db.get(LearningRecord, rec_old.id) is None
    assert env.db.get(LearningAction, act_old) is None
    assert env.db.get(LearningRecord, asked.id).status == "expired"
    assert env.db.query(PracticeEvent).filter(PracticeEvent.run_id == 555).count() == 0
    due = env.store.node_by_id("fact-due00001")
    assert due["status"] == "stale"
    assert due["stale_reason"] == "review_due"
    assert due["dormant"] is True
    assert result["stale_marked"] >= 1
    # 干跑不写
    result_dry = apply_learning_maintenance(env.settings, env.store, env.db, now=datetime.now(), dry_run=True)
    assert result_dry["retention_days"] == 180


# ---------------- DB repo hooks ----------------


def test_repo_delete_and_rewind_hooks_integrated(env):
    conv = _conv(env)
    m1 = _msg(env, conv.id, "user", "q")
    m2 = _msg(env, conv.id, "assistant", "a")
    rec = lrepo.create_record(env.db, conversation_id=conv.id, trigger="feedback", status="pending", message_id=m2.id, rating=1)
    env.db.commit()
    rec_id = rec.id
    # delete via repo hook
    assert repo.delete_conversation(env.db, conv.id) is True
    assert env.db.get(LearningRecord, rec_id) is None
    # rewind via repo hook
    conv2 = _conv(env)
    a = _msg(env, conv2.id, "user", "q")
    b = _msg(env, conv2.id, "assistant", "a")
    r = lrepo.create_record(env.db, conversation_id=conv2.id, trigger="feedback", status="pending", message_id=b.id, rating=1)
    env.db.commit()
    r_id = r.id
    removed = repo.delete_messages_from(env.db, conv2.id, b.id)
    assert removed >= 1
    assert env.db.get(LearningRecord, r_id) is None

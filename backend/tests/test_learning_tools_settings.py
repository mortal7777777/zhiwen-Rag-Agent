"""save_memory 提议工具 / 权限分类 / 设置迁移 / 学习报告 / 工具面预算 测试。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import AgentRun, LearningAction, LearningRecord, PracticeEvent
from app.learning import repository as lrepo
from app.learning.report import build_learning_report, report_to_text


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = SimpleNamespace(
        data_dir=str(tmp_path / "data"),
        meta_dir=str(tmp_path / "meta"),
        cognition_enabled=True,
        learning_enabled=True,
    )
    return SimpleNamespace(db=db, settings=settings, tmp_path=tmp_path, monkeypatch=monkeypatch)


def _bind_short_session(env):
    @contextmanager
    def _session():
        yield env.db

    env.monkeypatch.setattr(lrepo, "short_session", _session)


def _save_tool(env, conv_id=1):
    from app.agent.tools.learning import make_save_memory_tool

    _bind_short_session(env)
    return make_save_memory_tool(env.settings, conv_id)


def test_save_memory_tool_validation_and_proposal(env):
    tool = _save_tool(env)
    # 基础校验不写库
    assert tool.invoke({"content": "", "type": "fact", "scope": "global"})["ok"] is False
    assert tool.invoke({"content": "x" * 601, "type": "fact", "scope": "global"})["ok"] is False
    assert tool.invoke({"content": "x", "type": "other", "scope": "global"})["ok"] is False
    assert tool.invoke({"content": "x", "type": "fact", "scope": "mars"})["ok"] is False
    pref = tool.invoke({"content": "用户喜欢简洁", "type": "preference", "scope": "global"})
    assert pref["ok"] is False and "context" in pref["content"]
    assert env.db.query(LearningRecord).count() == 0
    ok = tool.invoke(
        {
            "content": "用户偏好先写测试",
            "type": "preference",
            "scope": "global",
            "context": "编码任务中",
            "not_applicable": "一次性脚本",
        }
    )
    assert ok["ok"] is True and ok["record_id"]
    row = env.db.get(LearningRecord, ok["record_id"])
    assert row.trigger == "tool" and row.status == "pending"
    assert row.message_id is None
    payload = json.loads(row.input_payload)
    assert payload["content"] == "用户偏好先写测试"
    assert payload["context"] == "编码任务中"
    assert payload["not_applicable"] == "一次性脚本"
    # 超过每日 10 条上限拒绝
    for i in range(9):
        r = tool.invoke({"content": f"事实{i}", "type": "fact", "scope": "global"})
        assert r["ok"] is True
    limited = tool.invoke({"content": "第十一条", "type": "fact", "scope": "global"})
    assert limited["ok"] is False and "上限" in limited["summary"]
    # 关闭总开关返回说明不写库
    env.settings.cognition_enabled = False
    off = tool.invoke({"content": "x", "type": "fact", "scope": "global"})
    assert off["ok"] is False and "关闭" in off["summary"]
    env.settings.cognition_enabled = True
    env.settings.learning_enabled = False
    off2 = tool.invoke({"content": "y", "type": "fact", "scope": "global"})
    assert off2["ok"] is False and "关闭" in off2["summary"]
    # 无会话 id
    env.settings.learning_enabled = True
    from app.agent.tools.learning import make_save_memory_tool

    tool_none = make_save_memory_tool(env.settings, None)
    assert tool_none.invoke({"content": "z", "type": "fact", "scope": "global"})["ok"] is False


def test_save_memory_flow_tool_permission_all_allow():
    from app.permission import capabilities

    assert "save_memory" in capabilities.FLOW_TOOLS


def test_settings_retired_keys_cleanup_and_migration(env):
    db = env.db
    from app.db import repository as repo

    repo.set_meta(
        db,
        "runtime_overrides",
        json.dumps(
            {
                "skills_index_max_chars": 15000,
                "memory_index_enabled": True,
                "memory_auto_extract_min_chars": 400,
                "memory_consolidate_threshold": 10,
                "memory_consolidate_interval_hours": 24,
                "memory_index_max_lines": 50,
                "memory_index_summary_chars": 50,
                "memory_read_max_ids": 8,
                "memory_recall_enabled": True,
                "agent_memory_model": "m-old",
                "learning_auto_save_knowledge": True,
            }
        ),
    )
    db.commit()
    data = runtime_config.load_overrides(db)
    assert data["cognition_index_max_chars"] == 15000
    for key in runtime_config.RETIRED_OVERRIDE_KEYS:
        assert key not in data
    # 写回清理后的 overrides
    raw = json.loads(repo.get_meta(db, "runtime_overrides"))
    assert "skills_index_max_chars" not in raw
    assert raw["cognition_index_max_chars"] == 15000
    assert raw["learning_auto_save_knowledge"] is True
    # 幂等：再次加载不重复迁移
    data2 = runtime_config.load_overrides(db)
    assert data2["cognition_index_max_chars"] == 15000
    # 旧值小于 2000 夹到 2000；坏值不崩溃
    repo.set_meta(db, "runtime_overrides", json.dumps({"skills_index_max_chars": "bad"}))
    db.commit()
    data3 = runtime_config.load_overrides(db)
    assert "cognition_index_max_chars" not in data3
    repo.set_meta(db, "runtime_overrides", json.dumps({"skills_index_max_chars": 500}))
    db.commit()
    data4 = runtime_config.load_overrides(db)
    assert data4["cognition_index_max_chars"] == 2000
    # 退役键不在 EDITABLE_KEYS / _SPECS；新键在
    for key in runtime_config.RETIRED_OVERRIDE_KEYS:
        assert key not in runtime_config.EDITABLE_KEYS
    assert "learning_enabled" in runtime_config.EDITABLE_KEYS
    assert "cognition_index_max_chars" in runtime_config.EDITABLE_KEYS
    # save_overrides 忽略退役键与新键合法保存
    saved = runtime_config.save_overrides(
        db,
        {
            "agent_memory_model": "m-old",
            "learning_auto_save_knowledge": True,
            "learning_review_max_per_day": 9999,
            "cognition_semantic_fallback": True,
        },
        settings=env.settings,
    )
    assert "agent_memory_model" not in saved
    assert saved["learning_auto_save_knowledge"] is True
    assert saved["learning_review_max_per_day"] == 500
    assert saved.get("cognition_semantic_fallback") is True
    runtime_config.load_overrides(db)


def test_learning_report_metrics_and_suggestions(env):
    db = env.db
    now = datetime.now()
    old = now - timedelta(days=2)
    # 实践事件：3 次运行，1 次失败（原则），1 次应用命中
    db.add_all(
        [
            PracticeEvent(
                conversation_id=1, run_id=1, ts=old, task_class="task", scope="global",
                outcome="ok", failure_kind="none",
                signals=json.dumps({"step_count": 4, "tool_errors": 0, "memory_read_calls": 1, "skill_view_calls": 1, "todo_total": 2, "todo_done": 2}),
                injected_ids=json.dumps(["fact-a"]), read_ids=json.dumps(["fact-a"]),
                applied_ids=json.dumps(["fact-a"]), ref_ids="[]", created_at=old,
            ),
            PracticeEvent(
                conversation_id=1, run_id=2, ts=old, task_class="general", scope="global",
                outcome="failed", failure_kind="principle",
                signals=json.dumps({"step_count": 2, "tool_errors": 1, "patches": {"xml": 1}}),
                injected_ids=json.dumps(["fact-a"]), read_ids="[]", applied_ids=json.dumps(["fact-stale001"]),
                ref_ids="[]", created_at=old,
            ),
            PracticeEvent(
                conversation_id=1, run_id=3, ts=old, task_class="general", scope="global",
                outcome="ok", failure_kind="none",
                signals=json.dumps({"step_count": 1}),
                injected_ids="[]", read_ids="[]", applied_ids="[]", ref_ids="[]", created_at=old,
            ),
        ]
    )
    # 学习记录：反馈 2 条其中 1 负反馈；1 条 failed
    for trig, rating, status in (
        ("feedback", -1, "applied"),
        ("feedback", 1, "noop"),
        ("review", None, "failed"),
    ):
        rec = lrepo.create_record(db, conversation_id=1, trigger=trig, status=status, rating=rating)
        rec.created_at = old
        rec.finished_at = old + timedelta(seconds=2)
    # 动作：1 applied + 1 reverted → 采纳率/撤销率 0.5
    for status in ("applied", "reverted"):
        act = lrepo.insert_action(
            db, record_id=None, trigger="manual", action_type="node_add", status=status,
            target_id="fact-act",
        )
        db.get(LearningAction, act).created_at = old
    # 认知库节点：一个 stale，一个 external 未验证
    from app.cognition.store import CognitionStore

    store = CognitionStore(env.tmp_path / "cognition")
    store.add_node(
        {
            "id": "fact-stale001", "type": "fact", "title": "陈旧事实", "content": "x",
            "scope": "global", "status": "stale", "provenance": "self", "origin": "manual",
            "confidence": 0.8, "context": "c", "created": now.strftime("%Y-%m-%d"),
        }
    )
    store.add_node(
        {
            "id": "method-ext0001", "type": "method", "title": "外部原则", "content": "x",
            "scope": "global", "status": "active", "provenance": "external", "origin": "codex",
            "confidence": 0.8, "context": "c", "created": now.strftime("%Y-%m-%d"),
        }
    )
    db.commit()
    report = build_learning_report(env.settings, db, days=7, now=now, store=store)
    assert report["mode"] == "advice_only" and report["auto_apply"] is False
    assert report["runs"] == 3
    assert report["outcomes"]["ok"] == 2 and report["outcomes"]["failed"] == 1
    assert report["tool_rounds"]["failures"] == 1
    assert report["rework"]["negative_feedback"] == 1
    assert report["rework"]["feedback_total"] == 2
    assert report["proactive_read"]["read_rate"] is not None
    assert report["conversion"]["applied_runs"] == 2
    assert report["conversion"]["applied_ok_runs"] == 1  # 失败 run 中 fact-a 不算成功
    assert report["stale_misuse"] == 1  # 失败且原则类、应用了 stale 节点
    assert report["external_to_verified"]["external_nodes"] == 1
    assert report["worker"]["failed"] == 1
    assert report["worker"]["p95_ms"] is not None
    assert report["worker"]["skipped"] == 1 and report["worker"]["skip_rate"] == 0.3333
    assert report["worker"]["llm"]["calls"] == 0
    assert report["actions"]["total"] == 2
    assert report["actions"]["applied"] == 1 and report["actions"]["reverted"] == 1
    assert report["actions"]["adopt_rate"] == 0.5
    assert report["actions"]["revert_rate"] == 0.5
    assert any("stale" in s for s in report["suggestions"])
    text = report_to_text(report)
    assert "认识能力报告" in text and "advice_only" in text


def test_tool_surface_includes_save_memory_unconditionally(monkeypatch):
    """save_memory 无条件注册；记忆工具面描述 ≤250 字。"""
    from app.config import get_settings
    from app.agent.tools.learning import make_save_memory_tool
    from app.agent.tools.memory import make_memory_read_tool

    settings = get_settings()
    save = make_save_memory_tool(settings, conv_id=1)
    read = make_memory_read_tool(settings)
    assert save.name == "save_memory"
    assert read.name == "memory_read"
    assert len(save.description) <= 250
    assert len(read.description) <= 250
    assert "limit" in read.args_schema.model_json_schema()["properties"]
    assert "offset" in read.args_schema.model_json_schema()["properties"]
    # 关闭认知/学习时仍返回工具对象（不按开关增减）
    off_settings = SimpleNamespace(cognition_enabled=False, learning_enabled=False)
    assert make_save_memory_tool(off_settings, conv_id=1).name == "save_memory"
    assert make_memory_read_tool(off_settings).name == "memory_read"

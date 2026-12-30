"""原则同步修复：apply method_add 写 review_after + 技能重消化生成原则更新提案。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.cognition import digest as digest_mod
from app.cognition.digest import SkillDigestService
from app.cognition.schema import digest_node_id
from app.cognition.store import CognitionConflict, CognitionStore
from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import LearningAction
from app.learning import repository as lrepo
from app.learning.evidence import next_review_after
from app.learning.service import LearningService


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    monkeypatch.setattr(runtime_config, "_overrides", {})
    monkeypatch.setenv("COGNITION_DIR", str(tmp_path / "cognition"))
    settings = SimpleNamespace(
        data_dir=str(tmp_path / "data"),
        meta_dir=str(tmp_path / "meta"),
        cognition_enabled=True,
        learning_enabled=True,
        learning_auto_save_memory=True,
        learning_auto_enable_skills=True,
        learning_auto_save_knowledge=False,
        learning_review_days=180,
        learning_preference_review_days=365,
        learning_skill_digest_enabled=False,
    )
    store = CognitionStore(tmp_path / "cognition")
    return SimpleNamespace(
        db=db, settings=settings, store=store, tmp_path=tmp_path, monkeypatch=monkeypatch
    )


def _skill_file(tmp_path, name, source="codex", text=None):
    body = text or "# 技能\n\n这是一个足够长的技能正文，用于测试消化流程。不少于四十字，并且带有足够多的填充内容。\n"
    p = tmp_path / "skills" / source / name / "SKILL.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return {
        "name": name,
        "path": str(p),
        "description": f"{name} 技能描述",
        "primary_source": source,
        "source": source,
        "sources": [source],
        "when_to_use": "需要时",
        "when_not_to_use": "",
        "excerpt": body,
    }


class _FakeDigestModel:
    def __init__(self, output):
        self.output = output

    def with_structured_output(self, schema):
        outer = self

        class _S:
            def invoke(self, messages):
                return dict(outer.output)

        return _S()

    def invoke(self, messages):
        return self.output


def _output(title, principle, applicable="通用场景", confidence=0.85, **extra):
    return {
        "title": title,
        "summary": f"{title}摘要",
        "scope": "global",
        "principle": principle,
        "applicable_when": applicable,
        "new_principle": False,
        "confidence": confidence,
        **extra,
    }


def _principle_fields(node_id, title, content, *, when="通用场景"):
    return {
        "id": node_id,
        "type": "method",
        "title": title,
        "content": content,
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
        "confidence": 0.8,
        "context": when,
        "when_to_use": when,
        "not_applicable": "",
        "links": {"sources": []},
    }


def _make_service(env):
    svc = SkillDigestService(env.settings, store=env.store)
    svc._enabled_names = lambda db=None: {"sync-a"}
    return svc


def _setup_attached_digest(env, monkeypatch):
    pid = "method-sync0001"
    env.store.add_principle(
        _principle_fields(pid, "先测量原则", "优化前先做基线测量。"), []
    )
    skill = _skill_file(env.tmp_path, "sync-a", source="codex")
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill])
    svc = _make_service(env)
    model = _FakeDigestModel(
        _output(
            "先测量原则",
            "优化前先做基线测量。",
            applicable="性能优化",
            attach_to_principle_id=pid,
        )
    )
    report = svc.run(mode="changed", db=env.db, model=model)
    env.db.commit()
    did = digest_node_id("codex", "sync-a")
    assert report["attached"] == 1
    node = env.store.node_by_id(did)
    assert node["principle_id"] == pid
    assert did in env.store.node_by_id(pid)["links"]["sources"]
    return pid, did, skill, svc


# ---------------- apply method_add 写 review_after ----------------


def test_apply_method_add_sets_review_after(env):
    node = {
        "id": "method-review01",
        "type": "method",
        "title": "新原则",
        "content": "先测量再优化。",
        "scope": "global",
        "status": "active",
        "confidence": 0.8,
        "provenance": "external",
        "origin": "codex",
        "level": "principle",
        "context": "测试",
        "when_to_use": "测试",
        "links": {"sources": ["digest-00000001"]},
    }
    action_id = lrepo.insert_action(
        env.db,
        record_id=None,
        trigger="digest",
        action_type="method_add",
        status="proposed",
        target_id="method-review01",
        payload_after={"node": node, "sources": ["digest-00000001"]},
        reason="测试动作",
    )
    env.db.commit()
    service = LearningService(env.settings, store=env.store)
    applied = service.apply_proposed_action(env.db, env.db.get(LearningAction, action_id))
    env.db.commit()
    assert applied["status"] == "applied"
    written = env.store.node_by_id("method-review01")
    expected = next_review_after(180)
    assert written["review_after"] == expected
    # 今天 2026-12-30 + 180 天在 2027-06-28 附近，确保下发了合法日期而非空串
    assert date.fromisoformat(written["review_after"]) == date.today() + timedelta(days=180)


# ---------------- 重消化：源变化生成 node_update 提案 ----------------


def test_digest_rerun_after_skill_change_proposes_principle_update(env, monkeypatch):
    pid, did, skill, svc = _setup_attached_digest(env, monkeypatch)
    actions_before = env.db.execute(
        select(LearningAction).where(LearningAction.action_type == "node_update")
    ).scalars().all()
    assert actions_before == []
    old_content = env.store.node_by_id(pid)["content"]

    # 技能原文改变 → 重消化输出新的原则表述
    path = skill["path"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "# 技能\n\n性能优化前先建立基线测量并记录指标，再改动实现并对比前后数据。"
            "这是更新后的技能正文，包含足够多的填充内容用于通过长度检查。\n"
        )
    model2 = _FakeDigestModel(
        _output(
            "先测基线再优化",
            "性能优化前必须先测量基线并记录对比指标，否则不能确认改动有效。",
            applicable="性能优化与调优",
            attach_to_principle_id=pid,
            steps_digest=["建立基线", "记录改动前后指标", "对比确认收益"],
            cautions="不要在未记录指标时直接优化。",
        )
    )
    report = svc.run(mode="changed", force=True, db=env.db, model=model2)
    env.db.commit()
    assert report["attached"] == 1
    assert report["principle_updates_proposed"] == 1
    item = report["items"][0]
    upd = item["principle_update"]
    assert upd["status"] == "proposed"
    assert upd["target_id"] == pid
    assert "content" in upd["changed_fields"]
    assert "title" in upd["changed_fields"]

    rows = env.db.execute(
        select(LearningAction).where(LearningAction.action_type == "node_update")
    ).scalars().all()
    assert len(rows) == 1
    action = rows[0]
    assert action.status == "proposed"
    assert action.trigger == "digest"
    assert action.target_id == pid
    payload = json.loads(action.payload_after)
    assert payload["_expected_block_hash"]
    assert "先测量基线" in payload["content"]
    assert payload["title"] == "先测基线再优化"
    # 用户未确认前，原则文件保持旧内容
    assert env.store.node_by_id(pid)["content"] == old_content
    assert env.store.node_by_id(did)["principle_id"] == pid

    # 应用提案 → 原则正文/标题更新，来源链接保留
    service = LearningService(env.settings, store=env.store)
    applied = service.apply_proposed_action(env.db, action)
    env.db.commit()
    assert applied["status"] == "applied"
    updated = env.store.node_by_id(pid)
    assert "先测量基线" in updated["content"]
    assert "步骤概要：" in updated["content"]
    assert "注意：" in updated["content"]
    assert updated["title"] == "先测基线再优化"
    assert updated["when_to_use"] == "性能优化与调优"
    assert did in updated["links"]["sources"]


def test_digest_rerun_same_content_hash_skips_principle_update(env, monkeypatch):
    pid, did, skill, svc = _setup_attached_digest(env, monkeypatch)
    # 技能原文未变，仅模型输出措辞变化（强制重消化）→ 不应提议更新原则
    model2 = _FakeDigestModel(
        _output(
            "完全不同的原则标题",
            "这是另一段完全不同的原则正文，但技能原文哈希并没有变化。",
            applicable="其他场景",
            attach_to_principle_id=pid,
        )
    )
    report = svc.run(mode="changed", force=True, db=env.db, model=model2)
    env.db.commit()
    assert report["principle_updates_proposed"] == 0
    assert "principle_update" not in report["items"][0]
    rows = env.db.execute(
        select(LearningAction).where(LearningAction.action_type == "node_update")
    ).scalars().all()
    assert rows == []


def test_repeated_skill_change_reuses_proposed_principle_update(env, monkeypatch):
    pid, did, skill, svc = _setup_attached_digest(env, monkeypatch)
    path = skill["path"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "# 技能\n\n性能优化前先建立基线测量并记录指标，再改动实现并对比前后数据。"
            "这是第一次更新后的技能正文，包含足够多的填充内容用于通过长度检查。\n"
        )
    model2 = _FakeDigestModel(
        _output(
            "先测基线再优化",
            "性能优化前必须先测量基线并记录对比指标。",
            applicable="性能优化",
            attach_to_principle_id=pid,
        )
    )
    report2 = svc.run(mode="changed", force=True, db=env.db, model=model2)
    env.db.commit()
    assert report2["principle_updates_proposed"] == 1
    first_id = report2["items"][0]["principle_update"]["action_id"]

    # 再次修改技能原文并重消化 → 复用同一条待确认动作并刷新 payload
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "# 技能\n\n性能优化先做基线测量，记录指标并灰度放量；这一版追加了灰度放量与回滚校验。"
            "这是第二次更新后的技能正文，包含足够多的填充内容用于通过长度检查。\n"
        )
    model3 = _FakeDigestModel(
        _output(
            "基线测量与灰度优化",
            "性能优化前先测量基线，改动后灰度放量并核对回滚数据。",
            applicable="性能优化与发布",
            attach_to_principle_id=pid,
        )
    )
    report3 = svc.run(mode="changed", force=True, db=env.db, model=model3)
    env.db.commit()
    assert report3["principle_updates_proposed"] == 0
    upd3 = report3["items"][0]["principle_update"]
    assert upd3["status"] == "reused"
    assert upd3["action_id"] == first_id
    rows = env.db.execute(
        select(LearningAction).where(LearningAction.action_type == "node_update")
    ).scalars().all()
    assert len(rows) == 1
    payload = json.loads(rows[0].payload_after)
    assert "灰度放量" in payload["content"]


def test_principle_update_proposal_conflicts_when_principle_changed(env, monkeypatch):
    pid, did, skill, svc = _setup_attached_digest(env, monkeypatch)
    path = skill["path"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "# 技能\n\n性能优化前先建立基线测量并记录指标，再改动实现并对比前后数据。"
            "这是更新后的技能正文，包含足够多的填充内容用于通过长度检查。\n"
        )
    model2 = _FakeDigestModel(
        _output(
            "先测基线再优化",
            "性能优化前必须先测量基线并记录对比指标。",
            applicable="性能优化",
            attach_to_principle_id=pid,
        )
    )
    report = svc.run(mode="changed", force=True, db=env.db, model=model2)
    env.db.commit()
    action = env.db.get(
        LearningAction, report["items"][0]["principle_update"]["action_id"]
    )
    # 提案生成后人工修改了原则 → apply 必须 409/冲突，不覆盖用户改动
    env.store.replace_node(pid, {"content": "人工修订后的原则正文。"})
    service = LearningService(env.settings, store=env.store)
    with pytest.raises(CognitionConflict):
        service.apply_proposed_action(env.db, action)
    assert env.db.get(LearningAction, action.id).status == "proposed"
    assert env.store.node_by_id(pid)["content"] == "人工修订后的原则正文。"

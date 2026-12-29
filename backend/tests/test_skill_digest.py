"""技能消化（C3/N4/N5）与自创技能写入/碰撞/撤销 测试。"""

from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.cognition import digest as digest_mod
from app.cognition.digest import SkillDigestOut, SkillDigestService
from app.cognition.schema import digest_node_id
from app.cognition.store import CognitionStore
from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import LearningAction
from app.learning.service import LearningService
from app.skills import agent_skills
from app.skills.agent_skills import SkillCollisionError, restore_agent_skill_backup, write_agent_skill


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
        learning_auto_save_memory=True,
        learning_auto_enable_skills=True,
        learning_auto_save_knowledge=False,
        learning_review_days=180,
        learning_preference_review_days=365,
        learning_skill_digest_enabled=False,
    )
    store = CognitionStore(tmp_path / "cognition")
    return SimpleNamespace(db=db, settings=settings, store=store, tmp_path=tmp_path, monkeypatch=monkeypatch)


def _skill_file(tmp_path, name, source="codex", text="# 技能\n\n这是一个足够长的技能正文，用于测试消化流程。不少于四十字。\n"):
    p = tmp_path / "skills" / source / name / "SKILL.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text + "额外内容" * 4, encoding="utf-8")
    return {
        "name": name,
        "path": str(p),
        "description": f"{name} 技能描述",
        "primary_source": source,
        "source": source,
        "sources": [source],
        "when_to_use": "需要时",
        "when_not_to_use": "",
        "excerpt": text,
    }


class _FakeDigestModel:
    def __init__(self, output):
        self.output = output
        self.calls = 0

    def with_structured_output(self, schema):
        outer = self

        class _S:
            def invoke(self, messages):
                outer.calls += 1
                return outer.output

        return _S()

    def invoke(self, messages):
        self.calls += 1
        return json.dumps(self.output)


def test_digest_external_skill_creates_digest_and_proposed_principle(env):
    monkeypatch = env.monkeypatch
    skill = _skill_file(env.tmp_path, "alpha", source="codex")
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill])
    output = {
        "title": "先测量原则",
        "summary": "外部技能强调先测量再优化",
        "scope": "global",
        "principle": "优化前先做基线测量。",
        "applicable_when": "性能优化",
        "not_applicable_when": "无基线数据时",
        "preconditions": "可重复基准",
        "steps_digest": ["建立基线", "小步优化", "复测"],
        "cautions": "勿只看单次样本",
        "conflicts": "",
        "attach_to_principle_id": None,
        "new_principle": True,
        "confidence": 0.82,
    }
    model = _FakeDigestModel(output)
    svc = SkillDigestService(env.settings, store=env.store, model=model)
    svc._enabled_names = lambda db=None: {"alpha"}
    report = svc.run(mode="changed", db=env.db, model=model)
    env.db.commit()
    assert report["candidates"] == 1
    assert report["written"] == 1
    assert report["new_principles"] == 0
    assert report["new_principles_proposed"] == 1
    did = digest_node_id("codex", "alpha")
    node = env.store.node_by_id(did)
    assert node is not None
    assert node["type"] == "skill_digest"
    assert node["provenance"] == "external"
    assert node["skill_name"] == "alpha"
    assert node["skill_sources"] == ["codex"]
    assert node["skill_content_hash"] == hashlib.sha256(
        open(skill["path"], "rb").read()
    ).hexdigest()
    assert node["principle_id"] is None
    # 外部-only 原则只记 proposed 动作（不写文件）
    actions = env.db.execute(
        select(LearningAction).where(LearningAction.trigger == "digest")
    ).scalars().all()
    assert actions
    proposed = [a for a in actions if a.status == "proposed" and a.action_type == "method_add"]
    assert len(proposed) == 1
    pid = proposed[0].target_id
    assert env.store.node_by_id(pid) is None
    # digest 写入审计（applied）
    digest_audit = [a for a in actions if a.status == "applied" and a.action_type == "digest_update"]
    assert digest_audit and json.loads(digest_audit[0].before_snapshot)["files"]
    # 第二次增量：哈希未变跳过
    model2 = _FakeDigestModel(output)
    svc2 = SkillDigestService(env.settings, store=env.store, model=model2)
    svc2._enabled_names = lambda db=None: {"alpha"}
    report2 = svc2.run(mode="changed", db=env.db, model=model2)
    env.db.commit()
    assert report2["skipped_unchanged"] == 1
    assert model2.calls == 0
    # 用户 apply 外部原则：落盘，digest 挂接；revert 撤销
    svc_service = LearningService(env.settings, store=env.store)
    action = env.db.get(LearningAction, proposed[0].id)
    applied = svc_service.apply_proposed_action(env.db, action)
    env.db.commit()
    assert applied["status"] == "applied"
    principle = env.store.node_by_id(pid)
    assert principle is not None and principle["provenance"] == "external"
    assert did in principle["links"]["sources"]
    assert env.store.node_by_id(did)["principle_id"] == pid
    svc_service.revert_action(env.db, action)
    env.db.commit()
    assert env.store.node_by_id(pid) is None
    assert env.store.node_by_id(did)["principle_id"] is None


def test_digest_attaches_to_existing_principle_and_modifies_hash_updates(env):
    monkeypatch = env.monkeypatch
    env.store.add_principle(
        {
            "id": "method-base0001",
            "title": "先测量",
            "content": "先测量再优化。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "性能",
        },
        [],
    )
    skill = _skill_file(env.tmp_path, "beta", source="hermes")
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill])
    output = {
        "title": "测量",
        "summary": "挂到已有原则",
        "scope": "global",
        "principle": "先测量再优化。",
        "applicable_when": "性能",
        "attach_to_principle_id": "method-base0001",
        "new_principle": False,
        "confidence": 0.9,
    }
    model = _FakeDigestModel(output)
    svc = SkillDigestService(env.settings, store=env.store, model=model)
    svc._enabled_names = lambda db=None: {"beta"}
    report = svc.run(mode="changed", db=env.db, model=model)
    env.db.commit()
    assert report["attached"] == 1
    did = digest_node_id("hermes", "beta")
    assert did in env.store.node_by_id("method-base0001")["links"]["sources"]
    assert env.store.node_by_id(did)["principle_id"] == "method-base0001"
    # 修改技能内容 → 哈希变化触发重新消化，digest_version+1
    p = skill["path"]
    open(p, "w", encoding="utf-8").write("# 技能\n\n修改后的技能正文，足够长足够长足够长足够长足够长足够长足够长足够长。\n")
    model2 = _FakeDigestModel(output)
    svc2 = SkillDigestService(env.settings, store=env.store, model=model2)
    svc2._enabled_names = lambda db=None: {"beta"}
    report2 = svc2.run(mode="changed", db=env.db, model=model2)
    env.db.commit()
    assert report2["written"] == 1
    node = env.store.node_by_id(did)
    assert int(node["digest_version"]) >= 2
    # 技能消失 → digest archived
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [])
    svc3 = SkillDigestService(env.settings, store=env.store, model=_FakeDigestModel(output))
    svc3._enabled_names = lambda db=None: set()
    report3 = svc3.run(mode="changed", db=env.db, model=_FakeDigestModel(output))
    env.db.commit()
    assert report3["archived"] >= 1
    assert env.store.node_by_id(did)["status"] == "archived"


def test_digest_agent_skill_self_enabled_active_principle(env):
    monkeypatch = env.monkeypatch
    skill = _skill_file(env.tmp_path, "my-skill", source="agent")
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill])
    output = {
        "title": "自创原则",
        "summary": "自创技能摘要",
        "principle": "自创技能可复用原则。",
        "applicable_when": "编码",
        "new_principle": True,
        "confidence": 0.86,
    }
    model = _FakeDigestModel(output)
    svc = SkillDigestService(env.settings, store=env.store, model=model)
    svc._enabled_names = lambda db=None: {"my-skill"}
    report = svc.run(mode="one", name="my-skill", db=env.db, model=model)
    env.db.commit()
    assert report["new_principles"] == 1
    did = digest_node_id("agent", "my-skill")
    node = env.store.node_by_id(did)
    assert node["provenance"] == "self"
    assert node["principle_id"]
    principle = env.store.node_by_id(node["principle_id"])
    assert principle is not None and principle["status"] == "active"
    assert principle["provenance"] == "self"
    # 自创技能未启用（self_skill_enabled False）→ 原则 proposed
    env.settings.learning_auto_save_memory = True
    skill2 = _skill_file(env.tmp_path, "draft-skill", source="agent")
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill2])
    model2 = _FakeDigestModel({**output, "title": "草稿原则"})
    svc2 = SkillDigestService(env.settings, store=env.store, model=model2)
    svc2._enabled_names = lambda db=None: set()
    report2 = svc2.run(mode="one", name="draft-skill", db=env.db, model=model2)
    env.db.commit()
    # B3（有意语义变更）：与已有 active 原则内容重复 → 去重转挂接，不再新增 proposed 动作
    assert report2["new_principles_proposed"] == 0
    assert report2["new_principles"] == 0
    assert report2["attached"] == 1
    assert report2["attach_converted"] == 1
    did2 = digest_node_id("agent", "draft-skill")
    node2 = env.store.node_by_id(did2)
    assert node2["principle_id"] == principle["id"]
    assert did2 in env.store.node_by_id(principle["id"])["links"]["sources"]
    # 内容不同的未启用自创技能仍生成 proposed 原则
    skill3 = _skill_file(env.tmp_path, "draft-skill-2", source="agent")
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill3])
    model3 = _FakeDigestModel(
        {
            **output,
            "title": "独立草稿原则",
            "principle": "发布前必须核对回滚脚本与监控告警。",
            "applicable_when": "上线",
        }
    )
    svc3 = SkillDigestService(env.settings, store=env.store, model=model3)
    svc3._enabled_names = lambda db=None: set()
    report3 = svc3.run(mode="one", name="draft-skill-2", db=env.db, model=model3)
    env.db.commit()
    assert report3["new_principles_proposed"] == 1
    assert report3["new_principles"] == 0


def test_digest_all_skips_system_and_low_confidence(env):
    monkeypatch = env.monkeypatch
    s1 = _skill_file(env.tmp_path, "okskill", source="claude")
    s2 = _skill_file(env.tmp_path, "bads", source="claude")
    s3 = {**_skill_file(env.tmp_path, "builtin", source="zhiwen"), "primary_source": "zhiwen"}
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [s1, s2, s3])
    # 模型对每个技能返回不同 confidence 由闭包实现
    class _SeqModel:
        def __init__(self):
            self.calls = 0

        def with_structured_output(self, schema):
            outer = self

            class _S:
                def invoke(self, messages):
                    outer.calls += 1
                    text = str(messages[-1].content)
                    if "bads" in text:
                        return {"title": "低置信", "summary": "x", "principle": "x", "confidence": 0.2}
                    return {"title": "好", "summary": "x", "principle": "好原则", "confidence": 0.8, "new_principle": False}

            return _S()

    model = _SeqModel()
    svc = SkillDigestService(env.settings, store=env.store, model=model)
    svc._enabled_names = lambda db=None: set()
    report = svc.run(mode="all", db=env.db, model=model)
    env.db.commit()
    assert report["candidates"] == 2  # zhiwen 跳过
    statuses = {i["name"]: i["status"] for i in report["items"]}
    assert statuses["okskill"] == "digested"
    assert statuses["bads"] == "skipped_low_confidence"
    assert model.calls == 2


def test_digest_model_fallback_and_ai_guard_usage():
    """依赖模型可注入；_digest_scope 归一化。"""
    from app.cognition.digest import _digest_scope

    assert _digest_scope("global", "") == "global"
    assert _digest_scope("task", "task:codereview something") == "task:codereview"
    assert _digest_scope("project", "x") == "global"


def test_digest_progress_retained_and_health_summary(env):
    monkeypatch = env.monkeypatch
    monkeypatch.setattr(digest_mod, "_CURRENT_JOB", None)
    skill = _skill_file(env.tmp_path, "gamma", source="codex")
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill])
    output = {
        "title": "先测量原则",
        "summary": "外部技能强调先测量再优化",
        "scope": "global",
        "principle": "优化前先做基线测量。",
        "applicable_when": "性能优化",
        "new_principle": True,
        "confidence": 0.82,
    }
    model = _FakeDigestModel(output)
    svc = SkillDigestService(env.settings, store=env.store, model=model)
    svc._enabled_names = lambda db=None: {"gamma"}
    progress = []
    report = svc.run(
        mode="changed",
        db=env.db,
        model=model,
        progress_cb=lambda done, total, item: progress.append(
            (done, total, item["status"], item["name"])
        ),
    )
    env.db.commit()
    assert report["written"] == 1
    assert progress == [(1, 1, "digested", "gamma")]
    # 完成后保留最近任务进度（不再被 finally 清成 None）
    job = digest_mod.current_job()
    assert job["status"] == "done"
    assert job["total"] == 1 and job["done"] == 1
    assert job["written"] == 1 and job["failed"] == 0
    assert digest_mod.is_running() is False
    listing = svc.list_digests(db=env.db)
    health = listing["health"]
    assert health["total"] == 1 and health["active"] == 1
    assert health["outdated"] == 0
    assert health["enabled_total"] == 1 and health["enabled_covered"] == 1
    assert health["enabled_missing"] == 0

    # 增量第二次：跳过未变也应推进 done / progress_cb
    monkeypatch.setattr(digest_mod, "_CURRENT_JOB", None)
    model2 = _FakeDigestModel(output)
    svc2 = SkillDigestService(env.settings, store=env.store, model=model2)
    svc2._enabled_names = lambda db=None: {"gamma"}
    progress.clear()
    report2 = svc2.run(
        mode="changed",
        db=env.db,
        model=model2,
        progress_cb=lambda done, total, item: progress.append(
            (done, total, item["status"], item["name"])
        ),
    )
    assert report2["skipped_unchanged"] == 1
    assert model2.calls == 0
    assert progress == [(1, 1, "unchanged", "gamma")]
    job2 = digest_mod.current_job()
    assert job2["status"] == "done" and job2["done"] == 1
    assert job2["skipped_unchanged"] == 1

    # 技能文件内容变化 → 健康显示需重新消化
    path = skill["path"]
    open(path, "w", encoding="utf-8").write(
        "# 技能\n\n修改后的技能正文，足够长足够长足够长足够长足够长足够长足够长。\n"
    )
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: [skill])
    listing2 = svc2.list_digests(db=env.db)
    assert listing2["health"]["outdated"] == 1
    assert listing2["items"][0]["hash_matches"] is False


# ---------------- write_agent_skill ----------------


def test_write_agent_skill_create_overwrite_backup_and_restore(env, monkeypatch):
    root = env.tmp_path / "agent_skills"
    monkeypatch.setattr(agent_skills.scan_mod, "AGENT_SKILLS_DIR", str(root))
    scanned = []
    monkeypatch.setattr(agent_skills.scan_mod, "scan_skills", lambda force=False: list(scanned))
    monkeypatch.setattr(
        "app.skills.usage.record_patch", lambda name, *a, **k: None
    )
    monkeypatch.setattr(
        "app.skills.prefs._get_cached_prefs",
        lambda: {"enabled": set(), "hidden": set()},
    )
    info = write_agent_skill(
        env.settings,
        name="My Skill",
        description="一句话描述",
        content="正文内容",
        category="coding",
    )
    assert info["name"] == "my-skill"
    assert info["overwritten"] is False
    assert os.path.exists(info["path"])
    text = open(info["path"], encoding="utf-8").read()
    assert "name: my-skill" in text and "正文内容" in text
    # 同名自创护理：overwrite 备份
    scanned.append(
        {"name": "my-skill", "primary_source": "agent", "source": "agent", "sources": ["agent"]}
    )
    info2 = write_agent_skill(
        env.settings,
        name="my-skill",
        description="更新",
        content="新正文",
        category="coding",
    )
    assert info2["overwritten"] is True
    assert info2["backup_path"] and os.path.isfile(info2["backup_path"])
    assert "新正文" in open(info2["path"], encoding="utf-8").read()
    # 撤销恢复旧正文
    restore_agent_skill_backup(info2)
    assert "正文内容" in open(info2["path"], encoding="utf-8").read()
    # 新建技能撤销 = 删除目录
    restore_agent_skill_backup(info)
    assert not os.path.exists(info["dir_path"])
    # 同名外部技能 → 碰撞拒绝，不碰外部文件
    scanned.append(
        {"name": "ext-skill", "primary_source": "codex", "source": "codex", "sources": ["codex"]}
    )
    with pytest.raises(SkillCollisionError):
        write_agent_skill(
            env.settings, name="ext-skill", description="d", content="c"
        )
    # 同名多来源含 agent + external → 仍拒绝
    scanned.append(
        {"name": "mixed", "primary_source": "agent", "source": "agent", "sources": ["agent", "codex"]}
    )
    with pytest.raises(SkillCollisionError):
        write_agent_skill(env.settings, name="mixed", description="d", content="c")
    # 校验
    with pytest.raises(ValueError):
        write_agent_skill(env.settings, name="a", description="d", content="c")
    with pytest.raises(ValueError):
        write_agent_skill(env.settings, name="valid-name", description="", content="c")
    with pytest.raises(ValueError):
        write_agent_skill(env.settings, name="valid-name", description="d", content="")

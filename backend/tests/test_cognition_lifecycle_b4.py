"""B4：digest 生命周期可观测（skill_disabled / proposed_principles / outdated / missing）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.cognition import digest as digest_mod
from app.cognition.digest import SkillDigestService
from app.cognition.store import CognitionStore
from app.db import get_db, models  # noqa: F401
from app.db.database import Base
from app.learning import repository as lrepo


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
        cognition_index_max_chars=12000,
        cognition_semantic_fallback=False,
        skills_enabled=True,
    )
    store = CognitionStore(tmp_path / "cognition")
    skills_holder = [_skill_file(tmp_path, "alpha", "codex"), _skill_file(tmp_path, "beta", "codex")]

    import app.skills as skills_pkg

    enabled_holder = {"enabled": {"alpha"}, "hidden": set()}
    monkeypatch.setattr(skills_pkg, "load_prefs", lambda db=None: enabled_holder)
    monkeypatch.setattr(skills_pkg, "scan_skills", lambda force=False: list(skills_holder))
    monkeypatch.setattr(digest_mod, "scan_skills", lambda force=False: list(skills_holder))
    return SimpleNamespace(
        db=db,
        settings=settings,
        store=store,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        skills=skills_holder,
        enabled=enabled_holder,
    )


def _skill_file(tmp_path, name, source="codex"):
    body = "# 技能\n\n这是一个足够长的技能正文，用于测试生命周期统计流程。不少于四十字并且有足够填充内容。\n"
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


class _NoNewPrincipleModel:
    def with_structured_output(self, schema):
        class _S:
            def invoke(self, messages):
                return {
                    "title": "技能标题",
                    "summary": "技能摘要",
                    "scope": "global",
                    "principle": "技能核心原则。",
                    "applicable_when": "测试场景",
                    "new_principle": False,
                    "confidence": 0.8,
                }

        return _S()


def test_list_digests_health_lifecycle_counts_and_details(env):
    model = _NoNewPrincipleModel()
    svc = SkillDigestService(env.settings, store=env.store, model=model)
    report = svc.run(mode="all", db=env.db, model=model)
    env.db.commit()
    assert report["written"] == 2

    listing = svc.list_digests(db=env.db)
    health = listing["health"]
    assert health["total"] == 2 and health["active"] == 2
    assert health["archived"] == 0 and health["outdated"] == 0
    assert health["skill_disabled"] == 1
    assert health["proposed_principles"] == 0
    assert health["enabled_total"] == 1
    assert health["enabled_covered"] == 1
    assert health["enabled_missing"] == 0
    items = {i["skill_name"]: i for i in listing["items"]}
    assert items["alpha"]["skill_enabled"] is True
    assert items["beta"]["skill_enabled"] is False

    # proposed 原则数：仅 trigger='digest' AND status='proposed'
    lrepo.insert_action(
        env.db, record_id=None, trigger="digest", action_type="method_add",
        status="proposed", target_id="method-p1", payload_after={},
    )
    lrepo.insert_action(
        env.db, record_id=None, trigger="digest", action_type="method_add",
        status="applied", target_id="method-p2", payload_after={},
    )
    lrepo.insert_action(
        env.db, record_id=None, trigger="learning", action_type="method_add",
        status="proposed", target_id="method-p3", payload_after={},
    )
    env.db.commit()
    assert svc.list_digests(db=env.db)["health"]["proposed_principles"] == 1

    # 启用技能正文变化 → outdated；启用但未消化的技能 → missing
    alpha = env.skills[0]
    Path(alpha["path"]).write_text(
        "# 技能\n\n修改后的技能正文，足够长足够长足够长足够长足够长足够长足够长。\n",
        encoding="utf-8",
    )
    gamma = _skill_file(env.tmp_path, "gamma", "codex")
    env.skills.append(gamma)
    env.enabled["enabled"] = {"alpha", "gamma"}
    life = svc.lifecycle_summary(db=env.db)
    assert life["outdated"] == 1 and life["outdated_names"] == ["alpha"]
    assert life["disabled_names"] == ["beta"]
    assert life["missing_names"] == ["gamma"]
    assert life["enabled_total"] == 2 and life["enabled_covered"] == 1
    assert life["enabled_missing"] == 1
    assert life["proposed_principles"] == 1


def test_cognition_overview_reports_lifecycle_counts(env):
    model = _NoNewPrincipleModel()
    svc = SkillDigestService(env.settings, store=env.store, model=model)
    svc.run(mode="all", db=env.db, model=model)
    lrepo.insert_action(
        env.db, record_id=None, trigger="digest", action_type="method_add",
        status="proposed", target_id="method-p1",
        payload_after={"node": {"title": "原则"}, "sources": ["digest-x"]},
    )
    env.db.commit()

    from app.api import cognition as cognition_api

    app = FastAPI()
    app.include_router(cognition_api.router)
    app.dependency_overrides[get_db] = lambda: env.db
    env.monkeypatch.setattr(cognition_api, "_settings", lambda: env.settings)
    client = TestClient(app)
    ov = client.get("/cognition/overview").json()
    d = ov["digests"]
    assert d["total"] == 2
    assert d["listed"] == 2
    assert d["skill_disabled"] == 1
    assert d["proposed_principles"] == 1
    assert d["enabled_skills"] == 1

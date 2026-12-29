"""B3：学习动作列表 / 批量 apply / 批量 reject API 测试（逐条隔离错误）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.cognition.store import CognitionStore
from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import LearningAction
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
        project_memory_file=str(tmp_path / "AGENTS.md"),
        cognition_enabled=True,
        learning_enabled=True,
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


def _api_client(env):
    from app.api import learning as learning_api
    from app.db import get_db

    app = FastAPI()
    app.include_router(learning_api.router)
    app.dependency_overrides[get_db] = lambda: env.db
    env.monkeypatch.setattr(learning_api, "_settings", lambda: env.settings)
    return TestClient(app)


def _node(node_id, title="原则标题", content="先测量再优化。", scope="global", confidence=0.8):
    return {
        "id": node_id,
        "type": "method",
        "title": title,
        "content": content,
        "scope": scope,
        "status": "active",
        "confidence": confidence,
        "provenance": "external",
        "origin": "codex",
        "level": "principle",
        "context": "测试",
        "when_to_use": "测试",
        "links": {"sources": []},
    }


def _insert_method_add(env, node_id, *, title="原则标题", scope="global", confidence=0.8,
                       status="proposed", trigger="digest", digest_id="digest-00000001"):
    node = _node(node_id, title=title, scope=scope, confidence=confidence)
    action_id = lrepo.insert_action(
        env.db,
        record_id=None,
        trigger=trigger,
        action_type="method_add",
        status=status,
        target_id=node_id,
        payload_after={"node": node, "sources": [digest_id]},
        reason="测试动作",
    )
    env.db.commit()
    return action_id


def test_list_learning_actions_filters_pagination_and_fields(env):
    client = _api_client(env)
    a1 = _insert_method_add(
        env, "method-good0001", title="原则甲", scope="global", confidence=0.82,
        digest_id="digest-aaaa0001",
    )
    a2 = _insert_method_add(
        env, "method-good0002", title="原则乙", scope="task:ops", confidence=0.71,
        digest_id="digest-bbbb0002",
    )
    a3 = lrepo.insert_action(
        env.db,
        record_id=None,
        trigger="learning",
        action_type="node_add",
        status="applied",
        target_id="fact-00000001",
        payload_after={"title": "学习事实"},
        reason="复盘",
    )
    env.db.commit()

    res = client.get(
        "/learning/actions", params={"status": "proposed", "trigger": "digest", "limit": 1, "offset": 0}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 2
    assert body["limit"] == 1 and body["offset"] == 0
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["id"] == a1
    assert item["action_type"] == "method_add"
    assert item["status"] == "proposed"
    assert item["trigger"] == "digest"
    assert item["title"] == "原则甲"
    assert item["scope"] == "global"
    assert item["confidence"] == 0.82
    assert item["source_digest"] == "digest-aaaa0001"
    assert item["sources"] == ["digest-aaaa0001"]
    assert item["created_at"]

    page2 = client.get(
        "/learning/actions", params={"status": "proposed", "trigger": "digest", "limit": 1, "offset": 1}
    ).json()
    assert [i["id"] for i in page2["items"]] == [a2]
    assert page2["items"][0]["title"] == "原则乙"
    assert page2["items"][0]["scope"] == "task:ops"

    by_type = client.get(
        "/learning/actions", params={"action_type": "node_add"}
    ).json()
    assert by_type["total"] == 1
    assert by_type["items"][0]["id"] == a3
    assert by_type["items"][0]["status"] == "applied"

    all_items = client.get("/learning/actions", params={"limit": 50}).json()
    assert all_items["total"] == 3
    assert [i["id"] for i in all_items["items"]] == [a1, a2, a3]


def test_bulk_apply_isolates_per_item_errors(env):
    client = _api_client(env)
    bad = lrepo.insert_action(
        env.db,
        record_id=None,
        trigger="digest",
        action_type="bogus_action",
        status="proposed",
        target_id="x",
        payload_after={},
    )
    env.db.commit()
    good = _insert_method_add(env, "method-good0001", title="好原则")
    res = client.post(
        "/learning/actions/bulk-apply",
        json={"ids": [bad, good, 99999, good]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 3
    assert body["applied"] == 1
    assert body["failed"] == 2
    results = {r["id"]: r for r in body["results"]}
    assert results[bad]["ok"] is False
    assert results[bad]["status"] == "proposed"
    assert "未知动作类型" in results[bad]["error"]
    assert results[good]["ok"] is True
    assert results[good]["status"] == "applied"
    assert results[good]["target_id"] == "method-good0001"
    assert results[99999]["ok"] is False
    assert results[99999]["status"] is None
    assert "不存在" in results[99999]["error"]
    # 有效动作已落盘为原则；失败动作仍可重试
    principle = env.store.node_by_id("method-good0001")
    assert principle is not None and principle["type"] == "method"
    assert env.db.get(LearningAction, good).status == "applied"
    assert env.db.get(LearningAction, bad).status == "proposed"


def test_bulk_reject_only_cancels_proposed_and_isolates_errors(env):
    client = _api_client(env)
    p1 = _insert_method_add(env, "method-good0001", title="原则甲")
    p2 = _insert_method_add(env, "method-good0002", title="原则乙")
    applied = lrepo.insert_action(
        env.db,
        record_id=None,
        trigger="digest",
        action_type="node_add",
        status="applied",
        target_id="fact-00000001",
        payload_after={"title": "已落地"},
    )
    env.db.commit()
    res = client.post(
        "/learning/actions/bulk-reject",
        json={"ids": [p1, applied, 99999, p2]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 4
    assert body["rejected"] == 2
    assert body["failed"] == 2
    results = {r["id"]: r for r in body["results"]}
    assert results[p1]["ok"] is True and results[p1]["status"] == "cancelled"
    assert results[p2]["ok"] is True and results[p2]["status"] == "cancelled"
    assert results[applied]["ok"] is False
    assert results[applied]["status"] == "applied"
    assert "不可拒绝" in results[applied]["error"]
    assert results[99999]["ok"] is False
    assert "不存在" in results[99999]["error"]
    # 已拒绝为 cancelled；applied 动作未被误撤销
    assert env.db.get(LearningAction, p1).status == "cancelled"
    assert env.db.get(LearningAction, p2).status == "cancelled"
    assert env.db.get(LearningAction, applied).status == "applied"
    # 拒绝不写认知库文件
    assert env.store.node_by_id("method-good0001") is None

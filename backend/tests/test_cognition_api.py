"""认知库 API（节点 CRUD/确认/索引预览/总览/技能消化触发）测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.cognition import digest as digest_mod
from app.cognition.store import CognitionStore
from app.db import models  # noqa: F401
from app.db import get_db
from app.db.database import Base
from app.db.models import LearningAction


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
        cognition_enabled=True,
        learning_enabled=True,
        learning_auto_save_memory=True,
        learning_auto_save_knowledge=False,
        learning_auto_enable_skills=True,
        cognition_index_max_chars=12000,
        cognition_semantic_fallback=False,
        learning_review_days=180,
        learning_preference_review_days=365,
        skills_enabled=True,
    )
    import app.api.cognition as cognition_api
    import app.api.learning as learning_api
    import app.cognition.digest as digest_module
    import app.skills as skills_pkg

    monkeypatch.setattr(cognition_api, "_settings", lambda: settings)
    monkeypatch.setattr(learning_api, "_settings", lambda: settings)
    monkeypatch.setattr(skills_pkg, "load_prefs", lambda db=None: {"enabled": set(), "hidden": set()})
    monkeypatch.setattr(skills_pkg, "scan_skills", lambda force=False: [])
    monkeypatch.setattr(digest_module, "scan_skills", lambda force=False: [])
    app = FastAPI()
    app.include_router(cognition_api.router)
    app.include_router(learning_api.router)
    app.dependency_overrides[get_db] = lambda: db
    store = CognitionStore(tmp_path / "cognition")
    return SimpleNamespace(
        client=TestClient(app), db=db, settings=settings, store=store, tmp_path=tmp_path,
        monkeypatch=monkeypatch, api=cognition_api,
    )


def test_cognition_node_crud_patch_confirm_and_audit(env):
    c = env.client
    payload = {
        "type": "fact",
        "title": "端口事实",
        "content": "前端开发服务器端口 5173。",
        "scope": "global",
        "context": "本地开发",
        "when_to_use": "配置前端代理时",
    }
    bad = c.post("/cognition/nodes", json={"type": "fact", "title": "x"})
    assert bad.status_code == 400
    created = c.post("/cognition/nodes", json=payload)
    assert created.status_code == 200, created.text
    body = created.json()
    nid = body["node"]["id"]
    assert body["node"]["origin"] == "manual"
    assert body["node"]["confidence"] == 1.0
    assert body["node"]["status"] == "active"
    assert body["action_id"]
    # 列表 + 过滤 + 搜索
    lst = c.get("/cognition/nodes", params={"type": "fact"}).json()
    assert any(n["id"] == nid for n in lst["items"])
    assert c.get("/cognition/nodes", params={"q": "不存在的词"}).json()["items"] == []
    # 详情：含 version/file/content 与审计沿革
    detail = c.get(f"/cognition/nodes/{nid}").json()
    assert detail["id"] == nid
    assert detail["content"].startswith("前端开发")
    assert detail["version"]
    assert detail["file"] == "user/facts.md"
    assert any(a["action_type"] == "node_add" for a in detail["actions"])
    assert c.get("/cognition/nodes/nope-00000000").status_code == 404
    # PATCH 版本不符 409
    stale = c.patch(f"/cognition/nodes/{nid}", json={"content": "新内容", "version": "bad"})
    assert stale.status_code == 409
    # PATCH 成功：刷新 verified/confidence/review_after，并写撤销快照
    patched = c.patch(
        f"/cognition/nodes/{nid}",
        json={"content": "前端端口是 5173。", "title": "端口", "version": detail["version"]},
    )
    assert patched.status_code == 200, patched.text
    node2 = patched.json()["node"]
    assert node2["content"] == "前端端口是 5173。"
    assert node2["confidence"] == 1.0
    assert node2["verified"]
    assert node2["review_after"]
    assert patched.json()["version"] != detail["version"]
    # 手动修改的 action 可以 revert 回旧内容
    action_id = patched.json()["action_id"]
    rev = c.post(f"/learning/actions/{action_id}/revert")
    assert rev.status_code == 200, rev.text
    reverted = c.get(f"/cognition/nodes/{nid}").json()
    assert reverted["content"].startswith("前端开发")
    # 手动置 stale 后 confirm 恢复 active + verified_in
    cur = c.get(f"/cognition/nodes/{nid}").json()
    env.db.query(LearningAction).filter(LearningAction.target_id == nid).all()
    # 直接改文件状态模拟 stale
    env.store.replace_node(nid, {"status": "stale"})
    assert c.get(f"/cognition/nodes/{nid}").json()["status"] == "stale"
    conf = c.post(
        f"/cognition/nodes/{nid}/confirm",
        json={"validated_in_current_scope": True},
    )
    assert conf.status_code == 200, conf.text
    node3 = conf.json()["node"]
    assert node3["status"] == "active"
    assert node3["verified_in"] and node3["verified_in"][0]["scope"] == "global"
    # 归档状态不可确认
    env.store.replace_node(nid, {"status": "archived"})
    assert c.post(f"/cognition/nodes/{nid}/confirm").status_code == 409


def test_cognition_confirm_registers_project_and_clears_stale_reason(env):
    c = env.client
    proj = env.tmp_path / "myproj"
    proj.mkdir()
    created = c.post(
        "/cognition/nodes",
        json={
            "type": "fact",
            "title": "项目事实",
            "content": "内容",
            "scope": "global",
            "context": "项目开发",
        },
    )
    assert created.status_code == 200, created.text
    nid = created.json()["node"]["id"]
    env.store.replace_node(nid, {"status": "stale", "stale_reason": "review_due"})
    conf = c.post(
        f"/cognition/nodes/{nid}/confirm",
        json={"validated_in_current_scope": True, "project_dir": str(proj)},
    )
    assert conf.status_code == 200, conf.text
    node = conf.json()["node"]
    assert node["status"] == "active" and node.get("stale_reason", "") == ""
    mapping = env.store.load_projects()
    assert mapping, "确认时应登记项目映射"
    scope = node["verified_in"][-1]["scope"]
    assert scope.startswith("project:")
    assert scope in {f"project:{v}" for v in mapping.values()}


def test_cognition_index_overview_and_rebuild(env):
    c = env.client
    c.post(
        "/cognition/nodes",
        json={
            "type": "preference",
            "title": "回答风格",
            "content": "先给结论。",
            "scope": "global",
            "context": "所有问答",
        },
    )
    idx = c.get("/cognition/index").json()
    assert "认知索引" in idx["root_text"]
    assert "回答风格" in idx["root_text"]
    assert idx["root_chars"] > 0
    assert idx["budget"] >= 2000
    assert isinstance(idx["methods_text"], str)
    assert idx["version"]
    assert idx["fragments_source"] == "current"
    ov = c.get("/cognition/overview").json()
    assert ov["total"] >= 1
    assert "by_type" in ov and "errors" in ov
    assert "index" in ov and "digests" in ov and "backups" in ov
    assert ov["enabled"] is True
    assert isinstance(ov["digests"], dict)
    assert {"total", "listed", "hash_matches", "enabled_skills"} <= set(ov["digests"].keys())
    assert "digests" not in ov["digests"] and "items" not in ov["digests"]
    rb = c.post("/cognition/rebuild-index")
    assert rb.status_code == 200 and rb.json().get("ok") is True
    # 人工破坏 normative 文件 → overview 报告解析错误但不崩溃
    bad_file = env.store.root / "user" / "broken.md"
    bad_file.write_text("## fact-broken01 · 缺正文", encoding="utf-8")
    ov2 = c.get("/cognition/overview").json()
    assert ov2["errors"]


def test_cognition_digest_trigger_conflict_and_digests_listing(env):
    c = env.client
    # 运行中 → 409
    env.monkeypatch.setattr(digest_mod, "is_running", lambda: True)
    busy = c.post("/cognition/skills/digest", json={"mode": "changed"})
    assert busy.status_code == 409
    # one 缺 name → 400
    env.monkeypatch.setattr(digest_mod, "is_running", lambda: False)
    assert c.post("/cognition/skills/digest", json={"mode": "one"}).status_code == 400
    # 触发后台：替换线程函数避免真的调模型/DB
    calls = []
    env.monkeypatch.setattr(env.api, "_digest_thread", lambda settings, **kwargs: calls.append(kwargs))
    started = c.post("/cognition/skills/digest", json={"mode": "all", "limit": 5})
    assert started.status_code == 200
    assert started.json()["started"] is True
    assert calls and calls[0]["mode"] == "all" and calls[0]["limit"] == 5
    # digests 列表（空库）
    listing = c.get("/cognition/skills/digests").json()
    assert listing["items"] == []
    assert "running" in listing
    assert "job" in listing and "health" in listing
    assert listing["health"]["total"] == 0

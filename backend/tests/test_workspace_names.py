"""工作区正式名称：存储 / 校验 / 列表 / 会话搜索 / API。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.workspace import router as workspace_router
from app.db import models  # noqa: F401 - 注册全部表
from app.db import get_db, repository as repo
from app.db.database import Base
from app.workspace_names import (
    MAX_NAME_LEN,
    default_workspace_name,
    load_names_map,
    resolved_workspace_name,
    save_workspace_name,
    workspace_entries,
)


def _session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _client(db) -> TestClient:
    app = FastAPI()
    app.include_router(workspace_router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_default_name_and_save_roundtrip(tmp_path):
    assert default_workspace_name("") == "默认工作区"
    assert default_workspace_name(r"D:\proj\rag_demo\\") == "rag_demo"
    assert default_workspace_name("/home/me/demo/") == "demo"

    db = _session()
    ws = tmp_path / "rag_demo"
    ws.mkdir()
    info = save_workspace_name(db, str(ws), "  我的   知识库  ")
    assert info["custom"] is True
    assert info["name"] == "我的 知识库"
    assert info["default_name"] == "rag_demo"
    assert resolved_workspace_name(str(ws), load_names_map(db)) == "我的 知识库"

    # 留空 = 清除自定义，恢复文件夹名
    cleared = save_workspace_name(db, str(ws), "")
    assert cleared["custom"] is False
    assert cleared["name"] == "rag_demo"
    assert resolved_workspace_name(str(ws), load_names_map(db)) == "rag_demo"


def test_name_validation_and_truncation(tmp_path):
    db = _session()
    ws = tmp_path / "p"
    ws.mkdir()
    try:
        save_workspace_name(db, "", "x")
        raise AssertionError("空路径应报错")
    except ValueError:
        pass
    try:
        save_workspace_name(db, "a\nb", "x")
        raise AssertionError("控制字符路径应报错")
    except ValueError:
        pass
    long_name = "长" * (MAX_NAME_LEN + 20)
    info = save_workspace_name(db, str(ws), long_name)
    assert len(info["name"]) == MAX_NAME_LEN


def test_workspace_entries_merge_and_count(tmp_path):
    db = _session()
    ws = tmp_path / "rag_demo"
    ws.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    repo.create_conversation(db, title="会话一", project_dir=str(ws))
    repo.create_conversation(db, title="会话二", project_dir=str(ws))
    repo.create_conversation(db, title="会话三", project_dir=str(other))
    save_workspace_name(db, str(ws), "知识库工程")

    items = workspace_entries(db)
    by_key = {item["key"]: item for item in items}
    from app.workspace_names import _safe_key

    ws_item = by_key[_safe_key(str(ws))]
    assert ws_item["name"] == "知识库工程"
    assert ws_item["custom"] is True
    assert ws_item["conversation_count"] == 2
    assert ws_item["path"] == str(ws)
    other_item = by_key[_safe_key(str(other))]
    assert other_item["name"] == "other"
    assert other_item["custom"] is False


def test_conversation_search_matches_custom_workspace_name(tmp_path):
    db = _session()
    ws = tmp_path / "rag_demo"
    ws.mkdir()
    repo.create_conversation(db, title="普通会话", project_dir=str(ws))
    save_workspace_name(db, str(ws), "知识库工程")
    hits = repo.search_conversations(db, "知识库工程")
    assert [item["title"] for item in hits] == ["普通会话"]
    # 默认目录名仍然可搜
    hits2 = repo.search_conversations(db, "rag_demo")
    assert [item["title"] for item in hits2] == ["普通会话"]


def test_workspace_name_api(tmp_path):
    db = _session()
    ws = tmp_path / "rag_demo"
    ws.mkdir()
    repo.create_conversation(db, title="API 会话", project_dir=str(ws))
    client = _client(db)

    listed = client.get("/workspace/list")
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert any(item["path"] == str(ws) and item["name"] == "rag_demo" for item in items)

    saved = client.put("/workspace/name", json={"path": str(ws), "name": "项目正式名"})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["ok"] is True and body["name"] == "项目正式名" and body["custom"] is True

    listed2 = client.get("/workspace/list").json()["items"]
    assert any(item["name"] == "项目正式名" for item in listed2)

    cleared = client.put("/workspace/name", json={"path": str(ws), "name": ""})
    assert cleared.status_code == 200
    assert cleared.json()["custom"] is False
    assert cleared.json()["name"] == "rag_demo"

    bad = client.put("/workspace/name", json={"path": "", "name": "x"}, headers={})
    assert bad.status_code in (400, 422)


def test_workspace_entries_include_trust_flags(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.permission import trust

    monkeypatch.setattr(trust, "_cache", {})
    monkeypatch.setattr(trust, "_load_from_db", lambda: {})
    settings = SimpleNamespace(
        data_dir=str(tmp_path / "data"), meta_dir=str(tmp_path / "meta")
    )
    db = _session()
    ws = tmp_path / "proj"
    ws.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    repo.create_conversation(db, title="已信任", project_dir=str(ws))
    repo.create_conversation(db, title="未信任", project_dir=str(other))
    trust.trust_workspace(None, settings, str(ws))
    entries = {item["path"]: item for item in workspace_entries(db, settings)}
    assert entries[str(ws)]["trusted"] is True
    assert entries[str(other)]["trusted"] is False
    assert entries[str(ws)]["is_default"] is False

"""批量维护文档分类/标签：语义（增删/替换/跳过）与校验（SQLite 内存库）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_service
from app.api.documents import router
from app.db import get_db, get_db_optional
from app.db import models  # noqa: F401 - 注册全部表
from app.db.database import Base


class _FakeRag:
    def list_documents(self):
        return [
            {"name": "a.pdf", "relative_path": "a.pdf", "size": 1, "modified": ""},
            {"name": "b.md", "relative_path": "sub/b.md", "size": 1, "modified": ""},
        ]


@pytest.fixture()
def env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_service] = lambda: _FakeRag()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_db_optional] = lambda: db
    return SimpleNamespace(client=TestClient(app), db=db)


def test_batch_sets_category_and_adds_tags(env):
    response = env.client.put(
        "/documents/meta/batch",
        json={
            "relative_paths": ["a.pdf", "sub/b.md"],
            "category": "国考资源",
            "add_tags": ["讲义", "行测"],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["updated"] == 2
    assert body["skipped"] == []
    assert body["metas"]["a.pdf"]["category"] == "国考资源"
    assert body["metas"]["a.pdf"]["tags"] == "讲义, 行测"
    assert body["metas"]["sub/b.md"]["tags"] == "讲义, 行测"


def test_batch_remove_then_add_merges_tags(env):
    env.client.put(
        "/documents/meta/batch",
        json={"relative_paths": ["a.pdf"], "add_tags": ["旧名", "保留"]},
    )
    response = env.client.put(
        "/documents/meta/batch",
        json={"relative_paths": ["a.pdf"], "remove_tags": ["旧名"], "add_tags": ["新名"]},
    )
    assert response.status_code == 200
    assert response.json()["metas"]["a.pdf"]["tags"] == "保留, 新名"


def test_batch_replace_tags_and_clear_category(env):
    env.client.put(
        "/documents/meta/batch",
        json={"relative_paths": ["a.pdf"], "category": "旧分类", "add_tags": ["x", "y"]},
    )
    response = env.client.put(
        "/documents/meta/batch",
        json={"relative_paths": ["a.pdf"], "category": "", "replace_tags": ["z"]},
    )
    assert response.status_code == 200
    meta = response.json()["metas"]["a.pdf"]
    assert meta["category"] == ""
    assert meta["tags"] == "z"


def test_batch_skips_unknown_paths(env):
    response = env.client.put(
        "/documents/meta/batch",
        json={"relative_paths": ["a.pdf", "missing.md"], "add_tags": ["t"]},
    )
    assert response.status_code == 200
    assert response.json()["updated"] == 1
    assert response.json()["skipped"] == ["missing.md"]


def test_batch_requires_an_actual_change(env):
    response = env.client.put(
        "/documents/meta/batch", json={"relative_paths": ["a.pdf"]}
    )
    assert response.status_code == 400


def test_batch_rejects_all_missing(env):
    response = env.client.put(
        "/documents/meta/batch",
        json={"relative_paths": ["missing.md"], "add_tags": ["t"]},
    )
    assert response.status_code == 404


def test_batch_rejects_overlong_tag_without_partial_write(env):
    response = env.client.put(
        "/documents/meta/batch",
        json={"relative_paths": ["a.pdf"], "add_tags": ["x" * 60]},
    )
    assert response.status_code == 400
    metas = env.client.get("/documents/meta").json()
    assert "a.pdf" not in metas

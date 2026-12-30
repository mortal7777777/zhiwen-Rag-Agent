"""旧长期记忆接口已下线（C4）：/api/memories/* 统一返回 410 指引。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.memories import router


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_old_memories_routes_return_410(client):
    for method, path, kwargs in (
        ("get", "/memories", {}),
        ("get", "/memories", {"params": {"status": "all"}}),
        ("get", "/memories/export", {}),
        ("post", "/memories", {"json": {"content": "x", "category": "other"}}),
        ("post", "/memories/export", {}),
        ("post", "/memories/consolidate", {}),
        ("patch", "/memories/1", {"json": {"content": "x"}}),
        ("patch", "/memories/batch", {"json": {"items": [], "delete_ids": []}}),
        ("delete", "/memories/1", {}),
        ("get", "/memories/index/preview", {}),
    ):
        resp = getattr(client, method)(path, **kwargs)
        assert resp.status_code == 410, (method, path, resp.status_code)
        detail = resp.json()["detail"]
        assert "/api/cognition" in detail and "migrate_memories_to_cognition.py" in detail

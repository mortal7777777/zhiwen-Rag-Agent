"""只读检索的范围参数：paths 透传到 retrieve_locked，未知路径过滤/拒绝。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_service
from app.api.documents import router


class _FakeRag:
    def __init__(self):
        self.calls: list[list[str] | None] = []

    def list_documents(self):
        return [
            {"name": "a.md", "relative_path": "a.md", "size": 1, "modified": ""},
            {"name": "b.md", "relative_path": "b.md", "size": 1, "modified": ""},
        ]

    def retrieve_locked(self, question, scope_paths=None):
        self.calls.append(scope_paths)
        return []


@pytest.fixture()
def env():
    service = _FakeRag()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_service] = lambda: service
    return SimpleNamespace(client=TestClient(app), service=service)


def test_search_without_body_searches_all(env):
    response = env.client.post("/index/search", params={"question": "RAG"})
    assert response.status_code == 200
    assert env.service.calls[-1] is None
    assert response.json()["scope"]["count"] == 0


def test_search_with_scope_passes_valid_paths(env):
    response = env.client.post(
        "/index/search",
        params={"question": "RAG"},
        json={"paths": ["a.md", "missing.md", "a.md"]},
    )
    assert response.status_code == 200
    assert env.service.calls[-1] == ["a.md"]
    assert response.json()["scope"] == {"count": 1, "paths": ["a.md"]}


def test_search_with_all_invalid_paths_rejected(env):
    response = env.client.post(
        "/index/search",
        params={"question": "RAG"},
        json={"paths": ["missing.md"]},
    )
    assert response.status_code == 400
    assert env.service.calls == []

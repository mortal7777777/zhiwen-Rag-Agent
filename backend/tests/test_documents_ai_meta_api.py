"""AI 元数据 API：列表合并、regenerate/backfill/status、分类建议采纳/忽略。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_service
from app.api.documents import router
from app.db import get_db, get_db_optional, repository as repo


class _FakeRag:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.state = {
            "running": False,
            "reason": None,
            "started_at": None,
            "finished_at": None,
            "total": 2,
            "done": 1,
            "failed": 0,
            "current": "",
            "error": None,
        }

    def list_documents(self):
        return [
            {
                "name": "a.pdf",
                "relative_path": "a.pdf",
                "size": 1,
                "modified": "2026-12-01T00:00:00",
            }
        ]

    def start_ai_meta_backfill(self, paths=None, **kwargs):
        self.calls.append((paths, kwargs))
        return {"started": True, "queued": 1, **self.state}

    def ai_meta_state(self):
        return dict(self.state)


@pytest.fixture()
def env(monkeypatch):
    service = _FakeRag()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_service] = lambda: service
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_db_optional] = lambda: object()

    meta = {
        "a.pdf": {
            "category": "国考资源",
            "tags": "讲义",
            "notes": "",
            "description": "判断推理讲义。",
            "auto_tags": "国考,判断推理",
            "ai_category": "新分类建议",
            "ai_status": "ok",
            "ai_error": "",
            "ai_model": "fake-model",
            "ai_updated_at": "2026-12-09T10:00:00",
        }
    }
    saved = {}
    monkeypatch.setattr(repo, "list_document_meta", lambda db: dict(meta))
    monkeypatch.setattr(
        repo,
        "upsert_document_meta",
        lambda db, path, **kwargs: saved.update({"path": path, **kwargs}),
    )
    monkeypatch.setattr(repo, "adopt_ai_category", lambda db, path: "新分类建议")
    monkeypatch.setattr(repo, "ignore_ai_category", lambda db, path: True)
    return SimpleNamespace(
        client=TestClient(app), service=service, saved=saved, meta=meta
    )


def test_list_documents_merges_ai_fields(env):
    response = env.client.get("/documents")
    assert response.status_code == 200
    doc = response.json()[0]
    assert doc["description"] == "判断推理讲义。"
    assert doc["auto_tags"] == "国考,判断推理"
    assert doc["ai_category"] == "新分类建议"
    assert doc["ai_status"] == "ok"


def test_save_meta_passes_description(env):
    response = env.client.put(
        "/documents/meta",
        json={
            "relative_path": "a.pdf",
            "category": "国考资源",
            "tags": "讲义",
            "description": "人工改写的简介",
        },
    )
    assert response.status_code == 200
    assert env.saved["description"] == "人工改写的简介"


def test_backfill_defaults_only_missing(env):
    response = env.client.post("/documents/ai-meta/backfill", json={})
    assert response.status_code == 200
    paths, kwargs = env.service.calls[0]
    assert paths is None
    assert kwargs["only_missing"] is True
    assert kwargs["reason"] == "backfill"


def test_regenerate_validates_document(env):
    ok = env.client.post(
        "/documents/ai-meta/regenerate", json={"relative_path": "a.pdf"}
    )
    assert ok.status_code == 200
    paths, kwargs = env.service.calls[0]
    assert paths == ["a.pdf"]
    assert kwargs["only_missing"] is False
    assert kwargs["reason"] == "regenerate"

    missing = env.client.post(
        "/documents/ai-meta/regenerate", json={"relative_path": "nope.pdf"}
    )
    assert missing.status_code == 404


def test_ai_meta_status(env):
    response = env.client.get("/documents/ai-meta/status")
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert response.json()["done"] == 1


def test_adopt_and_ignore_ai_category(env):
    adopted = env.client.post(
        "/documents/meta/adopt-ai-category", json={"relative_path": "a.pdf"}
    )
    assert adopted.status_code == 200
    assert adopted.json()["category"] == "新分类建议"

    ignored = env.client.post(
        "/documents/meta/ignore-ai-category", json={"relative_path": "a.pdf"}
    )
    assert ignored.status_code == 200
    assert ignored.json()["ignored"] is True

"""运行自检聚合：依赖/索引/OCR/模型/供应商/磁盘/认证（全部打桩，无网络）。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import doctor as doctor_mod
from app.api import ops as ops_mod
from app.api.deps import get_service


class _Paddle:
    base_url = "http://127.0.0.1:8090"
    device = "cpu"
    last_error = ""

    def available(self) -> bool:
        return True


class _Service:
    def __init__(self) -> None:
        self.paddle_ocr = _Paddle()

    def index_status(self) -> dict:
        return {"physical_index": "zhiwen_kb_current_v4", "doc_count": 62544, "error": None}

    def index_health(self) -> dict:
        return {
            "rebuild_required": False,
            "rebuild_reasons": [],
            "added_count": 0,
            "changed_count": 0,
            "missing_count": 0,
            "doc_count": 62544,
            "parse_version": "ir-v2",
            "last_job": {"kind": "ingest", "status": "succeeded"},
        }

    def gpu_models_status(self) -> dict:
        return {
            "embeddings_loaded": True,
            "reranker_loaded": False,
            "active_users": 0,
            "idle_seconds": 5,
        }


def _settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        version="1.0.0",
        api_token="token",
        expose_docs=False,
    )


def _stub(monkeypatch, *, rebuild=False, provider=None, disk=None, lock_held=True):
    monkeypatch.setattr(
        doctor_mod,
        "_deps",
        lambda: {
            "mysql": {"ok": True, "latency_ms": 1},
            "opensearch": {"ok": True, "status": "green", "latency_ms": 2},
        },
    )
    monkeypatch.setattr(
        doctor_mod, "lock_status", lambda: {"held": lock_held, "pid": 1, "path": "/meta/backend.lock"}
    )
    monkeypatch.setattr(
        doctor_mod,
        "effective_or",
        lambda settings, key, fallback: {
            "embedding_provider": "local",
            "pdf_parse_backend": "auto",
        }.get(key, fallback),
    )
    monkeypatch.setattr(doctor_mod, "chat_provider_config", lambda settings: provider)
    monkeypatch.setattr(
        doctor_mod,
        "disk_usage",
        lambda settings: disk
        or {"path": "/data", "total": 100 * 1024**3, "used": 10 * 1024**3, "free": 90 * 1024**3, "percent": 10.0},
    )
    monkeypatch.setattr(doctor_mod, "storage_report", lambda settings: {"categories": []})
    if rebuild:
        original = _Service.index_health

        def _health(self):
            data = original(self)
            data.update(rebuild_required=True, rebuild_reasons=["解析器升级"])
            return data

        monkeypatch.setattr(_Service, "index_health", _health)


def _by_id(payload: dict) -> dict:
    return {item["id"]: item for item in payload["checks"]}


def test_doctor_ok(monkeypatch, tmp_path):
    _stub(
        monkeypatch,
        provider={"name": "OpenCode Go", "model": "deepseek-v4.1-flash", "api_key": "k"},
    )
    payload = doctor_mod.run_doctor(_settings(tmp_path), _Service())

    checks = _by_id(payload)
    assert payload["status"] == "ok"
    assert payload["summary"] == {"ok": len(payload["checks"]), "warn": 0, "error": 0}
    assert {"instance_lock", "mysql", "opensearch", "index", "ocr", "models", "provider", "disk", "auth"} <= set(
        checks
    )
    assert checks["index"]["detail"].startswith("zhiwen_kb_current_v4")
    assert checks["auth"]["level"] == "ok"


def test_doctor_rebuild_required_is_error(monkeypatch, tmp_path):
    _stub(
        monkeypatch,
        rebuild=True,
        provider={"name": "P", "model": "m", "api_key": "k"},
    )
    payload = doctor_mod.run_doctor(_settings(tmp_path), _Service())

    checks = _by_id(payload)
    assert payload["status"] == "error"
    assert checks["index"]["level"] == "error"
    assert "解析器升级" in checks["index"]["detail"]
    assert "rebuild" in checks["index"]["hint"]


def test_doctor_missing_provider_key_and_open_auth(monkeypatch, tmp_path):
    _stub(monkeypatch, provider={"name": "P", "model": "m", "api_key": ""})
    settings = _settings(tmp_path)
    settings.api_token = ""
    payload = doctor_mod.run_doctor(settings, _Service())

    checks = _by_id(payload)
    assert checks["provider"]["level"] == "error"
    assert checks["auth"]["level"] == "warn"
    assert payload["status"] == "error"


def test_doctor_disk_low_space_warns(monkeypatch, tmp_path):
    _stub(
        monkeypatch,
        provider={"name": "P", "model": "m", "api_key": "k"},
        disk={"path": "/data", "total": 100 * 1024**3, "used": 96 * 1024**3, "free": 4 * 1024**3, "percent": 96.0},
    )
    payload = doctor_mod.run_doctor(_settings(tmp_path), _Service())
    assert _by_id(payload)["disk"]["level"] == "error"


def test_cleanup_route_dry_run_passthrough(monkeypatch):
    captured = {}

    def fake_apply(settings, db=None, dry_run=False):
        captured["dry_run"] = dry_run
        return {"dry_run": dry_run, "traces": {"days": 7, "files": 0, "bytes": 0}}

    monkeypatch.setattr(ops_mod, "apply_retention", fake_apply)
    app = FastAPI()
    app.include_router(ops_mod.router, prefix="/api")
    app.dependency_overrides[get_service] = lambda: None
    from app.db import get_db_optional

    app.dependency_overrides[get_db_optional] = lambda: None
    client = TestClient(app)

    response = client.post("/api/storage/cleanup", json={"dry_run": True})
    assert response.status_code == 200
    assert captured["dry_run"] is True
    assert response.json()["dry_run"] is True

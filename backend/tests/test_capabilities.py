"""可选扩展能力（P1）：默认核心轻量，知识库 / OCR 可关闭并独立门控。

不依赖真实 MySQL/OpenSearch/Paddle：探活函数可 monkeypatch。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import runtime_config
from app.agent import state as state_mod  # noqa: F401 - 确保 deps 模块加载顺序
from app.api import capabilities as capabilities_api
from app.api import health as health_mod
from app.capabilities import (
    capability_enabled,
    capabilities_snapshot,
    ocr_worker_installed,
    require_capability,
)
from app.config import Settings


def _settings(**attrs):
    return SimpleNamespace(**attrs)


def test_capability_defaults_follow_real_settings_and_legacy_stub(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    real = Settings()
    assert real.knowledge_base_enabled is False
    assert real.ocr_enabled is False
    assert capability_enabled("knowledge_base", real) is False
    assert capability_enabled("ocr", real) is False
    # 旧测试替身 / 旧对象缺字段时保持默认启用，避免破坏存量调用
    legacy = _settings()
    assert capability_enabled("knowledge_base", legacy) is True
    assert capability_enabled("ocr", legacy) is True


def test_capability_override_enables(monkeypatch):
    monkeypatch.setattr(
        runtime_config,
        "_overrides",
        {"knowledge_base_enabled": True, "ocr_enabled": True},
    )
    settings = Settings()
    assert capability_enabled("knowledge_base", settings) is True
    assert capability_enabled("ocr", settings) is True


def test_capabilities_snapshot_disabled_and_core_present(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    monkeypatch.setattr("app.capabilities.ocr_worker_installed", lambda _s: True)
    data = capabilities_snapshot(Settings(), probe=False)
    assert data["core"]["id"] == "agent_core"
    assert data["core"]["enabled"] is True
    by_id = {e["id"]: e for e in data["extensions"]}
    assert by_id["knowledge_base"]["status"] == "disabled"
    assert by_id["ocr"]["status"] == "disabled"
    assert by_id["knowledge_base"]["installed"] is True
    assert by_id["ocr"]["installed"] is True


def test_capabilities_snapshot_probe_reports_degraded_and_lazy(monkeypatch):
    monkeypatch.setattr(
        runtime_config,
        "_overrides",
        {"knowledge_base_enabled": True, "ocr_enabled": True},
    )
    monkeypatch.setattr("app.capabilities.ocr_worker_installed", lambda _s: True)
    monkeypatch.setattr(
        "app.capabilities._probe_health",
        lambda _s: {
            "mysql": {"ok": True},
            "opensearch": {"ok": False, "error": "down"},
            "ocr_worker": {"ok": False, "status": "stopped"},
        },
    )
    data = capabilities_snapshot(Settings(), probe=True)
    by_id = {e["id"]: e for e in data["extensions"]}
    assert by_id["knowledge_base"]["status"] == "degraded"
    assert by_id["ocr"]["status"] == "lazy"


def test_readyz_skips_opensearch_when_kb_disabled(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {"knowledge_base_enabled": False})
    monkeypatch.setattr(health_mod, "_check_mysql", lambda: {"ok": True})
    monkeypatch.setattr(
        health_mod,
        "_check_opensearch",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应探活 OpenSearch")),
    )
    checks = health_mod._dependencies()
    assert checks["mysql"]["ok"] is True
    assert checks["opensearch"]["ok"] is True
    assert checks["opensearch"]["skipped"] is True


def test_require_capability_raises_when_disabled(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {"knowledge_base_enabled": False})
    dep = require_capability("knowledge_base")
    with pytest.raises(HTTPException) as exc_info:
        dep()
    assert exc_info.value.status_code == 409
    assert exc_info.value.headers["X-Zhiwen-Capability"] == "knowledge_base"


def test_capability_toggle_endpoint_persists_and_refreshes(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    monkeypatch.setattr("app.capabilities.ocr_worker_installed", lambda _s: True)
    calls = {}

    def fake_save(db, updates, settings=None):
        calls["updates"] = updates
        runtime_config._overrides.update(updates)
        return dict(runtime_config._overrides)

    monkeypatch.setattr(capabilities_api, "save_overrides", fake_save)
    monkeypatch.setattr(
        "app.capabilities._probe_health",
        lambda _s: {
            "mysql": {"ok": True},
            "opensearch": {"ok": True},
            "ocr_worker": {"ok": False, "status": "stopped"},
        },
    )
    refreshed = []
    agent = SimpleNamespace(refresh=lambda: refreshed.append("agent"))
    service = SimpleNamespace(
        refresh=lambda: refreshed.append("rag"),
        refresh_chat_only=lambda: refreshed.append("chat"),
    )
    payload = capabilities_api.CapabilityToggleIn(enabled=True)
    out = capabilities_api.update_capability(
        "knowledge_base", payload, db=object(), agent=agent, service=service
    )
    assert calls["updates"] == {"knowledge_base_enabled": True}
    assert refreshed == ["agent", "rag"]
    assert out["ok"] is True
    assert out["capabilities"]["extensions"][0]["enabled"] is True


def test_paddle_ocr_client_disabled_never_probes(monkeypatch):
    from app.rag.paddle_ocr import PaddleOCRClient

    monkeypatch.setattr(runtime_config, "_overrides", {"ocr_enabled": False})
    client = PaddleOCRClient(Settings())
    monkeypatch.setattr(
        client, "_probe_health", lambda: (_ for _ in ()).throw(AssertionError("不应探活"))
    )
    assert client.available(force=True) is False
    assert "未启用" in client.last_error
    assert client.ensure_started() is False


# ---------------- ocr_worker_installed：外部 URL / 独立 OCR 服务 / 扩展解释器 ----------------


def test_ocr_worker_installed_external_url(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _settings(paddle_ocr_url="http://ocr:8090")
    assert ocr_worker_installed(settings) is True


def test_ocr_worker_installed_local_independent_service_probe(monkeypatch, tmp_path):
    """本机独立 OCR 服务（127.0.0.1:8090）响应 /health 即已安装，不要求后端装 paddleocr。"""
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _settings(paddle_ocr_url="http://127.0.0.1:8090")
    monkeypatch.setattr("app.capabilities._ocr_worker_reachable", lambda _s, timeout=0.8: True)
    monkeypatch.setattr("app.capabilities.ocr_worker_script", lambda: tmp_path / "missing.py")
    assert ocr_worker_installed(settings) is True


def test_ocr_worker_installed_local_not_running_and_no_script(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _settings(paddle_ocr_url="http://127.0.0.1:8090")
    monkeypatch.setattr("app.capabilities._ocr_worker_reachable", lambda _s, timeout=0.8: False)
    monkeypatch.setattr("app.capabilities.ocr_worker_script", lambda: tmp_path / "missing.py")
    assert ocr_worker_installed(settings) is False


def test_ocr_worker_installed_explicit_worker_python(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _settings(paddle_ocr_url="http://127.0.0.1:8090")
    script = tmp_path / "paddle_ocr_worker.py"
    script.write_text("# stub", encoding="utf-8")
    py = tmp_path / "ocr-python.exe"
    py.write_text("stub", encoding="utf-8")
    monkeypatch.setattr("app.capabilities._ocr_worker_reachable", lambda _s, timeout=0.8: False)
    monkeypatch.setattr("app.capabilities.ocr_worker_script", lambda: script)
    monkeypatch.setenv("OCR_WORKER_PYTHON", str(py))
    assert ocr_worker_installed(settings) is True
    monkeypatch.setenv("OCR_WORKER_PYTHON", str(tmp_path / "gone.exe"))
    assert ocr_worker_installed(settings) is False


def test_ocr_worker_installed_backend_env_probe_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _settings(paddle_ocr_url="http://127.0.0.1:8090")
    script = tmp_path / "paddle_ocr_worker.py"
    script.write_text("# stub", encoding="utf-8")
    monkeypatch.setattr("app.capabilities._ocr_worker_reachable", lambda _s, timeout=0.8: False)
    monkeypatch.setattr("app.capabilities.ocr_worker_script", lambda: script)
    monkeypatch.delenv("OCR_WORKER_PYTHON", raising=False)
    monkeypatch.setattr("app.capabilities.importlib.util.find_spec", lambda name: None)
    assert ocr_worker_installed(settings) is False
    monkeypatch.setattr("app.capabilities.importlib.util.find_spec", lambda name: object())
    assert ocr_worker_installed(settings) is True


def test_ocr_worker_script_env_override(monkeypatch, tmp_path):
    from app.capabilities import ocr_worker_script

    custom = tmp_path / "custom_worker.py"
    custom.write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("OCR_WORKER_SCRIPT", str(custom))
    assert ocr_worker_script() == custom
    monkeypatch.delenv("OCR_WORKER_SCRIPT", raising=False)
    assert ocr_worker_script().name == "paddle_ocr_worker.py"


# ---------------- 开关端点触发 Supervisor + 状态投影 ----------------


def test_toggle_endpoint_notifies_supervisor(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    monkeypatch.setattr("app.capabilities.ocr_worker_installed", lambda _s: True)
    monkeypatch.setattr(
        capabilities_api,
        "save_overrides",
        lambda db, updates, settings=None: runtime_config._overrides.update(updates) or dict(runtime_config._overrides),
    )
    monkeypatch.setattr(
        "app.capabilities._probe_health",
        lambda _s: {
            "mysql": {"ok": True},
            "opensearch": {"ok": True},
            "ocr_worker": {"ok": False, "status": "stopped"},
        },
    )
    notified: list[tuple] = []

    def fake_notify(capability_id, enabled, settings=None):
        notified.append((capability_id, enabled))
        return {"action": "starting", "ok": True}

    monkeypatch.setattr("app.extension_supervisor.notify_capability_changed", fake_notify)
    agent = SimpleNamespace(refresh=lambda: None)
    service = SimpleNamespace(refresh=lambda: None, refresh_chat_only=lambda: None)
    payload = capabilities_api.CapabilityToggleIn(enabled=True)
    out = capabilities_api.update_capability(
        "ocr", payload, db=object(), agent=agent, service=service
    )
    assert notified == [("ocr", True)]
    assert out["supervisor"] == {"action": "starting", "ok": True}


def test_capabilities_snapshot_projects_supervisor_starting(monkeypatch):
    monkeypatch.setattr(
        runtime_config,
        "_overrides",
        {"knowledge_base_enabled": True, "ocr_enabled": True},
    )
    monkeypatch.setattr("app.capabilities.ocr_worker_installed", lambda _s: True)
    monkeypatch.setattr(
        "app.capabilities._probe_health",
        lambda _s: {
            "mysql": {"ok": True},
            "opensearch": {"ok": False, "error": "down"},
            "ocr_worker": {"ok": False, "status": "stopped"},
        },
    )
    monkeypatch.setattr(
        "app.extension_supervisor.supervisor_view",
        lambda capability_id: {"state": "starting", "detail": f"{capability_id} 启动中"},
    )
    data = capabilities_snapshot(Settings(), probe=True)
    by_id = {e["id"]: e for e in data["extensions"]}
    assert by_id["knowledge_base"]["status"] == "starting"
    assert "启动中" in by_id["knowledge_base"]["detail"]
    assert by_id["ocr"]["status"] == "starting"
    assert "启动中" in by_id["ocr"]["detail"]
    assert by_id["ocr"]["requires"] == ["ocr_worker"]

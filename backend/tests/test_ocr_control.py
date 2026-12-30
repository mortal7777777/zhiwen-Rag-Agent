"""OCR Worker 维护控制：状态机 + 手动启动/预热 + 自检检查项动作。"""

from __future__ import annotations

import types

import pytest

from app import capabilities as cap_mod
from app import doctor as doctor_mod
from app import ocr_control as ocr_mod
from app.rag import paddle_ocr as paddle_mod


def _settings(**attrs):
    base = dict(
        paddle_ocr_url="http://127.0.0.1:18090",
        paddle_ocr_start_mode="on_demand",
        paddle_ocr_lazy_start=True,
        paddle_ocr_prewarm_on_start=False,
        pdf_parse_backend="auto",
    )
    base.update(attrs)
    return types.SimpleNamespace(**base)


@pytest.fixture()
def isolated(monkeypatch):
    monkeypatch.setattr(ocr_mod, "MODE_LABELS", ocr_mod.MODE_LABELS)
    monkeypatch.setattr(cap_mod, "capability_enabled", lambda cid, settings=None: True)
    monkeypatch.setattr(
        cap_mod, "ocr_worker_installed", lambda settings, probe=False: True
    )
    monkeypatch.setattr(
        cap_mod,
        "probe_ocr_worker",
        lambda settings, timeout=1.2: {
            "ok": False,
            "status": "stopped",
            "detail": "connection refused",
            "model_ready": False,
        },
    )
    monkeypatch.setattr("app.extensions.resolve_ocr_url", lambda settings: "http://127.0.0.1:18090")
    monkeypatch.setattr(paddle_mod, "owned_ocr_worker", lambda: None)
    monkeypatch.setattr(ocr_mod, "request_ocr_warmup", lambda settings, url: {"ok": True})
    return monkeypatch


def test_ocr_status_disabled_and_control_fails_without_spawn(isolated):
    isolated.setattr(cap_mod, "capability_enabled", lambda cid, settings=None: False)
    called = []
    isolated.setattr(
        paddle_mod, "spawn_ocr_worker", lambda settings, url: called.append(url)
    )
    status = ocr_mod.ocr_worker_status(_settings())
    assert status["state"] == "disabled" and status["can_start"] is False
    result = ocr_mod.control_ocr_worker(_settings(), "start")
    assert result["ok"] is False and result["code"] == "ocr_disabled"
    assert called == []


def test_ocr_status_lazy_and_manual_start_spawns_worker(isolated):
    settings = _settings()
    status = ocr_mod.ocr_worker_status(settings)
    assert status["state"] == "lazy"
    assert status["can_start"] is True and status["can_warm"] is True

    spawned: list[str] = []

    def fake_spawn(settings_arg, url):
        spawned.append(str(url))
        return types.SimpleNamespace(pid=4321)

    isolated.setattr(paddle_mod, "spawn_ocr_worker", fake_spawn)
    out = ocr_mod.control_ocr_worker(settings, "start")
    assert out["ok"] is True
    assert out["action"] == "started"
    assert out["pid"] == 4321
    assert out["status"]["state"] == "starting"
    assert spawned == ["http://127.0.0.1:18090"]

    # 已由本进程拉起（模型加载中）：不重复 spawn，返回 starting
    isolated.setattr(paddle_mod, "owned_ocr_worker", lambda: types.SimpleNamespace(pid=4321))
    again = ocr_mod.control_ocr_worker(settings, "warm")
    assert again["ok"] is True and again["action"] == "starting"
    assert len(spawned) == 1


def test_ocr_status_ready_and_warm_calls_endpoint(isolated):
    tasks: list[str] = []
    isolated.setattr(
        cap_mod,
        "probe_ocr_worker",
        lambda settings, timeout=1.2: {
            "ok": True,
            "status": "ready",
            "detail": "",
            "model_ready": True,
            "device": "cpu",
            "pid": 77,
            "pages_since_start": 3,
            "max_pages_per_process": 300,
        },
    )
    isolated.setattr(
        ocr_mod,
        "request_ocr_warmup",
        lambda settings, url: tasks.append(url) or {"ok": True},
    )
    settings = _settings()
    status = ocr_mod.ocr_worker_status(settings)
    assert status["state"] == "ready" and status["can_start"] is False
    assert status["pid"] == 77 and status["device"] == "cpu"

    reused = ocr_mod.control_ocr_worker(settings, "start")
    assert reused["ok"] is True and reused["action"] == "reused"
    assert tasks == []
    warmed = ocr_mod.control_ocr_worker(settings, "warm")
    assert warmed["ok"] is True and warmed["action"] == "warmed"
    assert tasks == ["http://127.0.0.1:18090"]


def test_ocr_status_external_unreachable(isolated):
    isolated.setattr(
        "app.extensions.resolve_ocr_url", lambda settings: "http://ocr.example:8090"
    )
    settings = _settings()
    status = ocr_mod.ocr_worker_status(settings)
    assert status["state"] == "external"
    out = ocr_mod.control_ocr_worker(settings, "start")
    assert out["ok"] is False and out["code"] == "external_unreachable"


def test_doctor_ocr_check_exposes_worker_state_and_actions(monkeypatch, tmp_path):
    stopped = {
        "state": "lazy",
        "mode": "on_demand",
        "mode_label": "按需启动",
        "url": "http://127.0.0.1:18090",
        "device": "cpu",
        "installed": True,
        "ready": False,
        "can_start": True,
        "can_warm": True,
    }
    monkeypatch.setattr("app.ocr_control.ocr_worker_status", lambda settings, service=None: stopped)
    checks: list[dict] = []
    doctor_mod._check_ocr(_settings(), None, checks)
    item = checks[0]
    assert item["level"] == "warn"
    assert item["worker"]["state"] == "lazy"
    ids = [fix["id"] for fix in item["fixes"]]
    assert ids[:2] == ["start_ocr", "warm_ocr"]
    assert "recheck" in ids

    ready = {**stopped, "state": "ready", "ready": True, "can_start": False}
    monkeypatch.setattr("app.ocr_control.ocr_worker_status", lambda settings, service=None: ready)
    checks = []
    doctor_mod._check_ocr(_settings(), None, checks)
    item = checks[0]
    assert item["level"] == "ok"
    assert "已连接" in item["detail"]
    assert any(fix["id"] == "warm_ocr" for fix in item["fixes"])

    disabled = {**stopped, "state": "disabled", "enabled": False, "installed": True}
    monkeypatch.setattr(
        "app.ocr_control.ocr_worker_status", lambda settings, service=None: disabled
    )
    checks = []
    doctor_mod._check_ocr(_settings(), None, checks)
    assert any(fix["id"] == "enable_ocr" for fix in checks[0]["fixes"])

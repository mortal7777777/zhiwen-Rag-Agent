"""权限模型 v2 · Phase 0 §5.1：工作区信任（app_meta.workspace_trust）与 API。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.permission import trust
from app.permission.paths import canonical_path, real_path


@pytest.fixture(autouse=True)
def _clean_trust(monkeypatch):
    store: dict = {}

    def _load():
        return trust._parse(store.get(trust.META_KEY))

    monkeypatch.setattr(trust, "_load_from_db", _load)
    monkeypatch.setattr(
        trust.repo, "set_meta", lambda db, key, value: store.__setitem__(key, value)
    )
    trust.reset_trust_cache()
    yield store
    trust.reset_trust_cache()


def _settings(tmp_path):
    return SimpleNamespace(
        tool_workspace="",
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
    )


def test_trust_and_untrust_roundtrip(tmp_path, _clean_trust):
    settings = _settings(tmp_path)
    ws = tmp_path / "project"
    ws.mkdir()
    assert trust.is_workspace_trusted(settings, ws) is False

    entry = trust.trust_workspace(object(), settings, str(ws))
    assert entry["key"] == canonical_path(ws)
    assert trust.is_workspace_trusted(settings, ws) is True
    # 写入 app_meta JSON
    assert trust.META_KEY in _clean_trust
    assert trust.list_trusted_workspaces()[0]["path"] == str(real_path(ws))

    # 缓存重建后从“DB”加载仍然生效
    trust.reset_trust_cache()
    assert trust.is_workspace_trusted(settings, ws) is True

    assert trust.untrust_workspace(object(), str(ws)) is True
    assert trust.is_workspace_trusted(settings, ws) is False
    assert trust.untrust_workspace(object(), str(ws)) is False


def test_trust_rejects_forbidden_roots_and_missing_dir(tmp_path, _clean_trust):
    settings = _settings(tmp_path)
    with pytest.raises(ValueError):
        trust.trust_workspace(None, settings, str(tmp_path / "not-exist"))
    with pytest.raises(ValueError):
        trust.trust_workspace(None, settings, str(trust_path_home()))
    with pytest.raises(ValueError):
        trust.trust_workspace(None, settings, "")


def trust_path_home():
    from pathlib import Path

    return Path.home()


def test_workspace_trust_api_endpoints(tmp_path, monkeypatch, _clean_trust):
    from app.api import workspace as ws_api

    monkeypatch.setattr(ws_api, "_db_session", lambda: None)
    from app.api_auth import get_active_token

    req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"Authorization": f"Bearer {get_active_token()}"},
    )
    ws = tmp_path / "proj"
    ws.mkdir()

    out = ws_api.trust_workspace_endpoint(ws_api.WorkspaceTrustRequest(path=str(ws)), req)
    assert out["ok"] is True
    listed = ws_api.list_workspace_trust(req)
    assert any(item["path"] == str(real_path(ws)) for item in listed["items"])

    out = ws_api.untrust_workspace_endpoint(req, path=str(ws))
    assert out["removed"] is True
    assert ws_api.list_workspace_trust(req)["items"] == []

    with pytest.raises(HTTPException) as exc:
        ws_api.trust_workspace_endpoint(
            ws_api.WorkspaceTrustRequest(path=str(tmp_path / "missing")), req
        )
    assert exc.value.status_code == 400


def test_default_workspace_is_identified_not_auto_trusted(tmp_path, _clean_trust):
    """默认工作区可被识别（供 UI 标记），但仍需显式信任才能自动写/执行（C5）。"""
    settings = _settings(tmp_path)
    default_ws = settings.data_dir / "agent_workspace"
    assert trust.is_default_workspace(settings, default_ws) is True
    assert trust.is_workspace_trusted(settings, default_ws) is False
    trust.trust_workspace(None, settings, str(default_ws))
    assert trust.is_workspace_trusted(settings, default_ws) is True
    other = tmp_path / "other"
    other.mkdir()
    assert trust.is_default_workspace(settings, other) is False
    assert trust.is_workspace_trusted(settings, other) is False

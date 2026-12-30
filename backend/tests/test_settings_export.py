"""设置导出：默认脱敏、include_keys 才输出明文。"""

from __future__ import annotations

from app.api import settings as settings_api


def _stub(monkeypatch):
    monkeypatch.setattr(settings_api, "load_overrides", lambda db: None)
    monkeypatch.setattr(
        settings_api,
        "get_overrides",
        lambda: {
            "chat_temperature": 0.5,
            "deepseek_api_key": "sk-secret-12345678",
            "providers": [
                {"id": "p1", "type": "chat", "api_key": "sk-provider-87654321"}
            ],
        },
    )


def test_export_settings_masks_keys(monkeypatch):
    _stub(monkeypatch)
    out = settings_api.export_settings(include_keys=0, request=None, db=object())
    overrides = out["overrides"]
    assert overrides["chat_temperature"] == 0.5
    assert overrides["deepseek_api_key"].startswith("****")
    assert "secret" not in overrides["deepseek_api_key"]
    provider_key = overrides["providers"][0]["api_key"]
    assert provider_key.startswith("****")
    assert "provider" not in provider_key
    assert out["include_keys"] is False


def test_export_settings_get_rejects_plaintext_keys(monkeypatch):
    """C3：GET include_keys=1 已移除（必须 POST + 二次确认）。"""
    import pytest
    from fastapi import HTTPException

    _stub(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        settings_api.export_settings(include_keys=1, request=None, db=object())
    assert exc.value.status_code == 400


def test_export_settings_post_requires_confirmation(monkeypatch):
    import pytest
    from fastapi import HTTPException

    _stub(monkeypatch)
    payload = settings_api.ExportSettingsIn(include_keys=True)
    with pytest.raises(HTTPException) as exc:
        settings_api.export_settings_post(payload, request=None, db=object())
    assert exc.value.status_code == 400

    out = settings_api.export_settings_post(
        settings_api.ExportSettingsIn(
            include_keys=True, confirm_plaintext_keys=True
        ),
        request=None,
        db=object(),
    )
    overrides = out["overrides"]
    assert overrides["deepseek_api_key"] == "sk-secret-12345678"
    assert overrides["providers"][0]["api_key"] == "sk-provider-87654321"
    assert out["include_keys"] is True


def test_export_providers_get_rejects_plaintext_keys():
    import pytest
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        settings_api.export_providers(include_keys=1, request=None)
    assert exc.value.status_code == 400


def test_export_providers_post_requires_confirmation(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from app import provider_io

    monkeypatch.setattr(
        provider_io,
        "export_payload",
        lambda include: {"include_keys": include, "providers": []},
    )
    with pytest.raises(HTTPException) as exc:
        settings_api.export_providers_post(
            settings_api.ExportSettingsIn(include_keys=True), request=None
        )
    assert exc.value.status_code == 400
    out = settings_api.export_providers_post(
        settings_api.ExportSettingsIn(
            include_keys=True, confirm_plaintext_keys=True
        ),
        request=None,
    )
    assert out["include_keys"] is True

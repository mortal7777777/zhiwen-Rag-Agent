"""视觉客户端请求头：OpenCode Zen/Go 网关必须带 x-opencode-session。"""

from __future__ import annotations

import app.rag.vision as vision_mod
from app.config import Settings
from app.rag.vision import SenseNovaVision


def test_vision_headers_opencode_include_session(monkeypatch):
    monkeypatch.setattr(
        vision_mod,
        "vision_provider_config",
        lambda settings: {
            "api_key": "k",
            "base_url": "https://opencode.ai/zen/go/v1",
            "model": "deepseek-v4.1-flash",
        },
    )
    headers = SenseNovaVision(Settings())._headers()
    assert headers["x-opencode-session"].startswith("zhiwen-")
    assert headers["User-Agent"] == "zhiwen-rag/1.0"
    assert headers["Authorization"] == "Bearer k"


def test_vision_headers_other_provider_unchanged(monkeypatch):
    monkeypatch.setattr(
        vision_mod,
        "vision_provider_config",
        lambda settings: {
            "api_key": "k",
            "base_url": "https://token.sensenova.cn/v1",
        },
    )
    headers = SenseNovaVision(Settings())._headers()
    assert "x-opencode-session" not in headers
    assert headers["Authorization"] == "Bearer k"

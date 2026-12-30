"""回答温度默认值：主对话 0.6、RAG 回答 0.2、视觉 0.2、改写 0.0。"""

from __future__ import annotations

from app.config import Settings
from app.runtime_config import _SPECS, build_chat_model


def test_chat_temperature_defaults(monkeypatch):
    from app import runtime_config

    monkeypatch.setattr(runtime_config, "_overrides", {})
    assert Settings().chat_temperature == 0.6
    assert _SPECS["chat_temperature"].default == 0.6

    # 未显式传 temperature 时，模型工厂兜底 0.6
    op = build_chat_model(
        {"api_key": "k", "base_url": "https://api.deepseek.com", "model": "m"}
    )
    assert float(op.temperature) == 0.6


def test_agent_chat_temperature_resolution(monkeypatch):
    from app import runtime_config
    from app.agent.agent import AgentService

    monkeypatch.setattr(runtime_config, "_overrides", {})
    svc = object.__new__(AgentService)
    svc.settings = Settings()
    # 供应商未设温度：使用全局默认 0.6
    assert svc._chat_temperature({}) == 0.6
    # 供应商显式 0.0 必须视为覆盖值
    assert svc._chat_temperature({"temperature": 0.0}) == 0.0
    assert svc._chat_temperature({"temperature": 0.3}) == 0.3


def test_rag_chat_temperatures(monkeypatch):
    import app.runtime_config as runtime_config
    from app.rag.llm import DeepSeekChat

    calls = []

    def fake_build(cfg, **kwargs):
        calls.append(kwargs)
        return object()

    monkeypatch.setattr(runtime_config, "build_chat_model", fake_build)
    DeepSeekChat(
        {
            "api_key": "k",
            "base_url": "https://api.deepseek.com",
            "model": "m",
        }
    )
    # 回答 0.2；改写/HyDE/消歧固定 0.0
    assert [c["temperature"] for c in calls] == [0.2, 0.0]


def test_vision_default_temperature(monkeypatch):
    import app.network as network_mod
    import app.rag.vision as vision_mod
    from app.rag.vision import SenseNovaVision

    monkeypatch.setattr(
        vision_mod,
        "vision_provider_config",
        lambda settings: {
            "api_key": "k",
            "base_url": "https://example.com/v1",
            "model": "m",
        },
    )
    captured = {}

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured.update(json or {})
            return _Resp()

    monkeypatch.setattr(network_mod, "make_httpx_client", lambda **kwargs: _Client())
    result = SenseNovaVision(Settings()).chat([{"role": "user", "content": "hi"}])
    assert result == "ok"
    assert captured["temperature"] == 0.2

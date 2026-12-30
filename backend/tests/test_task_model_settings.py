"""模型调用点（任务模型）设置：默认跟随主模型、非法模型回退、各角色模型接线。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import runtime_config as rc


@pytest.fixture(autouse=True)
def _clear_overrides(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})


class _CaptureChat:
    """记录 with_structured_output / invoke 的假聊天模型。"""

    def __init__(self, name: str, log: list):
        self.name = name
        self.log = log
        self.calls: list[tuple] = []

    def invoke(self, messages, config=None):
        self.calls.append(("invoke", messages[0].content[:20]))
        self.log.append((self.name, "invoke"))
        return SimpleNamespace(content="[]")

    def with_structured_output(self, schema):
        outer = self

        class _Structured:
            def invoke(self, messages, config=None):
                outer.calls.append(("structured", schema.__name__))
                outer.log.append((outer.name, "structured"))
                return None

        return _Structured()


def test_task_model_defaults_follow_active_provider():
    settings = SimpleNamespace(
        agent_title_model="",
        agent_summary_model="",
        agent_suggestion_model="",
        rag_rewrite_model="",
        kb_auto_meta_model="",
    )
    cfg = {"model": "deepseek-v4.1-flash", "models": ["deepseek-v4.1-flash", "glm-5.3"]}
    for key in rc.TASK_MODEL_KEYS.values():
        assert rc.resolve_task_model_name(settings, key, cfg) == "deepseek-v4.1-flash"


def test_task_model_valid_override_and_invalid_fallback(monkeypatch):
    settings = SimpleNamespace(agent_title_model="glm-5.3")
    cfg = {"model": "deepseek-v4.1-flash", "models": ["deepseek-v4.1-flash", "glm-5.3"]}
    assert rc.resolve_task_model_name(settings, "agent_title_model", cfg) == "glm-5.3"

    # 切换供应商后遗留旧模型（历史 bug：deepseek-v4-flash 不在 OpenCode Go 列表）
    settings.agent_title_model = "deepseek-v4-flash"
    warnings: list[str] = []
    monkeypatch.setattr(rc.logger, "warning", lambda msg, *args: warnings.append(msg % args))
    assert (
        rc.resolve_task_model_name(settings, "agent_title_model", cfg)
        == "deepseek-v4.1-flash"
    )
    assert any("deepseek-v4-flash" in msg for msg in warnings)


def test_task_model_settings_are_editable_and_schema_has_default_recommended():
    for key in rc.TASK_MODEL_KEYS.values():
        assert key in rc.EDITABLE_KEYS
    by_key = {row["key"]: row for row in rc.editable_schema()}
    for key in rc.TASK_MODEL_KEYS.values():
        row = by_key[key]
        assert row["default"] == ""
        assert row["recommended"] == ""
        assert row["label"]


def test_agent_task_models_wire_each_role_and_clear_on_refresh(monkeypatch):
    from app.agent import agent as agent_mod

    settings = SimpleNamespace(
        agent_title_model="m-title",
        agent_summary_model="m-summary",
        agent_suggestion_model="m-suggestion",
        chat_temperature=0.5,
    )
    cfg = {
        "id": "p1",
        "api_key": "k",
        "base_url": "http://127.0.0.1:1",
        "model": "m-main",
        "models": ["m-main", "m-title", "m-summary", "m-memory", "m-suggestion"],
    }
    monkeypatch.setattr(agent_mod, "chat_provider_config", lambda s: cfg)
    built: list[dict] = []

    def fake_build(cfg_arg, **kwargs):
        built.append({"cfg": cfg_arg, **kwargs})
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(agent_mod, "build_chat_model", fake_build)
    svc = agent_mod.AgentService(settings, SimpleNamespace())

    for attr, expected in (
        ("title_chat", "m-title"),
        ("summary_chat", "m-summary"),
        ("suggestion_chat", "m-suggestion"),
    ):
        model = getattr(svc, attr)
        assert model.model == expected
        assert model.thinking == {"type": "disabled"}

    svc.refresh_chat_only()
    assert svc._title_chat is None
    assert not hasattr(svc, "memory_chat")
    assert svc._summary_chat is None
    assert svc._suggestion_chat is None


def test_context_uses_summary_chat_for_summary_and_memory_chat_for_memory():
    from app.agent.context import ContextService
    from app.agent.context.memory import FactsList

    log: list[tuple] = []
    summary_chat = _CaptureChat("summary", log)
    memory_chat = _CaptureChat("memory", log)
    svc = ContextService(
        SimpleNamespace(memory_enabled=False), summary_chat, memory_chat=memory_chat
    )
    assert svc._memory_structured(FactsList, "提取事实") is None
    assert svc._invoke([SimpleNamespace(content="摘要")]).content == "[]"
    assert ("memory", "structured") in log
    assert ("summary", "invoke") in log
    assert ("summary", "structured") not in log
    assert ("memory", "invoke") not in log


def test_context_memory_falls_back_to_patched_structured_without_memory_chat():
    """旧单测只传 chat 并 monkeypatch _structured/_invoke，必须继续命中。"""
    from app.agent.context import ContextService

    log: list[tuple] = []
    chat = _CaptureChat("shared", log)
    svc = ContextService(SimpleNamespace(), chat)
    svc._structured = lambda schema, prompt: ("patched-structured", schema.__name__)
    svc._invoke = lambda messages: SimpleNamespace(content="patched-invoke")
    assert svc._memory_structured(type("S", (), {"__name__": "S"}), "p") == (
        "patched-structured",
        "S",
    )
    assert svc._memory_invoke([SimpleNamespace(content="p")]).content == "patched-invoke"


def test_rag_chat_passes_rewrite_model(monkeypatch):
    from app.rag.service import RAGService
    from app.rag.service import base as rag_base

    captured: dict = {}

    def fake_build(cfg, **kwargs):
        captured.setdefault("calls", []).append(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(rc, "build_chat_model", fake_build)
    monkeypatch.setattr(
        rag_base,
        "chat_provider_config",
        lambda settings: {
            "api_key": "k",
            "model": "m-main",
            "models": ["m-main", "m-rewrite"],
        },
    )
    settings = SimpleNamespace(rag_rewrite_model="m-rewrite")
    svc = RAGService.__new__(RAGService)
    svc.settings = settings
    svc._chat = None
    chat = svc.chat
    assert getattr(chat._llm, "model", None) is None
    assert chat._rewrite_llm.model == "m-rewrite"


def test_ai_meta_chat_uses_task_model_and_fallback(monkeypatch):
    from app.rag.service import ai_meta as ai_meta_mod
    from app.rag.service.ai_meta import AiMetaMixin

    monkeypatch.setattr(
        ai_meta_mod,
        "chat_provider_config",
        lambda settings: {
            "api_key": "k",
            "model": "m-main",
            "models": ["m-main", "m-meta"],
        },
    )
    monkeypatch.setattr(
        ai_meta_mod,
        "build_chat_model",
        lambda cfg, **kwargs: SimpleNamespace(**kwargs),
    )

    class _Svc(AiMetaMixin):
        settings = SimpleNamespace(kb_auto_meta_model="m-meta")

    chat, model_id = _Svc()._build_ai_meta_chat()
    assert model_id == "m-meta" and chat.model == "m-meta"

    _Svc.settings = SimpleNamespace(kb_auto_meta_model="stale-model")
    chat, model_id = _Svc()._build_ai_meta_chat()
    assert model_id == "m-main" and chat.model == "m-main"


def test_suggestion_uses_dedicated_chat_when_present(monkeypatch):
    from app.api import suggestions as sug

    class _Chat:
        def __init__(self, answer):
            self.answer = answer
            self.calls = 0

        def invoke(self, messages, config=None):
            self.calls += 1
            return SimpleNamespace(content=self.answer)

    suggestion = _Chat("建议专用")
    title = _Chat("标题旧")
    agent = SimpleNamespace(suggestion_chat=suggestion, title_chat=title)
    assert sug._suggestion_chat(agent) is suggestion
    assert sug._llm_next_suggestions(agent, []) == ["建议专用"]
    assert suggestion.calls == 1 and title.calls == 0

    # 旧测试替身只有 title_chat
    legacy = SimpleNamespace(title_chat=title)
    assert sug._suggestion_chat(legacy) is title

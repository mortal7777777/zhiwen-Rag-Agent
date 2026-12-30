"""联网搜索测试端点：按生效配置试搜一次，恒 200 由 ok 判别（无真实网络）。"""

from __future__ import annotations

import app.agent.tools.web_search as web_search
from app.api import settings as settings_api


def _stub_settings(monkeypatch, values):
    monkeypatch.setattr(settings_api, "load_overrides", lambda db: None)
    monkeypatch.setattr(settings_api, "get_settings", lambda: object())
    monkeypatch.setattr(
        settings_api,
        "effective",
        lambda settings, key: values.get(key),
    )


def test_search_test_returns_compact_results(monkeypatch):
    _stub_settings(
        monkeypatch,
        {
            "web_search_provider": "searxng",
            "web_search_max_results": 6,
            "searxng_base_url": "http://localhost:8889",
            "searxng_engines": "bing",
            "tavily_api_key": "",
        },
    )
    monkeypatch.setattr(
        web_search,
        "execute_web_search",
        lambda *args, **kwargs: {
            "results": [
                {
                    "title": "示例结果",
                    "url": "https://example.com",
                    "snippet": "s" * 300,
                    "credibility": "high",
                },
                {"title": "第二条", "url": "https://example.org", "snippet": "ok"},
            ],
            "summary": "联网搜索到 2 条结果",
        },
    )

    out = settings_api.test_web_search({"query": "RAG 是什么"}, db=object())
    assert out["ok"] is True
    assert out["provider"] == "searxng"
    assert out["count"] == 2
    assert out["summary"] == "联网搜索到 2 条结果"
    assert [r["title"] for r in out["results"]] == ["示例结果", "第二条"]
    assert len(out["results"][0]["snippet"]) == 200
    assert out["results"][0]["credibility"] == "high"
    assert out["elapsed_ms"] >= 0


def test_search_test_disabled(monkeypatch):
    _stub_settings(monkeypatch, {"web_search_provider": "off"})
    called = []
    monkeypatch.setattr(
        web_search,
        "execute_web_search",
        lambda *args, **kwargs: called.append(args) or {"results": []},
    )

    out = settings_api.test_web_search({}, db=object())
    assert out["ok"] is False
    assert out["provider"] == "off"
    assert "已关闭" in out["error"]
    assert called == []


def test_search_test_reports_error(monkeypatch):
    _stub_settings(
        monkeypatch,
        {
            "web_search_provider": "tavily",
            "web_search_max_results": 3,
            "tavily_api_key": "tvly-x",
            "searxng_base_url": "",
            "searxng_engines": "",
        },
    )
    monkeypatch.setattr(
        web_search,
        "execute_web_search",
        lambda *args, **kwargs: {
            "results": [],
            "summary": "联网搜索失败：401",
            "error": "401 unauthorized",
        },
    )

    out = settings_api.test_web_search(None, db=object())
    assert out["ok"] is False
    assert out["provider"] == "tavily"
    assert out["query"] == "OpenAI"
    assert out["error"] == "401 unauthorized"
    assert out["count"] == 0


def test_search_test_exposes_chain_attempts_and_source_fields(monkeypatch):
    _stub_settings(
        monkeypatch,
        {
            "web_search_provider": "searxng",
            "web_search_max_results": 4,
            "web_search_provider_chain": "exa,searxng,duckduckgo",
            "web_search_language": "auto",
            "web_search_snippet_budget": 1800,
            "web_search_max_per_domain": 3,
            "web_search_domain_rules": "",
            "searxng_base_url": "http://localhost:8888",
            "searxng_engines": "google cse;bing",
            "tavily_api_key": "",
            "exa_api_key": "",
        },
    )
    captured = {}

    def fake_execute(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {
            "results": [
                {
                    "title": "政策原文",
                    "url": "https://www.gov.cn/x",
                    "snippet": "正文" * 50,
                    "credibility": "high",
                    "credibility_reason": "机构域名",
                    "domain": "www.gov.cn",
                    "published_at": "2026-12-20",
                    "freshness": "2026-12-20",
                    "corroborated": True,
                    "verification_note": "",
                }
            ],
            "summary": "联网搜索到 1 条结果（主源 searxng 未返回结果，已降级到 exa）",
            "provider_requested": "searxng",
            "provider_used": "exa",
            "attempts": [
                {
                    "provider": "searxng",
                    "ok": False,
                    "count": 0,
                    "elapsed_ms": 3,
                    "error": "SearXNG 实例不可达",
                    "hint": "SearXNG 未启动：点启动容器",
                },
                {
                    "provider": "exa",
                    "ok": True,
                    "count": 1,
                    "elapsed_ms": 80,
                    "error": "",
                    "hint": "",
                },
            ],
        }

    monkeypatch.setattr(web_search, "execute_web_search", fake_execute)
    out = settings_api.test_web_search({"query": "政策"}, db=object())
    assert out["ok"] is True
    assert out["provider"] == "searxng"
    assert out["provider_used"] == "exa"
    assert [a["provider"] for a in out["attempts"]] == ["searxng", "exa"]
    item = out["results"][0]
    assert item["domain"] == "www.gov.cn"
    assert item["published_at"] == "2026-12-20"
    assert item["credibility"] == "high"
    assert item["corroborated"] is True
    assert "主源 searxng" in out["summary"]
    # 新参数透传（降级链/语言/摘要预算/单域上限/域名规则）
    kwargs = captured["kwargs"]
    assert kwargs["provider_chain"] == "exa,searxng,duckduckgo"
    assert kwargs["language"] == "auto"
    assert kwargs["snippet_budget"] == 1800
    assert kwargs["max_per_domain"] == 3
    assert kwargs["domain_rules"] == ""


def test_search_test_passes_exa_key(monkeypatch):
    _stub_settings(
        monkeypatch,
        {
            "web_search_provider": "exa",
            "web_search_max_results": 4,
            "exa_api_key": "exa-k",
            "tavily_api_key": "",
            "searxng_base_url": "",
            "searxng_engines": "",
        },
    )
    captured = {}

    def fake_execute(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {"results": [{"title": "T", "url": "https://x.example"}], "summary": "ok"}

    monkeypatch.setattr(web_search, "execute_web_search", fake_execute)
    out = settings_api.test_web_search({"query": "q"}, db=object())
    assert out["ok"] is True
    assert out["provider"] == "exa"
    assert out["count"] == 1
    assert captured["kwargs"].get("exa_api_key") == "exa-k"
    assert captured["args"][1] == "exa"

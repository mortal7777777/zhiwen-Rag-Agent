"""SearXNG 引擎分组与质量降级（2026-12-07）。

引擎串语法：逗号=同组并发（SearXNG 合并结果），分号=组间降级
（前一组完全没有结果才问下一组）。默认 google cse,bing;baidu,sogou。
"""

from __future__ import annotations

import pytest

import app.agent.tools.web_search as ws


# ---------------- 分组解析 ----------------


def test_tiers_split_by_semicolon_keep_group_order():
    assert ws._searxng_tiers("google,bing;baidu,sogou") == [
        "google,bing",
        "baidu,sogou",
    ]


def test_tiers_ignore_blank_groups_and_spaces():
    assert ws._searxng_tiers(" google , bing ;; baidu ") == ["google,bing", "baidu"]


def test_tiers_accept_fullwidth_punctuation():
    """中文输入法下的全角分号/逗号按半角处理。"""
    assert ws._searxng_tiers("google，bing；baidu，sogou") == [
        "google,bing",
        "baidu,sogou",
    ]


def test_tiers_empty_means_instance_default():
    assert ws._searxng_tiers("") == [""]
    assert ws._searxng_tiers("   ") == [""]
    assert ws._searxng_tiers(";;") == [""]


# ---------------- 组间降级 ----------------


def _fake_once(monkeypatch, outcomes):
    """按顺序返回预设结果；记录每次请求的引擎分组。"""
    calls: list[str] = []

    def fake(base, query, max_results, engines, language="auto"):
        calls.append(engines)
        return outcomes[len(calls) - 1]

    monkeypatch.setattr(ws, "_searxng_query_once", fake)
    return calls


def test_first_tier_results_skip_later_tiers(monkeypatch):
    calls = _fake_once(
        monkeypatch,
        [([{"title": "G", "url": "https://g.example", "snippet": ""}], [])],
    )
    results = ws._search_searxng("q", "http://x:8888", 5, "google,bing;baidu,sogou")
    assert [item["title"] for item in results] == ["G"]
    assert calls == ["google,bing"]


def test_degrade_when_first_tier_has_no_results(monkeypatch):
    """第一组引擎全部不可用（被墙/超时）时，用第二组的结果回答。"""
    calls = _fake_once(
        monkeypatch,
        [
            ([], [["google", "timeout"], ["bing", "timeout"]]),
            ([{"title": "百度结果", "url": "https://b.example", "snippet": ""}], []),
        ],
    )
    results = ws._search_searxng("q", "http://x:8888", 5, "google,bing;baidu,sogou")
    assert [item["title"] for item in results] == ["百度结果"]
    assert calls == ["google,bing", "baidu,sogou"]


def test_degrade_when_first_tier_empty_without_error(monkeypatch):
    """第一组没有死引擎但零命中，也继续问下一组（质量优先）。"""
    calls = _fake_once(
        monkeypatch,
        [
            ([], []),
            ([{"title": "T", "url": "https://t.example", "snippet": ""}], []),
        ],
    )
    results = ws._search_searxng("q", "http://x:8888", 5, "google;baidu")
    assert [item["title"] for item in results] == ["T"]
    assert calls == ["google", "baidu"]


def test_all_tiers_dead_raise_with_grouped_diagnostics(monkeypatch):
    _fake_once(
        monkeypatch,
        [
            ([], [["google", "timeout"]]),
            ([], [["baidu", "403"], ["sogou", "timeout"]]),
        ],
    )
    with pytest.raises(RuntimeError) as excinfo:
        ws._search_searxng("q", "http://x:8888", 5, "google,bing;baidu,sogou")
    message = str(excinfo.value)
    assert "[google,bing]" in message
    assert "[baidu,sogou]" in message
    assert "google（timeout）" in message
    assert "sogou（timeout）" in message
    assert "google cse;bing" in message  # 可操作建议


def test_all_tiers_empty_without_dead_engines_returns_empty(monkeypatch):
    """与旧行为一致：没有死引擎、只是没命中，返回空列表而非报错。"""
    _fake_once(monkeypatch, [([], []), ([], [])])
    assert ws._search_searxng("q", "http://x:8888", 5, "google;baidu") == []


# ---------------- HTTP 层：分组拼参 ----------------


class _FakeResponse:
    def __init__(self, payload: dict):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


def test_http_layer_sends_each_group_as_engines_param(monkeypatch):
    import httpx as real_httpx

    urls: list[str] = []
    payloads = iter(
        [
            {"results": []},
            {"results": [{"title": "T", "url": "https://x.example", "content": "C"}]},
        ]
    )

    def fake_get(url, **_kwargs):
        urls.append(url)
        return _FakeResponse(next(payloads))

    monkeypatch.setattr(real_httpx, "get", fake_get)
    results = ws._search_searxng("测试", "http://localhost:8888", 5, "google,bing;baidu,sogou")
    assert [item["title"] for item in results] == ["T"]
    assert len(urls) == 2
    assert "engines=google%2Cbing" in urls[0]
    assert "engines=baidu%2Csogou" in urls[1]
    # 回归：带 categories 时 SearXNG 会忽略 engines（2026-12-07 实测），
    # 因此请求里不能出现 categories 参数。
    assert all("categories=" not in url for url in urls)

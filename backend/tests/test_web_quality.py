"""联网搜索质量优化（方案 B/C）：URL 规范化、可信度四档、重排、摘要预算、降级链。"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

import app.agent.tools.web_search as ws
from app.agent.tools.common import assign_source_index, source_dedupe_key
from app.agent.tools.web_quality import (
    apply_snippet_budget,
    assess_credibility,
    clean_query,
    credibility_for,
    freshness_boost,
    freshness_days,
    is_news_query,
    normalize_url,
    parse_domain_rules,
    parse_published_at,
    process_web_results,
    registrable_domain,
)


# ---------------- URL 规范化与去重 ----------------


def test_normalize_url_unwraps_tracking_and_redirects():
    assert normalize_url("https://Example.COM/a/?utm_source=x&id=1#frag") == (
        "https://example.com/a/?id=1"
    )
    ddg = "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fpage%3Futm_medium%3Dsocial%26q%3D1"
    assert normalize_url(ddg) == "https://example.com/page?q=1"
    bing = "https://www.bing.com/ck/a?!&&p=abc&u=a1aHR0cHM6Ly9leGFtcGxlLmNvbS94"
    assert normalize_url(bing) == "https://example.com/x"
    # 相对跳转链无目标、非 http(s) 协议、空链接一律拒绝
    assert normalize_url("/go/v1/redirect") == ""
    assert normalize_url("javascript:alert(1)") == ""
    assert normalize_url("") == ""
    assert normalize_url("mailto:a@b.com") == ""


def test_normalize_url_rejects_relative_without_target_and_keeps_query_order():
    assert normalize_url("//example.com/x?b=2&a=1&fbclid=z") == "https://example.com/x?b=2&a=1"
    assert normalize_url("/l/?uddg=https%3A%2F%2Fok.example%2Fa") == "https://ok.example/a"


def test_source_dedupe_uses_normalized_url():
    a = {"type": "web", "url": "https://example.com/a?utm_source=1#x"}
    b = {"type": "web", "url": "https://example.com/a?utm_source=2"}
    assert source_dedupe_key(a) == source_dedupe_key(b) == "web:https://example.com/a"
    # 无效 URL 不参与判重
    assert source_dedupe_key({"type": "web", "url": "javascript:alert(1)"}) == ""

    counter = [0]
    seen: dict[str, int] = {}
    first = {"type": "web", "url": "https://example.com/a"}
    dup = {"type": "web", "url": "https://example.com/a?spm=abc"}
    assert assign_source_index(first, counter, seen) is False
    assert assign_source_index(dup, counter, seen) is True
    assert dup["index"] == first["index"]


def test_registrable_domain():
    assert registrable_domain("news.example.com") == "example.com"
    assert registrable_domain("www.gov.cn") == "gov.cn"
    assert registrable_domain("a.b.com.cn") == "b.com.cn"
    assert registrable_domain("api-docs.deepseek.com") == "deepseek.com"


# ---------------- 可信度四档与可配置规则 ----------------


def test_assess_credibility_four_tiers_and_signals():
    high = assess_credibility("https://www.gov.cn/x")
    assert high["credibility"] == "high"
    assert "domain_authority" in high["credibility_signals"]

    docs = assess_credibility("https://api-docs.deepseek.com/")
    assert docs["credibility"] == "high"
    assert "official_docs" in docs["credibility_signals"]

    medium = assess_credibility("https://www.zhihu.com/question/1")
    assert medium["credibility"] == "medium"
    assert "community_or_portal" in medium["credibility_signals"]

    low = assess_credibility("https://www.reddit.com/r/x")
    assert low["credibility"] == "low"
    assert "ugc_platform" in low["credibility_signals"]

    unknown = assess_credibility("https://example.com/x")
    assert unknown["credibility"] == "unknown"
    assert "unknown_domain" in unknown["credibility_signals"]
    assert "中低" in unknown["credibility_reason"]

    missing = assess_credibility("")
    assert missing["credibility"] == "low"
    assert "missing_url" in missing["credibility_signals"]


def test_low_content_farm_and_short_links():
    assert assess_credibility("https://xn--glr604k.com/a")["credibility"] == "low"
    assert "content_farm" in assess_credibility("https://xn--glr604k.com/a")["credibility_signals"]
    assert assess_credibility("https://bit.ly/abc")["credibility"] == "low"
    assert assess_credibility("https://spam.top/x")["credibility"] == "low"


def test_domain_rules_config_add_remove_and_invalid_json():
    rules = parse_domain_rules(
        '{"high": ["my-org.cn"], "low": ["example.com"], "remove": ["ithome.com"]}'
    )
    assert assess_credibility("https://www.my-org.cn/a", rules)["credibility"] == "high"
    assert assess_credibility("https://example.com/a", rules)["credibility"] == "low"
    assert assess_credibility("https://www.ithome.com/0/", rules)["credibility"] == "unknown"
    # 非法 JSON 回退默认规则（不抛异常）
    fallback = parse_domain_rules("{not-json")
    assert assess_credibility("https://www.zhihu.com/q", fallback)["credibility"] == "medium"


def test_credibility_for_compat_tuple():
    assert credibility_for("https://www.reuters.com/a")[0] == "high"
    assert credibility_for("")[0] == "low"


# ---------------- 时效、意图与查询清理 ----------------


def test_parse_published_at_and_freshness():
    assert parse_published_at("Published: N/A") == ""
    assert parse_published_at("2026-12-20T08:30:00Z") == "2026-12-20"
    assert parse_published_at("2026年1月5日") == "2026-01-05"
    assert parse_published_at("N/A") == ""
    assert parse_published_at("2026-02-30") == ""
    now = datetime(2026, 12, 21)
    assert freshness_days("2026-12-20", now) == 1
    assert freshness_boost("2026-12-20", now) == pytest.approx(1.2)
    assert freshness_boost("2026-12-01", now) == pytest.approx(0.6)
    assert freshness_boost("2025-01-01", now) == 0.0
    assert freshness_boost("", now) == 0.0


def test_news_intent_and_clean_query():
    assert is_news_query("2026年12月 AI 最新新闻") is True
    assert is_news_query("RAG 原理 教程") is False
    assert clean_query("  帮我查一下  2026年12月 AI 大模型发布？ ") == "2026年12月 AI 大模型发布"
    assert clean_query("政策") == "政策"
    assert len(clean_query("长" * 120)) == 80


# ---------------- 结果处理：去重/域上限/重排/印证/预算 ----------------


def _raw(title, url, snippet="摘要内容", published_at=""):
    item = {"title": title, "url": url, "snippet": snippet}
    if published_at:
        item["published_at"] = published_at
    return item


def test_process_web_results_filters_invalid_login_wall_and_duplicates():
    raw = [
        _raw("正常结果第一条", "https://example.com/a?utm_source=x", "内容 A"),
        # 同 URL 规范化后重复
        _raw("正常结果第二条", "https://example.com/a?utm_source=y", "内容 A2"),
        # 标题相似（同文转载）
        _raw("正常结果第一条！", "https://other.example.com/repost", "转载内容"),
        _raw("请登录", "https://site.example.com/login", "登录后查看"),
        _raw("无链接", "", "内容"),
        _raw("坏协议", "javascript:alert(1)", "内容"),
    ]
    out = process_web_results(raw, "查询")
    assert [i["url"] for i in out] == ["https://example.com/a"]
    assert out[0]["domain"] == "example.com"
    assert out[0]["freshness"] == ""


def test_process_web_results_domain_cap_and_max_results():
    raw = [
        _raw(f"第一条 {i}", f"https://news.site{i % 3}.com/article{i}", "内容")
        for i in range(9)
    ]
    # 同一可注册域最多 2 条（news.siteN.com 与 www.siteN.com 同域）
    raw.append(_raw("同域重复子域", "https://www.site0.com/other", "另一条内容"))
    out = process_web_results(raw, "查询", max_per_domain=2, max_results=10)
    counts: dict[str, int] = {}
    for item in out:
        key = registrable_domain(item["domain"])
        counts[key] = counts.get(key, 0) + 1
    assert counts == {"site0.com": 2, "site1.com": 2, "site2.com": 2}
    assert len(process_web_results(raw, "查询", max_results=2)) == 2


def test_process_web_results_reranks_credible_source_above_unknown():
    raw = [
        _raw("第一条未知站", "https://unknown-one.test/a", "内容一"),
        _raw("第二条未知站", "https://unknown-two.test/b", "内容二"),
        _raw("官方权威结果", "https://www.gov.cn/policy", "权威内容"),
        _raw("第四条未知站", "https://unknown-three.test/d", "内容四"),
    ]
    out = process_web_results(raw, "政策 原文")
    assert out[0]["url"] == "https://www.gov.cn/policy"
    assert out[0]["credibility"] == "high"


def test_freshness_boost_only_for_news_queries():
    raw = [
        _raw("旧报道", "https://www.reuters.com/old", "旧内容", "2024-01-01"),
        _raw("新报道", "https://www.bbc.com/new", "新内容", "2026-12-20"),
    ]
    now = datetime(2026, 12, 21)
    news_out = process_web_results(raw, "今日新闻", now=now)
    assert news_out[0]["url"] == "https://www.bbc.com/new"
    assert news_out[0]["published_at"] == "2026-12-20"
    assert news_out[0]["freshness"] == "2026-12-20"
    # 非新闻查询不 boost 时效（两条同为 high，按排名先后保持）
    plain_out = process_web_results(raw, "RAG 原理", now=now)
    assert plain_out[0]["url"] == "https://www.reuters.com/old"


def test_corroboration_and_single_source_note():
    shared = "DeepSeek 发布 V4.1 Flash 模型，官方 API 同步上线上下文缓存与更低价格"
    raw = [
        _raw("DeepSeek 新模型上线", "https://www.ithome.com/a", shared),
        _raw("DeepSeek 官方发布 V4.1", "https://www.yicai.com/b", shared),
        _raw("单一论坛帖", "https://www.reddit.com/r/x/1", "某个匿名用户的说法完全不同"),
    ]
    out = process_web_results(raw, "DeepSeek 发布")
    by_url = {i["url"]: i for i in out}
    assert len(out) == 3
    assert by_url["https://www.ithome.com/a"]["corroborated"] is True
    assert by_url["https://www.yicai.com/b"]["corroborated"] is True
    assert "corroborated" in by_url["https://www.ithome.com/a"]["credibility_signals"]
    low = by_url["https://www.reddit.com/r/x/1"]
    assert low["corroborated"] is False
    assert low["verification_note"] == "单一来源，未交叉验证"
    assert "single_source" in low["credibility_signals"]


def test_process_web_results_unknown_single_source_gets_note_and_high_does_not():
    raw = [
        _raw("未知来源独有", "https://unknown.example/x", "独特内容一"),
        _raw("政府公告", "https://www.gov.cn/notice", "另一份完全不同的公告内容"),
    ]
    out = {i["domain"]: i for i in process_web_results(raw, "公告")}
    assert out["unknown.example"]["verification_note"] == "单一来源，未交叉验证"
    assert "verification_note" not in out["www.gov.cn"]


def test_snippet_budget_adaptive_and_strict_cap():
    raw = [
        _raw(f"标题 {i}", f"https://site{i}.org/post", "长" * 1000)
        for i in range(6)
    ]
    out = process_web_results(raw, "查询", snippet_budget=2200)
    lengths = [len(item["snippet"]) for item in out]
    assert sum(lengths) <= 2200
    assert lengths[0] <= 600 and lengths[1] <= 600
    assert all(x <= 250 for x in lengths[2:])

    # 小预算按比例收窄且总长不超限
    small = process_web_results(raw, "查询", snippet_budget=600)
    assert sum(len(i["snippet"]) for i in small) <= 600

    # budget=0 回退 350 固定上限
    fixed = apply_snippet_budget([{"snippet": "x" * 1000}], 0)
    assert len(fixed[0]["snippet"]) == 350


# ---------------- Provider 链与失败提示 ----------------


def test_parse_provider_chain_orders_and_dedupes():
    assert ws.parse_provider_chain("exa,searxng,duckduckgo", "searxng") == [
        "searxng",
        "exa",
        "duckduckgo",
    ]
    assert ws.parse_provider_chain("exa → duckduckgo -> exa", "exa") == [
        "exa",
        "duckduckgo",
    ]
    assert ws.parse_provider_chain("", "exa") == ["exa"]
    assert ws.parse_provider_chain("exa", "off") == ["off"]
    assert ws.parse_provider_chain("tavily;unknown", "unknown") == ["duckduckgo", "tavily"]


def test_execute_web_search_fallback_chain_marks_actual_provider(monkeypatch):
    calls: list[str] = []

    def fake_once(provider, query, api_key, max_results, base, engines, exa_key, language="auto"):
        calls.append(provider)
        if provider == "searxng":
            raise RuntimeError("SearXNG 实例不可达（连接失败）")
        return [
            {
                "title": "Exa 结果",
                "url": "https://www.gov.cn/x",
                "snippet": "内容",
                "published_at": "2026-12-20",
            }
        ]

    monkeypatch.setattr(ws, "_search_provider_once", fake_once)
    result = ws.execute_web_search(
        "政策",
        "searxng",
        "",
        5,
        provider_chain="exa,searxng,duckduckgo",
    )
    assert calls == ["searxng", "exa"]
    assert result["provider_requested"] == "searxng"
    assert result["provider_used"] == "exa"
    assert "已降级到 exa" in result["summary"]
    assert result["results"][0]["credibility"] == "high"
    attempts = result["attempts"]
    assert attempts[0]["provider"] == "searxng" and attempts[0]["ok"] is False
    assert "启动容器" in attempts[0]["hint"]
    assert attempts[1]["provider"] == "exa" and attempts[1]["ok"] is True


def test_execute_web_search_chain_continues_on_zero_results(monkeypatch):
    calls: list[str] = []

    def fake_once(provider, *args, **kwargs):
        calls.append(provider)
        if provider == "exa":
            return []
        return [{"title": "结果", "url": "https://www.zhihu.com/q/1", "snippet": "内容"}]

    monkeypatch.setattr(ws, "_search_provider_once", fake_once)
    result = ws.execute_web_search("问题", "exa", "", 3, provider_chain="searxng")
    assert calls == ["exa", "searxng"]
    assert result["provider_used"] == "searxng"
    assert result["attempts"][0]["ok"] is True and result["attempts"][0]["count"] == 0


def test_execute_web_search_chain_all_fail_reports_attempts_and_hint(monkeypatch):
    def fake_once(provider, *args, **kwargs):
        if provider == "exa":
            raise RuntimeError("429 rate limit exceeded")
        raise RuntimeError("SearXNG 实例不可达（连接失败）")

    monkeypatch.setattr(ws, "_search_provider_once", fake_once)
    result = ws.execute_web_search(
        "q", "exa", "", 3, provider_chain="searxng"
    )
    assert result["results"] == []
    assert "exa:" in result["error"] and "searxng:" in result["error"]
    assert "429" in result["error"]
    assert "Exa API Key" in result["error_hint"]
    assert len(result["attempts"]) == 2
    assert result["attempts"][1]["hint"]


def test_provider_off_disables_chain(monkeypatch):
    monkeypatch.setattr(
        ws,
        "_search_provider_once",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("off 不应尝试任何供应商")),
    )
    result = ws.execute_web_search("q", "off", "", 3, provider_chain="exa,duckduckgo")
    assert result["error"] == "web search disabled"
    assert result["attempts"] == []


# ---------------- SearXNG 语言、默认引擎与错误提示 ----------------


def test_searxng_language_auto_detection_and_explicit(monkeypatch):
    import httpx as real_httpx

    urls: list[str] = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"results": []}

        def raise_for_status(self):
            return None

    def fake_get(url, **kwargs):
        urls.append(url)
        return _Resp()

    monkeypatch.setattr(real_httpx, "get", fake_get)
    ws._searxng_query_once("http://x:8888", "中文问题", 3, "bing", language="auto")
    ws._searxng_query_once("http://x:8888", "english question", 3, "bing", language="auto")
    ws._searxng_query_once("http://x:8888", "中文", 3, "bing", language="en-US")
    assert "language=zh-CN" in urls[0]
    assert "language=en-US" in urls[1]
    assert "language=en-US" in urls[2]


def test_searxng_connect_error_has_actionable_hint(monkeypatch):
    import httpx as real_httpx

    def boom(url, **kwargs):
        raise real_httpx.ConnectError("connection refused")

    monkeypatch.setattr(real_httpx, "get", boom)
    with pytest.raises(RuntimeError) as excinfo:
        ws._searxng_query_once("http://127.0.0.1:8888", "q", 3, "bing")
    msg = str(excinfo.value)
    assert "SearXNG 实例不可达" in msg
    assert "启动容器" in msg


def test_default_searxng_engines_removed_unstable_group():
    from app.config import Settings

    settings = Settings()
    assert settings.searxng_engines == "google cse;bing"
    assert settings.web_search_provider_chain == "exa,searxng,duckduckgo"
    assert settings.web_search_language == "auto"
    assert settings.web_search_snippet_budget == 2200
    assert settings.web_search_max_per_domain == 2


# ---------------- web_fetch 与来源字段 ----------------


def test_web_fetch_only_allows_urls_from_search_state(monkeypatch):
    def fake_execute(*args, **kwargs):
        return {
            "query": "q",
            "results": [
                {
                    "title": "来源",
                    "url": "https://www.gov.cn/x?utm_source=a",
                    "snippet": "摘要",
                    "domain": "www.gov.cn",
                    "credibility": "high",
                    "credibility_reason": "gov",
                    "credibility_signals": ["domain_authority"],
                }
            ],
            "summary": "联网搜索到 1 条结果",
        }

    monkeypatch.setattr(ws, "execute_web_search", fake_execute)
    monkeypatch.setattr(
        ws,
        "fetch_url_content",
        lambda url, max_chars=16000: {
            "title": "页面标题",
            "content": "正文" * 100,
            "url": url,
            "status_code": 200,
        },
    )
    state: dict = {}
    counter = [0]
    search_tool = ws.make_web_search_tool(
        "exa", "", 5, counter, web_state=state
    )
    search_tool.invoke({"query": "q"})
    assert state["urls"].get("https://www.gov.cn/x") == 1

    fetch_tool = ws.make_web_fetch_tool(state)
    denied = fetch_tool.invoke({"url": "https://evil.example/x"})
    assert "error" in denied and "未在联网搜索结果" in denied["error"]

    ok = fetch_tool.invoke({"url": "https://www.gov.cn/x?utm_source=b"})
    assert "error" not in ok
    assert ok["title"] == "页面标题"
    assert ok["domain"] == "www.gov.cn"
    assert ok["credibility"] == "high"
    assert ok["index"] == 1


def test_web_fetch_rejects_private_host_even_if_in_state():
    state = {"urls": {"http://127.0.0.1:8000/admin": None}}
    tool = ws.make_web_fetch_tool(state)
    out = tool.invoke({"url": "http://127.0.0.1:8000/admin"})
    assert "error" in out and "内网" in out["error"]


def test_fetch_url_content_extracts_main_text(monkeypatch):
    from app import safe_download

    html = (
        "<html><head><title> 标题 </title><script>var x=1</script></head>"
        "<body><nav>导航菜单</nav><article><h1>正文标题</h1><p>第一段内容</p>"
        "<p>第二段内容</p></article><footer>页脚</footer></body></html>"
    )
    seen = {}

    def fake_safe_get(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        return safe_download.DownloadResult(
            url=url,
            final_url="https://example.com/a",
            status_code=200,
            content=html.encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
            encoding="utf-8",
        )

    monkeypatch.setattr(safe_download, "safe_get", fake_safe_get)
    out = ws.fetch_url_content("https://example.com/a")
    assert "error" not in out
    assert out["title"] == "标题"
    assert "正文标题" in out["content"] and "第一段内容" in out["content"]
    assert "导航菜单" not in out["content"] and "var x=1" not in out["content"]
    assert "页脚" not in out["content"]
    # C1：web_fetch 始终只允许公网（不允许 webclip 的内网开关放宽）
    assert seen.get("policy") == "public"
    assert seen.get("allow_private") is False


def test_extract_sources_carries_credibility_fields():
    from app.agent.tools import extract_sources

    result = {
        "results": [
            {
                "index": 1,
                "type": "web",
                "title": "T",
                "url": "https://www.gov.cn/x",
                "snippet": "S",
                "domain": "www.gov.cn",
                "published_at": "2026-12-20",
                "freshness": "2026-12-20",
                "credibility": "high",
                "credibility_reason": "机构域名",
                "credibility_signals": ["domain_authority"],
                "corroborated": True,
                "verification_note": "",
            }
        ]
    }
    src = extract_sources(result)[0]
    assert src["domain"] == "www.gov.cn"
    assert src["published_at"] == "2026-12-20"
    assert src["credibility"] == "high"
    assert src["credibility_signals"] == ["domain_authority"]
    assert src["corroborated"] is True
    assert src["verification_note"] == ""


def test_web_search_options_from_settings_defaults(monkeypatch):
    from app import runtime_config

    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = SimpleNamespace(
        searxng_base_url="http://x:8888",
        searxng_engines="google cse;bing",
        exa_api_key="",
        web_search_provider_chain="exa,searxng",
        web_search_language="auto",
        web_search_snippet_budget=1800,
        web_search_max_per_domain=3,
        web_search_domain_rules="",
    )
    opts = ws.web_search_options_from_settings(settings)
    assert opts["provider_chain"] == "exa,searxng"
    assert opts["snippet_budget"] == 1800
    assert opts["max_per_domain"] == 3


def test_labeled_domain_set_mislabel_rate():
    """30–50 条标注集：域名分级误标率（方案 B 验收口径之一）。"""
    import json
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "eval"
        / "web_search_labeled.json"
    )
    items = json.loads(path.read_text(encoding="utf-8"))
    assert 30 <= len(items) <= 50
    wrong = [
        item
        for item in items
        if assess_credibility(item["url"])["credibility"]
        != item["expected_credibility"]
    ]
    assert len(wrong) / len(items) <= 0.05, wrong
    high_total = sum(1 for i in items if i["expected_credibility"] == "high")
    assert high_total >= 10

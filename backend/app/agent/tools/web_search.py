"""联网搜索：可信度标注、多引擎降级链与 web_search 工具。"""

from __future__ import annotations

import json
import logging
import re
import time

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import BaseModel, Field

from ...rag.retriever import KnowledgeBaseRetriever
from ...runtime_config import effective, effective_or
from .common import _truncate, assign_source_index
from .web_quality import (
    HIGH_CREDIBILITY_DOMAINS as _HIGH_CREDIBILITY_DOMAINS,
    LOW_CREDIBILITY_DOMAINS as _LOW_CREDIBILITY_DOMAINS,
    MEDIUM_CREDIBILITY_DOMAINS as _MEDIUM_CREDIBILITY_DOMAINS,
    assess_credibility,
    clean_query,
    credibility_for,
    normalize_url,
    parse_published_at,
    process_web_results,
    domain_of,
)

logger = logging.getLogger(__name__)

# 搜索结果原始摘要上限（最终由总预算自适应裁到 600/250 等）；其余解析器也按此截
_RAW_SNIPPET_LIMIT = 800
DEFAULT_PROVIDER_CHAIN = "exa,searxng,duckduckgo"
DEFAULT_SNIPPET_BUDGET = 2200
DEFAULT_MAX_PER_DOMAIN = 2
SUPPORTED_WEB_PROVIDERS = ("duckduckgo", "searxng", "tavily", "exa")


def _opt_int(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def web_search_options_from_settings(settings) -> dict:
    """集中读取联网搜索的部署/设置页参数（全部走 effective 读点）。"""
    return {
        "searxng_base_url": str(effective(settings, "searxng_base_url") or ""),
        "searxng_engines": str(effective(settings, "searxng_engines") or ""),
        "exa_api_key": str(effective(settings, "exa_api_key") or ""),
        "provider_chain": str(
            effective(settings, "web_search_provider_chain") or ""
        ),
        "language": str(effective(settings, "web_search_language") or "auto"),
        "snippet_budget": _opt_int(
            effective(settings, "web_search_snippet_budget"), DEFAULT_SNIPPET_BUDGET
        ),
        "max_per_domain": _opt_int(
            effective(settings, "web_search_max_per_domain"), DEFAULT_MAX_PER_DOMAIN
        ),
        "domain_rules": str(effective(settings, "web_search_domain_rules") or ""),
    }


def parse_provider_chain(chain: str, primary: str) -> list[str]:
    """解析搜索降级链：主供应商优先，再按配置顺序追加（支持逗号/分号/箭头）。"""
    raw_primary = str(primary or "").strip().lower() or "duckduckgo"
    if raw_primary == "off":
        return ["off"]
    if raw_primary not in SUPPORTED_WEB_PROVIDERS:
        raw_primary = "duckduckgo"
    order = [raw_primary]
    text = str(chain or "").replace("→", " ").replace("->", " ")
    for token in re.split(r"[,;，；\s]+", text):
        provider = token.strip().lower()
        if provider in SUPPORTED_WEB_PROVIDERS and provider not in order:
            order.append(provider)
    return order


def _search_error_hint(provider: str, error: str) -> str:
    """失败时的可操作提示（设置页测试结果与工具错误信息共用）。"""
    text = f"{provider} {error}".lower()
    if provider == "searxng":
        if any(k in text for k in ("10061", "connect", "不可达", "连接", "timeout", "超时", "refused")):
            return "SearXNG 未启动或地址不可达：在设置页「联网搜索」点「启动容器」，或把供应商改用 Exa / DuckDuckGo。"
        if "403" in text:
            return "SearXNG 返回 403：检查 settings.yml 已开启 JSON 格式并关闭 limiter。"
        return "SearXNG 搜索失败：检查容器状态与引擎分组（默认 google cse;bing）。"
    if provider == "exa":
        if any(k in text for k in ("429", "rate", "limit", "quota", "too many")):
            return "Exa 公共端点触发限流：稍后重试，或在设置页填写 Exa API Key 提高配额。"
        return "Exa 搜索失败：检查网络/代理后重试，或配置 Exa API Key。"
    if provider == "tavily":
        if "api_key" in text or "未配置" in text:
            return "未配置 Tavily Key：在设置页填写 TAVILY_API_KEY，或改用 Exa（免 Key 可用）。"
        return "Tavily 搜索失败：检查 Key 与网络后重试。"
    return "DuckDuckGo/Bing/百度均未返回结果：检查网络/代理，或把供应商改用 Exa。"


def _search_provider_once(
    provider: str,
    query: str,
    api_key: str,
    max_results: int,
    searxng_base_url: str,
    searxng_engines: str,
    exa_api_key: str,
    language: str = "auto",
) -> list[dict]:
    if provider == "tavily":
        return _search_tavily(query, api_key, max_results)
    if provider == "searxng":
        return _search_searxng(
            query,
            searxng_base_url,
            max_results,
            searxng_engines,
            language=language,
        )
    if provider == "exa":
        return _search_exa(query, max_results, exa_api_key=exa_api_key)
    return _search_with_fallback(query, max_results)


def execute_web_search(
    query: str,
    provider: str,
    api_key: str,
    max_results: int,
    searxng_base_url: str = "",
    searxng_engines: str = "",
    exa_api_key: str = "",
    *,
    provider_chain: str = "",
    language: str = "auto",
    snippet_budget: int = DEFAULT_SNIPPET_BUDGET,
    max_per_domain: int = DEFAULT_MAX_PER_DOMAIN,
    domain_rules: str = "",
) -> dict:
    """联网搜索：provider = duckduckgo | tavily | searxng | exa | off。

    provider_chain 非空时启用自动降级：主源报错/超时/0 结果后按链顺序尝试
    下一个，结果带 provider_requested/provider_used/attempts 标注实际来源。
    """
    if provider == "off":
        return {
            "query": query,
            "results": [],
            "summary": "联网搜索已关闭",
            "error": "web search disabled",
            "provider": "off",
            "provider_requested": "off",
            "provider_used": "",
            "attempts": [],
        }
    requested = str(provider or "duckduckgo").strip().lower() or "duckduckgo"
    if requested not in SUPPORTED_WEB_PROVIDERS:
        requested = "duckduckgo"
    chain = parse_provider_chain(provider_chain, requested)
    search_query = clean_query(query)
    attempts: list[dict] = []
    last_error = ""
    last_error_provider = requested
    last_empty_provider = ""
    results: list[dict] = []
    used = ""
    for candidate in chain:
        started = time.perf_counter()
        try:
            raw_results = _search_provider_once(
                candidate,
                search_query,
                api_key,
                max_results,
                searxng_base_url,
                searxng_engines,
                exa_api_key,
                language,
            )
            raw_count = len(raw_results or [])
            processed = process_web_results(
                raw_results if isinstance(raw_results, list) else [],
                query,
                max_results=max_results,
                snippet_budget=snippet_budget,
                max_per_domain=max_per_domain,
                domain_rules=domain_rules,
            )
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            attempts.append(
                {
                    "provider": candidate,
                    "ok": True,
                    "count": len(processed),
                    "raw_count": raw_count,
                    "elapsed_ms": elapsed_ms,
                    "error": "",
                    "hint": "",
                }
            )
            if processed:
                results = processed
                used = candidate
                break
            last_empty_provider = candidate
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            message = str(exc)
            last_error = message
            last_error_provider = candidate
            attempts.append(
                {
                    "provider": candidate,
                    "ok": False,
                    "count": 0,
                    "raw_count": 0,
                    "elapsed_ms": elapsed_ms,
                    "error": message,
                    "hint": _search_error_hint(candidate, message),
                }
            )
            logger.warning("联网搜索失败（provider=%s）：%s", candidate, message)
    if used:
        summary = f"联网搜索到 {len(results)} 条结果"
        if used != requested and any(a["provider"] == requested for a in attempts):
            summary += f"（主源 {requested} 未返回结果，已降级到 {used}）"
        return {
            "query": query,
            "results": results,
            "summary": summary,
            "provider": requested,
            "provider_requested": requested,
            "provider_used": used,
            "attempts": attempts,
        }
    if last_empty_provider:
        # 至少有一个供应商正常返回了 0 条（或全被质量过滤）
        return {
            "query": query,
            "results": [],
            "summary": "联网搜索到 0 条结果",
            "provider": requested,
            "provider_requested": requested,
            "provider_used": last_empty_provider,
            "attempts": attempts,
        }
    error_text = (
        last_error
        if len(attempts) <= 1
        else "；".join(f"{a['provider']}: {a['error']}" for a in attempts if a["error"])
    )
    hints: list[str] = []
    for attempt in attempts:
        hint_text = str(attempt.get("hint") or "")
        if hint_text and hint_text not in hints:
            hints.append(hint_text)
    hint = "；".join(hints) or _search_error_hint(last_error_provider, last_error)
    logger.warning("联网搜索失败（provider=%s）：%s", requested, error_text)
    return {
        "query": query,
        "results": [],
        "summary": f"联网搜索失败：{error_text}",
        "error": error_text,
        "error_hint": hint,
        "provider": requested,
        "provider_requested": requested,
        "provider_used": "",
        "attempts": attempts,
    }


def _credibility_for(url: str) -> tuple[str, str]:
    """按来源域名给搜索结果打可信度标签（向后兼容二元组包装）。"""
    return credibility_for(url)


def register_web_state(web_state: dict | None, results) -> None:
    """记录本轮搜索返回过的来源 URL，供 web_fetch 做来源白名单（只允许抓这些链接）。"""
    if not isinstance(web_state, dict) or not isinstance(results, list):
        return
    urls = web_state.setdefault("urls", {})
    for item in results:
        if not isinstance(item, dict):
            continue
        norm = normalize_url(item.get("url") or "")
        if not norm:
            continue
        index = item.get("index")
        if norm not in urls or (index and not urls.get(norm)):
            urls[norm] = index
    if len(urls) > 30:
        for key in list(urls.keys())[:-30]:
            urls.pop(key, None)


def _search_duckduckgo(query: str, max_results: int) -> list[dict]:
    from ddgs import DDGS

    # region=cn-zh 优先返回中文结果；backend=auto 自适应
    raw = list(
        DDGS().text(query, region="cn-zh", backend="auto", max_results=max_results)
    )
    results = []
    for item in raw:
        title = item.get("title") or ""
        href = item.get("href") or item.get("url") or ""
        snippet = item.get("body") or item.get("snippet") or ""
        if not title and not snippet:
            continue
        entry = {
            "title": _truncate(title, 150),
            "url": href,
            "snippet": _truncate(snippet, _RAW_SNIPPET_LIMIT),
        }
        published = parse_published_at(
            item.get("published") or item.get("date") or item.get("published_at") or ""
        )
        if published:
            entry["published_at"] = published
        results.append(entry)
    return results[:max_results]


def _search_with_fallback(query: str, max_results: int) -> list[dict]:
    """DuckDuckGo 优先；失败时依次回退 Bing 国内站 → 百度（均直连）。

    DDGS 底层（primp）会读 Windows 系统代理且无法禁用：Clash 未启动时必然
    报 tunnel error（2026-10-14 实测），且会逐个引擎白等十几秒——系统代理
    不可达时直接跳过 DDGS。降级链里 Bing 国内站最快最稳（0.5s、无验证码），
    百度放末级（对无 cookie 自动化请求偶发 302 图形验证，同日实测）。
    """
    from ...network import proxy_reachable

    if proxy_reachable():
        try:
            results = _search_duckduckgo(query, max_results)
            if results:
                return results
            logger.warning("DuckDuckGo 搜索无结果，尝试 Bing")
        except Exception as exc:
            logger.warning("DuckDuckGo 搜索失败（%s），尝试 Bing", exc)
    else:
        logger.warning("系统代理不可达，跳过 DuckDuckGo 直接走 Bing")
    try:
        return _search_bing(query, max_results)
    except Exception as exc:
        logger.warning("Bing 搜索失败（%s），尝试百度", exc)
    return _search_baidu(query, max_results)


_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def _search_bing(query: str, max_results: int) -> list[dict]:
    """Bing 国内站直连搜索（cn.bing.com，Clash 未启动时的首选降级源）。"""
    from ...network import make_httpx_client

    with make_httpx_client(timeout=8) as client:
        response = client.get(
            "https://cn.bing.com/search",
            params={"q": query},
            headers={"User-Agent": _BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        response.raise_for_status()
        page_html = response.text
    results = _parse_bing_html(page_html, max_results)
    if not results:
        raise RuntimeError("Bing 搜索未解析到结果（页面结构变更或请求被拦截）")
    return results


def _decode_bing_url(href: str) -> str:
    """解开 Bing 跳转链（ck/a?...&u=a1<base64url> 里的真实 URL）；非跳转链原样返回。"""
    import base64
    import re

    match = re.search(r"[?&]u=a1([A-Za-z0-9_\-%]+)", href)
    if not match:
        return href
    token = match.group(1).split("%")[0]  # 截掉可能被 URL 编码的 "=" padding
    try:
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode(
            "utf-8", "replace"
        )
    except Exception:
        return href


def _parse_bing_html(page_html: str, max_results: int) -> list[dict]:
    """解析 Bing 结果页：li.b_algo 块内 h2>a 标题与链接，摘要取块内首个 <p>。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(page_html, "html.parser")
    results: list[dict] = []
    seen: set[str] = set()
    for block in soup.select("li.b_algo"):
        link = block.select_one("h2 a")
        if link is None:
            continue
        title = link.get_text(strip=True)
        url = _decode_bing_url(link.get("href") or "").strip()
        if not title or not url.startswith("http") or url in seen:
            continue
        paragraph = block.find("p")
        snippet = paragraph.get_text(strip=True) if paragraph else ""
        seen.add(url)
        results.append(
            {
                "title": _truncate(title, 150),
                "url": url,
                "snippet": _truncate(snippet, _RAW_SNIPPET_LIMIT),
            }
        )
        if len(results) >= max_results:
            break
    return results


def _search_baidu(query: str, max_results: int) -> list[dict]:
    """百度网页搜索（国内可直连；对无 cookie 自动化请求偶发图形验证，放末级）。"""
    from ...network import make_httpx_client

    with make_httpx_client(timeout=10) as client:
        response = client.get(
            "https://www.baidu.com/s",
            params={"wd": query, "rn": max(10, max_results * 2)},
            headers={"User-Agent": _BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            follow_redirects=False,
        )
        if response.status_code // 100 == 3:
            # 302 → wappass.baidu.com 图形验证（无 cookie 自动化请求偶发）
            raise RuntimeError("百度搜索触发安全验证（302），请稍后重试或启动 Clash")
        response.raise_for_status()
        page_html = response.text
    results = _parse_baidu_html(page_html, max_results)
    if not results:
        raise RuntimeError(
            "百度搜索未解析到结果（可能触发安全验证或页面结构变更），"
            "可启动 Clash 后走 DuckDuckGo"
        )
    return results


def _parse_baidu_html(page_html: str, max_results: int) -> list[dict]:
    """解析百度结果页：结果块带 mu 属性（真实目标 URL，无需解析 link 跳转）。

    标题取块内首个 <h3>；摘要按代际依次尝试 c-abstract（老版）与
    summary-text_*（新版 cosc 卡片，类名带构建哈希）；部分卡片没有摘要取空串。
    fakeurl.baidu.com 是学术频道等卡片的占位链接，跳过。
    """
    import re

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(page_html, "html.parser")
    results: list[dict] = []
    seen: set[str] = set()
    for block in soup.find_all("div", class_="c-container"):
        classes = block.get("class") or []
        if not any(c == "result" or c.startswith("result-") for c in classes):
            continue
        url = (block.get("mu") or "").strip()
        if not url.startswith("http") or url in seen or "fakeurl.baidu.com" in url:
            continue
        h3 = block.find("h3")
        if h3 is None:
            continue
        title = h3.get_text(strip=True)
        if not title:
            continue
        abstract = (
            block.find(class_="c-abstract")
            or block.find(class_=re.compile(r"summary-text_"))
            or block.find(class_=re.compile(r"content-right_"))
        )
        snippet = abstract.get_text(strip=True) if abstract else ""
        seen.add(url)
        results.append(
            {
                "title": _truncate(title, 150),
                "url": url,
                "snippet": _truncate(snippet, _RAW_SNIPPET_LIMIT),
            }
        )
        if len(results) >= max_results:
            break
    return results


def _search_tavily(query: str, api_key: str, max_results: int) -> list[dict]:
    if not api_key:
        raise RuntimeError("未配置 TAVILY_API_KEY")
    # 走代理回退直连：系统代理（Clash 7890）未启动时不至于 WinError 10061
    from ...network import make_httpx_client

    response = make_httpx_client(timeout=30).post(
        "https://api.tavily.com/search",
        json={
            "api_key": api_key,
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
        },
    )
    response.raise_for_status()
    data = response.json()
    results: list[dict] = []
    for item in data.get("results", [])[:max_results]:
        entry = {
            "title": _truncate(item.get("title", ""), 150),
            "url": item.get("url", ""),
            "snippet": _truncate(item.get("content", ""), _RAW_SNIPPET_LIMIT),
        }
        published = parse_published_at(
            item.get("published_date") or item.get("published_at") or ""
        )
        if published:
            entry["published_at"] = published
        results.append(entry)
    return results


# ---------------- Exa 语义搜索（公共 MCP 端点，免 Key 可用） ----------------

_EXA_MCP_URL = "https://mcp.exa.ai/mcp"


def _parse_mcp_rpc_response(text: str, content_type: str, expected_id: int) -> dict:
    """解析 MCP Streamable HTTP 响应：支持 SSE（text/event-stream）与纯 JSON。"""
    if "text/event-stream" in (content_type or "") or "data:" in (text or ""):
        messages: list[dict] = []
        for block in (text or "").replace("\r\n", "\n").split("\n\n"):
            data_lines = [
                line[5:].strip()
                for line in block.split("\n")
                if line.startswith("data:")
            ]
            if not data_lines:
                continue
            try:
                parsed = json.loads("\n".join(data_lines))
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                messages.append(parsed)
        for message in reversed(messages):
            if message.get("id") == expected_id:
                return message
        return messages[-1] if messages else {}
    try:
        parsed = json.loads(text or "")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _mcp_error_text(message: dict) -> str:
    err = message.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("code") or "MCP 返回错误")
    return str(err or "MCP 返回错误")


def _parse_exa_results(text: str, max_results: int) -> list[dict]:
    """解析 Exa MCP `web_search_exa` 返回的 Markdown 文本为统一结果字典。"""
    blocks = re.split(r"\n{2,}---\n{2,}", text or "")
    results: list[dict] = []
    for block in blocks:
        url_match = re.search(r"^URL:\s*(\S.*)$", block, re.M)
        if not url_match:
            continue
        url = url_match.group(1).strip()
        if not url.startswith("http"):
            continue
        title_match = re.search(r"^Title:\s*(.*)$", block, re.M)
        title = title_match.group(1).strip() if title_match else ""
        content_match = re.search(
            r"^(?:Highlights|Text):\s*\n?([\s\S]*)$", block, re.M
        )
        snippet = re.sub(r"\s+", " ", content_match.group(1)).strip() if content_match else ""
        entry = {
            "title": _truncate(title or url, 150),
            "url": url,
            "snippet": _truncate(snippet, _RAW_SNIPPET_LIMIT),
        }
        published_match = re.search(r"^Published:\s*(.*)$", block, re.M)
        if published_match:
            published = parse_published_at(published_match.group(1).strip())
            if published:
                entry["published_at"] = published
        results.append(entry)
        if len(results) >= max_results:
            break
    return results


def _search_exa(query: str, max_results: int, exa_api_key: str = "") -> list[dict]:
    """Exa 语义搜索：走官方公共 MCP 端点（https://mcp.exa.ai/mcp）。

    不配置 Key 即可用（免费速率限制）；配置 Exa API Key 时随请求带
    `x-api-key` 头提高配额。手工完成 initialize → notifications/initialized →
    tools/call 三步握手（实测一次约 1.2s，比每次新建 MCP SDK 会话快）。
    """
    from ...network import make_httpx_client

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if exa_api_key:
        headers["x-api-key"] = exa_api_key
    with make_httpx_client(timeout=30) as client:
        resp = client.post(
            _EXA_MCP_URL,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "zhiwen", "version": "1.0"},
                },
            },
        )
        resp.raise_for_status()
        init_msg = _parse_mcp_rpc_response(
            resp.text, resp.headers.get("content-type", ""), 1
        )
        if init_msg.get("error"):
            raise RuntimeError(f"Exa MCP 初始化失败：{_mcp_error_text(init_msg)}")
        session_id = resp.headers.get("mcp-session-id")
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        notify = client.post(
            _EXA_MCP_URL,
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        notify.raise_for_status()
        resp = client.post(
            _EXA_MCP_URL,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "web_search_exa",
                    "arguments": {"query": query, "numResults": max_results},
                },
            },
        )
        resp.raise_for_status()
        call_msg = _parse_mcp_rpc_response(
            resp.text, resp.headers.get("content-type", ""), 2
        )
        if call_msg.get("error"):
            raise RuntimeError(f"Exa 搜索失败：{_mcp_error_text(call_msg)}")
        result = call_msg.get("result") or {}
        text = "\n".join(
            str(item.get("text") or "")
            for item in (result.get("content") or [])
            if isinstance(item, dict) and item.get("type") == "text"
        )
        if result.get("isError"):
            raise RuntimeError(
                f"Exa 搜索失败：{_truncate(text or '服务端报错', 200)}"
            )
        return _parse_exa_results(text, max_results)


def _searxng_tiers(engines: str) -> list[str]:
    """拆分引擎分组：逗号=同组并发，分号=按质量从前往后降级。

    例：``google cse,bing;baidu,sogou`` 先同时问 Google CSE+Bing
    （SearXNG 合并结果）；该组没有任何结果（被墙/超时/无命中）再问 Baidu+Sogou。
    留空=实例默认引擎。兼容中文全角分号/逗号（中文输入法容易误输入）。
    """
    raw = (engines or "").replace("；", ";").replace("，", ",")
    tiers: list[str] = []
    for group in raw.split(";"):
        names = [name.strip() for name in group.split(",") if name.strip()]
        if names:
            tiers.append(",".join(names))
    return tiers or [""]


def _resolve_search_language(query: str, language: str = "auto") -> str:
    """SearXNG 查询语言：显式配置优先；auto 按查询是否含中文选 zh-CN/en-US。"""
    lang = str(language or "auto").strip()
    if lang and lang.lower() not in ("auto", "all"):
        return lang
    return "zh-CN" if re.search(r"[\u4e00-\u9fff]", query or "") else "en-US"


def _searxng_query_once(
    base: str,
    query: str,
    max_results: int,
    engines: str,
    language: str = "auto",
) -> tuple[list[dict], list]:
    """向 SearXNG 发一次请求，返回 (结果, 不可用引擎诊断)。

    403 常见原因（给出可操作提示）：
    1. 实例默认只开 html 格式，需在 settings.yml 加 search.formats: [html, json]；
    2. server.limiter 默认拦无转发头的请求（本客户端已带 X-Forwarded-For 头，
       仍 403 则需在 settings.yml 设 server.limiter: false）。
    """
    import httpx
    from urllib.parse import urlencode

    params: dict = {
        "q": query,
        "format": "json",
        "language": _resolve_search_language(query, language),
    }
    # 注意：不要带 categories=general——SearXNG 2026.8 实测「categories 优先于
    # engines」：带 categories 时 engines 参数被忽略，会跑全部通用引擎。
    # 默认分类本来就是 general，省略即可。
    if engines:
        params["engines"] = engines
    # 带转发头：SearXNG 的 limiter（botdetection）对无 X-Forwarded-For /
    # X-Real-IP 的请求直接 403（日志：X-Forwarded-For nor X-Real-IP header
    # is set!）。本机自托管场景下带 127.0.0.1 头即可放行。
    try:
        response = httpx.get(
            f"{base}/search?{urlencode(params)}",
            timeout=httpx.Timeout(20.0, connect=3.0),
            headers={"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"},
        )
    except httpx.TimeoutException as exc:
        raise RuntimeError(
            f"SearXNG 请求超时（{base}）：请确认实例/容器已启动，"
            "或在设置页改用 Exa / DuckDuckGo"
        ) from exc
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"SearXNG 实例不可达（连接失败）：请点设置页「启动容器」或改用 Exa / DuckDuckGo"
            f"（{exc}）"
        ) from exc
    if response.status_code == 403:
        raise RuntimeError(
            "SearXNG 返回 403 Forbidden。三步配置："
            "① settings.yml 开 JSON：search.formats: [html, json]；"
            "② 关闭限流器：server.limiter: false（默认会拦无转发头的请求）；"
            "③ 确认容器代理可用（SEARXNG_PROXY，默认 host.docker.internal:7890）。"
            "改完重启容器即可。"
        )
    response.raise_for_status()
    data = response.json()
    results: list[dict] = []
    for item in data.get("results", [])[:max_results]:
        entry = {
            "title": _truncate(item.get("title", ""), 150),
            "url": item.get("url", ""),
            "snippet": _truncate(
                item.get("content") or item.get("snippet") or "",
                _RAW_SNIPPET_LIMIT,
            ),
        }
        published = parse_published_at(
            item.get("publishedDate")
            or item.get("published_date")
            or item.get("pubdate")
            or item.get("published")
            or ""
        )
        if published:
            entry["published_at"] = published
        results.append(entry)
    return results, data.get("unresponsive_engines") or []


def _search_searxng(
    query: str,
    base_url: str,
    max_results: int,
    engines: str = "",
    language: str = "auto",
) -> list[dict]:
    """SearXNG 自托管元搜索（JSON API，无限量免 key）。

    请求：GET {base_url}/search?q=...&format=json[&engines=a,b]
    响应：{results: [{title, url, content, ...}], unresponsive_engines: [...]}

    ``engines`` 支持质量分组（2026-12-07）：
    - 逗号 = 同一组并发查询，SearXNG 合并结果（如 ``google,bing``）；
    - 分号 = 组间降级：前一组完全没有结果才问下一组（如
      ``google cse,bing;baidu,sogou``，Google/Bing 被墙时落到百度/搜狗）；
    - 留空 = 实例默认引擎。

    墙外引擎（Google）需要容器走宿主机代理：设置页「启动容器」会按
    ``SEARXNG_PROXY``（默认取系统代理，回环地址自动改写为
    host.docker.internal）注入 HTTP(S)_PROXY，并把国内引擎放进 NO_PROXY
    直连，所以代理没开时百度/搜狗/Bing 仍然可用。
    """
    base = (base_url or "").rstrip("/")
    if not base:
        raise RuntimeError("未配置 SearXNG 实例地址（SEARXNG_BASE_URL）")
    diagnostics: list[str] = []
    for tier in _searxng_tiers(engines):
        results, dead = _searxng_query_once(
            base, query, max_results, tier, language=language
        )
        if results:
            if diagnostics:
                logger.info(
                    "SearXNG 前序引擎分组无结果，已降级到 [%s]（%s）",
                    tier or "实例默认",
                    "；".join(diagnostics),
                )
            return results
        if dead:
            dead_summary = "；".join(
                f"{name}（{reason}）" for name, reason in dead[:5]
            )
            diagnostics.append(f"[{tier or '实例默认'}] {dead_summary}")
    if diagnostics:
        raise RuntimeError(
            "SearXNG 未返回结果，上游引擎不可用："
            + " / ".join(diagnostics)
            + "。检查容器代理（SEARXNG_PROXY，如宿主机 IP:7890）是否可用，"
            "或在设置里指定引擎分组（如 searxng_engines=google cse;bing）。"
        )
    return []


def make_web_search_tool(
    provider: str,
    tavily_api_key: str,
    max_results: int,
    counter: list[int],
    searxng_base_url: str = "",
    searxng_engines: str = "",
    seen: dict[str, int] | None = None,
    exa_api_key: str = "",
    provider_chain: str = "",
    language: str = "auto",
    snippet_budget: int = DEFAULT_SNIPPET_BUDGET,
    max_per_domain: int = DEFAULT_MAX_PER_DOMAIN,
    domain_rules: str = "",
    web_state: dict | None = None,
    enabled: bool = True,
) -> BaseTool:
    """联网搜索工具：provider 可插拔（duckduckgo / tavily / searxng / exa）。"""

    @tool(
        description=(
            "联网搜索公开信息；库内问题优先 knowledge_base_search。"
            "返回标题、链接、摘要、域名、可信度与 index；"
            "不足用 web_fetch 读。"
        )
    )
    def web_search(query: str) -> dict:
        if not enabled:
            return {
                "query": query,
                "results": [],
                "summary": (
                    "本轮未开启联网搜索（用户未勾选联网搜索）。"
                    "请直接基于已有上下文回答，或说明需要先开启联网搜索。"
                ),
                "disabled": True,
            }
        result = execute_web_search(
            query,
            provider,
            tavily_api_key,
            max_results,
            searxng_base_url,
            searxng_engines,
            exa_api_key=exa_api_key,
            provider_chain=provider_chain,
            language=language,
            snippet_budget=snippet_budget,
            max_per_domain=max_per_domain,
            domain_rules=domain_rules,
        )
        dupes = 0
        for item in result.get("results", []):
            item["type"] = "web"
            if assign_source_index(item, counter, seen):
                dupes += 1
                item["snippet"] = f"（与 [{item['index']}] 同源，链接见该条）"
        register_web_state(web_state, result.get("results", []))
        if dupes:
            result["summary"] = (
                f"{result.get('summary', '')}"
                f"（{dupes} 条与已有结果重复，已沿用原编号）"
            )
        return result

    return web_search


def _private_host(host: str) -> bool:
    """web_fetch 安全边界：拒绝本机/内网地址（来源白名单之外的 SSRF 兜底）。"""
    import ipaddress

    h = str(host or "").strip().lower().rstrip(".")
    if not h or h == "localhost" or h.endswith((".local", ".internal", ".localhost")):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
    except ValueError:
        return False


def fetch_url_content(url: str, max_chars: int = 16000) -> dict:
    """抓取网页正文（统一安全下载器 + bs4 去脚本/导航/页脚，返回标题与纯文本）。

    C1：web_fetch 始终只允许公网地址；下载器解析全部 A/AAAA、逐跳校验重定向并
    把连接固定到已校验 IP（防 DNS rebinding），限制端口/大小/超时。
    """
    normalized = normalize_url(url)
    if not normalized:
        return {"error": "链接无效（仅支持 http/https 链接）"}
    from ...safe_download import DownloadError, decode_body, safe_get

    try:
        result = safe_get(
            normalized,
            policy="public",
            allow_private=False,
            timeout=20.0,
            max_bytes=4 * 1024 * 1024,
            headers={
                "User-Agent": _BROWSER_UA,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
        status_code = int(result.status_code)
        if status_code >= 400:
            raise RuntimeError(f"HTTP {status_code}")
        ctype = str(result.headers.get("content-type") or "").lower()
        if ctype and not any(
            marker in ctype for marker in ("html", "text", "xml", "json")
        ):
            raise RuntimeError(f"不支持的内容类型：{ctype[:60]}")
        html = decode_body(result.content, result.encoding or None)
        final_url = (
            normalize_url(str(result.final_url)) or normalized
        )
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        title = ""
        if soup.title and soup.title.string:
            title = soup.title.string.strip()[:200]
        for tag in soup(
            ["script", "style", "noscript", "header", "footer", "nav", "aside", "form", "svg", "iframe"]
        ):
            tag.decompose()
        main = soup.find("article") or soup.find("main") or soup.body or soup
        raw_text = main.get_text("\n", strip=True)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw_text.splitlines()]
        text = "\n".join(line for line in lines if line)[: max(0, int(max_chars))]
        return {
            "title": title,
            "content": text,
            "url": final_url,
            "status_code": status_code,
        }
    except DownloadError as exc:
        return {"error": f"抓取网页失败：{exc}"}
    except Exception as exc:
        return {"error": f"抓取网页失败：{exc}"}


def make_web_fetch_tool(
    web_state: dict | None = None,
    *,
    max_chars: int = 16000,
    enabled: bool = True,
) -> BaseTool:
    """按需读取正文工具：只允许抓取本轮 web_search 返回过的来源链接。"""
    state = web_state if isinstance(web_state, dict) else {}

    @tool(
        description=(
            "抓取网页正文：仅允许本轮 web_search 返回的来源链接；"
            "返回标题、域名、可信度与正文（长文截断/落盘，可用 read_file 分段）。"
        )
    )
    def web_fetch(url: str) -> dict:
        if not enabled:
            return {
                "summary": "本轮未开启联网搜索，无法抓取网页",
                "disabled": True,
            }
        normalized = normalize_url(url)
        allowed = state.get("urls") or {}
        if not normalized or normalized not in allowed:
            message = (
                f"不允许抓取未在联网搜索结果中出现的链接：{url}。"
                "请先调用 web_search，再抓取返回结果中的链接。"
            )
            return {"summary": "抓取失败：来源未授权", "error": message}
        host = domain_of(normalized)
        if _private_host(host):
            return {
                "summary": "抓取失败：拒绝访问本机/内网地址",
                "error": f"出于安全考虑不允许抓取本机或内网地址：{host}",
            }
        fetched = fetch_url_content(normalized, max_chars=max_chars)
        if fetched.get("error"):
            return {"summary": fetched["error"], "error": fetched["error"]}
        content = str(fetched.get("content") or "")
        if not content.strip():
            return {
                "summary": "抓取失败：页面未提取到正文",
                "error": "页面未提取到正文（可能需要登录/JS 渲染，或被站点拦截）",
                "url": normalized,
            }
        final_url = normalize_url(fetched.get("url") or normalized) or normalized
        info = assess_credibility(final_url, domain=domain_of(final_url))
        result = {
            "summary": f"已抓取 {fetched.get('title') or info['domain'] or final_url}"
            f"（{len(content)} 字符）",
            "url": final_url,
            "title": fetched.get("title") or "",
            "domain": info["domain"],
            "content": content,
            "credibility": info["credibility"],
            "credibility_reason": info["credibility_reason"],
            "published_at": "",
            "freshness": "",
        }
        index = allowed.get(normalized) or allowed.get(final_url)
        if isinstance(index, int):
            result["index"] = index
        return result

    return web_fetch

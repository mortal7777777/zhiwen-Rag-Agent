"""联网搜索结果质量：URL 规范化、来源可信度分级、重排、摘要预算与多源印证。

纯函数模块（只依赖标准库），供 web_search.py 与来源去重共用：
- ``normalize_url``：解跳转、去追踪参数、拒绝非 http(s)/空链接；
- 四档可信度（high / medium / low / unknown）与可配置域名规则（JSON）；
- 按「相关度排名 + 域名可信度 + 时效（仅新闻/时事意图）」重排；
- 摘要总预算自适应（默认 2200 字符：前 2 条最多 600，其余 250）；
- 同域上限、URL/标题相似去重、登录墙过滤、多源印证标记。
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from datetime import date, datetime
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

logger = logging.getLogger(__name__)

# 四档可信度的默认域名清单（设置页 web_search_domain_rules 可增删）
HIGH_CREDIBILITY_DOMAINS = (
    "wikipedia.org",
    "gov.cn",
    "edu.cn",
    "ac.cn",
    "who.int",
    "un.org",
    "reuters.com",
    "apnews.com",
    "bbc.com",
    "bbc.co.uk",
    "nytimes.com",
    "theguardian.com",
    "nature.com",
    "science.org",
    "nejm.org",
    "pubmed.ncbi.nlm.nih.gov",
    "xinhuanet.com",
    "people.com.cn",
    "chinadaily.com.cn",
    "cctv.com",
    "nhk.or.jp",
    "arxiv.org",
    # 2026-12 扩充：财经/科技权威媒体（第一财经、IT之家等）
    "yicai.com",
    "caixin.com",
    "ithome.com",
)

MEDIUM_CREDIBILITY_DOMAINS = (
    "zhihu.com",
    "thepaper.cn",
    "sina.com.cn",
    "sohu.com",
    "163.com",
    "qq.com",
    "csdn.net",
    "cnblogs.com",
    "github.com",
    "gitee.com",
    "stackoverflow.com",
    "segmentfault.com",
    "infoq.cn",
    "36kr.com",
    "baike.baidu.com",
    "baidu.com",
)

LOW_CREDIBILITY_DOMAINS = (
    "reddit.com",
    "twitter.com",
    "x.com",
    "weibo.com",
    "douyin.com",
    "tiktok.com",
    "bilibili.com",
    "quora.com",
    "wordpress.com",
    "blogspot.com",
    "medium.com",
    "bit.ly",
    "t.co",
    "tinyurl.com",
    # 常见内容农场/文档搬运站
    "docin.com",
    "doc88.com",
    "book118.com",
    "renrendoc.com",
    "taodocs.com",
)

# 政府/教育/科研机构后缀（按域名后缀判定 high）
_HIGH_SUFFIXES = (".gov", ".edu", ".mil", ".gov.cn", ".edu.cn", ".ac.cn")
# 官方/开发者文档子域前缀（docs.* / api-docs.* / developer.*）
_OFFICIAL_DOCS_LABELS = {"docs", "doc", "api-docs", "developer", "developers"}
# 内容农场/低质域名特征
_LOW_TLD_SUFFIXES = (".top", ".click", ".buzz", ".loan", ".bid", ".win")
_LOW_HOST_RE = re.compile(
    r"(?:^|\.)xn--|"
    r"(?:^|\.)[a-z0-9-]*(?:zhan|fabu|bifa|youhui|caipiao|betting|casino|porn|adult)[a-z0-9-]*\.",
    re.IGNORECASE,
)
_SHORT_LINK_DOMAINS = {"t.co", "bit.ly", "tinyurl.com", "goo.gl", "ow.ly", "is.gd", "buff.ly"}

# 常见二级公共后缀（简化版 registrable domain：用于同域上限与独立域名印证）
_MULTI_PART_SUFFIXES = (
    "com.cn",
    "net.cn",
    "org.cn",
    "gov.cn",
    "edu.cn",
    "ac.cn",
    "com.hk",
    "com.tw",
    "com.au",
    "co.uk",
    "org.uk",
    "co.jp",
    "co.kr",
    "com.sg",
)

_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "yclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "spm",
    "scm",
    "vd_source",
    "from_source",
    "share_source",
    "share_medium",
}

_REDIRECT_HOSTS = {
    "duckduckgo.com",
    "www.duckduckgo.com",
    "html.duckduckgo.com",
    "bing.com",
    "www.bing.com",
    "cn.bing.com",
    "google.com",
    "www.google.com",
    "l.facebook.com",
    "lm.facebook.com",
}

_NEWS_QUERY_RE = re.compile(
    r"(新闻|时事|最新消息|最新|今日|今天|昨天|本周|本月|今年|近期|最近|发布|上线|"
    r"股价|行情|天气|赛事|比分|大事件|周报|日报|快讯|动态|进展|breaking|latest|today|"
    r"news|release)", re.IGNORECASE)
_QUERY_PREFIX_RE = re.compile(
    r"^(?:请问|帮我查一下|帮我搜一下|帮我查|帮我找|我想知道|麻烦查一下|麻烦搜一下|查一下|搜一下)"
    r"[，,：:\s]*"
)

_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_LOGIN_TITLE_RE = re.compile(r"^(?:请?登录|用户登录|sign in|log in)\b", re.IGNORECASE)
_LOGIN_SNIPPET_RE = re.compile(
    r"(请登录后|登录后查看|登录后继续|请先登录|sign in to continue|log in to continue)",
    re.IGNORECASE,
)

# 可信度 → 重排加分
_CREDIBILITY_SCORE = {"high": 1.6, "medium": 0.8, "unknown": 0.0, "low": -1.2}


# ---------------- URL 规范化 ----------------


def _is_tracking_param(key: str) -> bool:
    k = str(key or "").lower()
    return k.startswith("utm_") or k in _TRACKING_PARAMS


def _redirect_target(host: str, path: str, query: str) -> str:
    """从常见跳转链（DDG/Bing/Google/Facebook）里取出真实目标 URL。"""
    params = dict(parse_qsl(query or "", keep_blank_values=True))
    for key in ("uddg", "url", "q", "u", "target", "to", "redirect"):
        value = unquote(str(params.get(key) or "")).strip()
        if not value:
            continue
        if value.startswith("a1") and "bing.com" in host:
            # Bing ck/a?u=a1<base64url>
            import base64

            token = value[2:].split("%")[0]
            try:
                decoded = base64.urlsafe_b64decode(
                    token + "=" * (-len(token) % 4)
                ).decode("utf-8", "replace")
            except Exception:
                decoded = ""
            if decoded.startswith(("http://", "https://")):
                return decoded
            continue
        if value.startswith(("http://", "https://")):
            return value
    return ""


def _unwrap_once(url: str) -> str:
    """解开一层跳转；不是跳转链则原样返回。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in _REDIRECT_HOSTS or any(host.endswith("." + h) for h in _REDIRECT_HOSTS):
        target = _redirect_target(host, parsed.path, parsed.query)
        if target and target != url:
            return target
    return url


def normalize_url(url: str) -> str:
    """规范化 URL：解跳转、去追踪参数/片段、小写主机、拒绝非 http(s)/空/相对链。"""
    raw = str(url or "").strip().replace("&amp;", "&")
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        # 相对跳转链（如 DDG /go/v1/...）：仅当 query 里带真实目标时才还原
        target = _redirect_target("duckduckgo.com", "", raw.split("?", 1)[1] if "?" in raw else "")
        if not target:
            return ""
        raw = target
    for _ in range(3):
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https"):
            return ""
        if not parsed.hostname:
            return ""
        unwrapped = _unwrap_once(raw)
        if unwrapped == raw:
            break
        raw = unwrapped
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    query = urlencode(pairs, doseq=True)
    return urlunparse((scheme, netloc, parsed.path or "", "", query, ""))


def domain_of(url: str) -> str:
    try:
        host = (urlparse(str(url or "")).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    return host


def registrable_domain(host: str) -> str:
    """简化可注册域：去 www. 前缀；com.cn/co.uk 等公共后缀取三段，其余取最后两段。"""
    h = str(host or "").strip().lower().rstrip(".")
    if h.startswith("www."):
        h = h[4:]
    if not h:
        return ""
    parts = h.split(".")
    if len(parts) <= 2:
        return h
    tail2 = ".".join(parts[-2:])
    if tail2 in _MULTI_PART_SUFFIXES:
        return tail2 if len(parts) == 2 else ".".join(parts[-3:])
    return tail2


# ---------------- 域名可信度规则 ----------------


def _clean_domain_list(values) -> list[str]:
    out: list[str] = []
    if not isinstance(values, (list, tuple, set)):
        return out
    for value in values:
        raw = str(value or "").strip().lower()
        if not raw:
            continue
        if "://" in raw:
            raw = domain_of(raw)
        raw = raw.split("/", 1)[0].strip(".")
        if raw and raw not in out:
            out.append(raw)
    return out


def parse_domain_rules(raw=None) -> dict:
    """解析默认域名表 + 设置页 JSON 增删规则。

    配置格式（web_search_domain_rules，可选）：
    ``{"high": ["example.org"], "medium": [...], "low": [...], "remove": ["spam.com"]}``
    remove 从所有档位里移除；非法 JSON 只告警并回退默认值，不影响搜索。
    """
    tiers = {
        "high": list(HIGH_CREDIBILITY_DOMAINS),
        "medium": list(MEDIUM_CREDIBILITY_DOMAINS),
        "low": list(LOW_CREDIBILITY_DOMAINS),
    }
    data = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            data = None
        else:
            try:
                data = json.loads(text)
            except Exception as exc:  # noqa: BLE001 - 坏配置降级默认
                logger.warning("自定义来源域名规则 JSON 解析失败，已使用默认规则：%s", exc)
                data = None
    if isinstance(data, dict):
        remove = set(_clean_domain_list(data.get("remove")))
        if remove:
            for tier in tiers:
                tiers[tier] = [d for d in tiers[tier] if d not in remove]
        for tier in ("high", "medium", "low"):
            for domain in _clean_domain_list(data.get(tier)):
                if domain in remove:
                    continue
                if domain not in tiers[tier]:
                    tiers[tier].append(domain)
    return {k: tuple(v) for k, v in tiers.items()}


def _matches(host: str, domains) -> bool:
    h = str(host or "").lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in domains)


def default_domain_rules() -> dict:
    return parse_domain_rules("")


def _is_official_docs(host: str) -> bool:
    first = (host or "").split(".", 1)[0]
    return first in _OFFICIAL_DOCS_LABELS


def _is_low_host(host: str) -> tuple[bool, str]:
    h = str(host or "").lower()
    if h in _SHORT_LINK_DOMAINS:
        return True, "短链域名"
    if any(h.endswith(suffix) for suffix in _LOW_TLD_SUFFIXES):
        return True, "低质 TLD 内容农场特征"
    if _LOW_HOST_RE.search(h):
        return True, "可疑/内容农场域名特征"
    return False, ""


def assess_credibility(url: str, rules=None, domain: str | None = None) -> dict:
    """给单条来源打可信度标签与理由/信号（四档：high/medium/low/unknown）。"""
    try:
        rules = rules or default_domain_rules()
    except Exception:
        rules = default_domain_rules()
    host = str(domain or domain_of(url) or "").lower().rstrip(".")
    if not host:
        return {
            "domain": "",
            "credibility": "low",
            "credibility_reason": "缺少来源链接",
            "credibility_signals": ["missing_url"],
        }
    if _matches(host, rules.get("low", ())):
        reason = f"社交/论坛/UGC/内容农场类域名：{host}"
        ugc_domains = (
            "reddit.com",
            "twitter.com",
            "x.com",
            "weibo.com",
            "bilibili.com",
            "douyin.com",
            "tiktok.com",
            "quora.com",
            "medium.com",
        )
        is_ugc = any(host == d or host.endswith("." + d) for d in ugc_domains)
        signal = "ugc_platform" if is_ugc else "domain_low"
        return {
            "domain": host,
            "credibility": "low",
            "credibility_reason": reason,
            "credibility_signals": [signal],
        }
    low_host, low_reason = _is_low_host(host)
    if low_host:
        return {
            "domain": host,
            "credibility": "low",
            "credibility_reason": f"{low_reason}：{host}",
            "credibility_signals": ["content_farm"],
        }
    if host.endswith(_HIGH_SUFFIXES):
        return {
            "domain": host,
            "credibility": "high",
            "credibility_reason": f"政府/教育/科研机构域名：{host}",
            "credibility_signals": ["domain_authority", "gov_edu"],
        }
    if _is_official_docs(host):
        return {
            "domain": host,
            "credibility": "high",
            "credibility_reason": f"官方/开发者文档域名：{host}",
            "credibility_signals": ["domain_authority", "official_docs"],
        }
    if _matches(host, rules.get("high", ())):
        return {
            "domain": host,
            "credibility": "high",
            "credibility_reason": f"权威媒体/学术/百科域名：{host}",
            "credibility_signals": ["domain_authority"],
        }
    if _matches(host, rules.get("medium", ())):
        return {
            "domain": host,
            "credibility": "medium",
            "credibility_reason": f"门户/技术社区/平台域名：{host}",
            "credibility_signals": ["community_or_portal"],
        }
    return {
        "domain": host,
        "credibility": "unknown",
        "credibility_reason": "未知来源域名，需交叉核验（按中低可信处理）",
        "credibility_signals": ["unknown_domain"],
    }


# 兼容旧调用：返回 (credibility, reason) 二元组
def credibility_for(url: str, rules=None) -> tuple[str, str]:
    info = assess_credibility(url, rules)
    return info["credibility"], info["credibility_reason"]


# ---------------- 时效、查询意图与改写 ----------------


def parse_published_at(value) -> str:
    """把各种发布时间文本规范为 YYYY-MM-DD；无法识别/N/A 返回空串。"""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(value))
            return dt.strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    text = str(value).strip()
    if not text or text.lower() in {"n/a", "none", "null", "unknown", "-"}:
        return ""
    match = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if not match:
        return ""
    try:
        parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return ""
    return parsed.strftime("%Y-%m-%d")


def freshness_days(published_at: str, now: datetime | None = None) -> int | None:
    day = parse_published_at(published_at)
    if not day:
        return None
    try:
        then = date.fromisoformat(day)
    except ValueError:
        return None
    today = (now or datetime.now()).date()
    return max(0, (today - then).days)


def is_news_query(query: str) -> bool:
    """新闻/时事/时效意图才加时效权重；文档/知识类查询不加。"""
    text = str(query or "").strip()
    if not text:
        return False
    return bool(_NEWS_QUERY_RE.search(text))


def freshness_boost(published_at: str, now: datetime | None = None) -> float:
    days = freshness_days(published_at, now)
    if days is None:
        return 0.0
    if days <= 7:
        return 1.2
    if days <= 30:
        return 0.6
    if days <= 90:
        return 0.2
    return 0.0


def clean_query(query: str) -> str:
    """轻量查询清理：去口语前后缀/多余空白/尾部问号；长句截到 80 字符。"""
    raw = str(query or "")
    text = re.sub(r"\s+", " ", raw.replace("\u3000", " ")).strip()
    text = _QUERY_PREFIX_RE.sub("", text).strip()
    text = re.sub(r"[？?]+$", "", text).strip()
    if len(text) > 80:
        text = text[:80].rstrip()
    return text or raw.strip()


# ---------------- 结果去重、重排、多源印证、摘要预算 ----------------


def _title_key(title: str) -> str:
    return _PUNCT_RE.sub("", str(title or "").lower())


def _titles_similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b and len(a) >= 6:
        return True
    if len(a) < 8 or len(b) < 8:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.9


def _is_login_wall(title: str, snippet: str) -> bool:
    t = str(title or "").strip()
    s = str(snippet or "").strip()
    if _LOGIN_TITLE_RE.search(t) and len(s) < 120:
        return True
    if _LOGIN_SNIPPET_RE.search(s) and len(t) < 60:
        return True
    return False


def _fact_tokens(text: str) -> set[str]:
    s = str(text or "").lower()
    tokens = set(re.findall(r"[a-z0-9]{3,}", s))
    for seg in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(seg) < 2:
            continue
        if len(seg) <= 4:
            tokens.add(seg)
        for i in range(len(seg) - 1):
            tokens.add(seg[i : i + 2])
    return tokens


def _clip_snippet(text: str, limit: int) -> str:
    s = str(text or "").strip()
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    if limit == 1:
        return "…"
    return s[: limit - 1] + "…"


def apply_snippet_budget(items: list[dict], budget: int = 2200) -> list[dict]:
    """总预算自适应：前 2 条最多 600 字符，其余 250 字符；总长不超过预算。"""
    n = len(items)
    if not n:
        return items
    try:
        b = int(budget)
    except (TypeError, ValueError):
        b = 2200
    if b <= 0:
        targets = [350] * n
    elif b < n * 80:
        base = max(1, b // n)
        targets = [base] * n
        for i in range(max(0, b - base * n)):
            if i < n:
                targets[i] += 1
    else:
        desired = [600 if i < 2 else 250 for i in range(n)]
        if sum(desired) <= b:
            targets = desired
        else:
            scale = b / max(1, sum(desired))
            targets = [max(40, int(d * scale)) for d in desired]
            while sum(targets) > b:
                idx = max(range(n), key=lambda i: targets[i])
                if targets[idx] <= 40:
                    break
                targets[idx] -= 1
    for item, limit in zip(items, targets):
        item["snippet"] = _clip_snippet(item.get("snippet", ""), limit)
    return items


def _mark_corroboration(items: list[dict]) -> None:
    """不同独立域名出现高度相似标题/摘要 → 标记多源印证；低/未知单源显式提示。"""
    token_sets = [
        _fact_tokens(f"{item.get('title', '')} {item.get('snippet', '')}")
        for item in items
    ]
    domain_keys = [registrable_domain(item.get("domain", "")) for item in items]
    for item in items:
        item["corroborated"] = False
        item.pop("verification_note", None)
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if not domain_keys[i] or not domain_keys[j]:
                continue
            if domain_keys[i] == domain_keys[j]:
                continue
            a, b = token_sets[i], token_sets[j]
            if not a or not b:
                continue
            shared = len(a & b)
            if shared < 4:
                continue
            overlap = shared / min(len(a), len(b))
            if overlap < 0.35:
                continue
            for k in (i, j):
                items[k]["corroborated"] = True
                signals = items[k].setdefault("credibility_signals", [])
                if "corroborated" not in signals:
                    signals.append("corroborated")
    for item in items:
        if item.get("corroborated"):
            continue
        if item.get("credibility") in ("low", "unknown"):
            item["verification_note"] = "单一来源，未交叉验证"
            signals = item.setdefault("credibility_signals", [])
            if "single_source" not in signals:
                signals.append("single_source")


def process_web_results(
    raw_results: list[dict],
    query: str,
    *,
    max_results: int | None = None,
    snippet_budget: int = 2200,
    max_per_domain: int = 2,
    domain_rules=None,
    now: datetime | None = None,
) -> list[dict]:
    """把各 provider 的原始结果统一成带可信度/时效/去重/重排的证据列表。"""
    if not isinstance(raw_results, list):
        return []
    rules = domain_rules if isinstance(domain_rules, dict) and "high" in domain_rules else parse_domain_rules(domain_rules)
    news = is_news_query(query)
    candidates: list[dict] = []
    seen_urls: set[str] = set()
    seen_titles: list[str] = []
    for raw in raw_results:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        url = normalize_url(raw.get("url") or "")
        if not url:
            continue
        snippet = str(raw.get("snippet") or raw.get("content") or "").strip()
        if not title and not snippet:
            continue
        if _is_login_wall(title, snippet):
            continue
        if url in seen_urls:
            continue
        title_key = _title_key(title)
        if title_key and any(_titles_similar(title_key, prev) for prev in seen_titles):
            continue
        seen_urls.add(url)
        if title_key:
            seen_titles.append(title_key)
        domain = domain_of(url)
        published_at = parse_published_at(
            raw.get("published_at") or raw.get("publishedDate") or raw.get("date") or ""
        )
        assessed = assess_credibility(url, rules, domain=domain)
        signals: list[str] = list(assessed.get("credibility_signals") or [])
        days = freshness_days(published_at, now)
        if days is not None:
            if days <= 30:
                signals.append("fresh")
            elif days > 365:
                signals.append("dated")
        candidates.append(
            {
                "title": title or url,
                "url": url,
                "snippet": snippet,
                "domain": domain,
                "published_at": published_at,
                "freshness": published_at,
                "credibility": assessed["credibility"],
                "credibility_reason": assessed["credibility_reason"],
                "credibility_signals": signals,
                "_rank": len(candidates),
                "_fresh_boost": freshness_boost(published_at, now) if news else 0.0,
            }
        )
    n = len(candidates)
    if not n:
        return []
    # 重排：相关度排名权重 + 域名可信度 + 时效（仅新闻/时事意图）
    for item in candidates:
        rank_score = (n - int(item["_rank"])) * 0.5
        cred_score = _CREDIBILITY_SCORE.get(item.get("credibility"), 0.0)
        item["_score"] = rank_score + cred_score + float(item.get("_fresh_boost") or 0.0)
    candidates.sort(key=lambda item: (-item["_score"], item["_rank"]))
    # 同域上限（重排后取每个域最靠前的若干条）
    cap = int(max_per_domain) if max_per_domain is not None else 2
    if cap > 0:
        counts: dict[str, int] = {}
        kept: list[dict] = []
        for item in candidates:
            key = registrable_domain(item.get("domain", "")) or item.get("domain", "")
            if counts.get(key, 0) >= cap:
                continue
            counts[key] = counts.get(key, 0) + 1
            kept.append(item)
        candidates = kept
    try:
        if max_results is not None and int(max_results) > 0:
            candidates = candidates[: int(max_results)]
    except (TypeError, ValueError):
        pass
    _mark_corroboration(candidates)
    apply_snippet_budget(candidates, snippet_budget)
    for item in candidates:
        for internal in ("_rank", "_fresh_boost", "_score"):
            item.pop(internal, None)
    return candidates

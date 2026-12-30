"""网页剪藏：抓取 URL、提取正文并转成 Markdown，作为知识库文档入库。

提取策略（不新增依赖，复用已装的 beautifulsoup4）：
1. 去掉脚本 / 样式 / 导航 / 页脚 / 表单等噪音节点；
2. 在 article / main / [role=main] 中选正文；没有可用语义容器时，按
   「段落文本量 - 链接密度」给 div/section 打分，取密度最高的容器；
3. 容器转 Markdown：标题、段落、列表、引用、代码块、表格、图片（保留绝对地址）。

抓取只允许 http/https，超时与响应体大小有上限。抓取走统一安全下载器
（`app.safe_download`，权限模型 v2 C1）：回环/link-local/云元数据永远拒绝；
RFC1918 私网与 IPv6 ULA 默认拒绝，仅当管理员在设置页开启
`webclip_allow_private` 时允许内网剪藏。`import-html`（浏览器粘贴）不发起
服务端抓取，不受此限。
"""

from __future__ import annotations

import hashlib
import html as html_lib
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag

from .loader import decode_text_bytes

MAX_BYTES = 8 * 1024 * 1024
TIMEOUT_S = 20.0
MAX_URL_LEN = 2048
MIN_CONTENT_CHARS = 80

# 不少站点按 UA 返回不同页面；用常见浏览器 UA + 产品标识，避免被当成爬虫
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 ZhiWen-WebClip/1.0"
)

_DROP_TAGS = (
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "canvas",
    "iframe",
    "form",
    "button",
    "select",
    "textarea",
    "nav",
    "footer",
    "aside",
)
_HEADING_RE = re.compile(r"^h([1-6])$")
_INLINE_TAGS = {
    "a",
    "span",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "small",
    "mark",
    "sub",
    "sup",
    "abbr",
    "time",
    "cite",
    "q",
    "kbd",
    "samp",
    "var",
    "del",
    "ins",
    "wbr",
}
_FILENAME_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_CHARSET_RE = re.compile(rb'charset=["\']?([\w-]+)', re.IGNORECASE)


class WebClipError(ValueError):
    """网页剪藏失败（URL 非法 / 抓取失败 / 未提取到正文）。"""


@dataclass
class WebClip:
    """一次剪藏的结果。"""

    url: str
    final_url: str
    title: str
    markdown: str
    char_count: int
    filename: str


def validate_url(url: str) -> str:
    """只接受 http/https 网址；拒绝空值、超长与内嵌账号密码。"""
    value = (url or "").strip()
    if not value:
        raise WebClipError("URL 不能为空")
    if len(value) > MAX_URL_LEN:
        raise WebClipError("URL 过长")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https"):
        raise WebClipError("只支持 http/https 网址")
    if not parsed.netloc:
        raise WebClipError("URL 缺少主机名")
    if parsed.username or parsed.password:
        raise WebClipError("URL 不能包含账号密码")
    return value


def _decode_html(raw: bytes, declared: str | None) -> str:
    """按响应头 → meta charset → utf-8 → gb18030 顺序解码，最后走 loader 兜底。"""
    candidates: list[str] = []
    if declared:
        candidates.append(declared)
    meta = _CHARSET_RE.search(raw[:4096])
    if meta:
        candidates.append(meta.group(1).decode("ascii", "ignore"))
    candidates.extend(["utf-8", "gb18030"])
    for encoding in candidates:
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return decode_text_bytes(raw)


def _allow_private_clip() -> bool:
    """设置页管理员开关 `webclip_allow_private`（默认 false；控制面设置）。"""
    try:
        from ..config import get_settings
        from ..runtime_config import effective_or

        return bool(effective_or(get_settings(), "webclip_allow_private", False))
    except Exception:  # noqa: BLE001 - 读不到设置按最严格默认（禁止内网）
        return False


def fetch_html(
    url: str,
    *,
    timeout: float = TIMEOUT_S,
    max_bytes: int = MAX_BYTES,
    allow_private: bool = False,
) -> tuple[str, str]:
    """抓取网页，返回 (html, 最终 URL)。超时/超限/非网页内容抛 WebClipError。

    走统一安全下载器（C1）：回环/link-local/云元数据永远拒绝；私有地址仅在
    allow_private=True（`webclip_allow_private` 开启）时允许。
    """
    from ..safe_download import DownloadError, parse_charset, safe_get

    target = validate_url(url)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8",
    }
    content_type = ""
    final_url = target

    def _check_headers(status: int, hdrs: dict[str, str], _url: str) -> None:
        nonlocal content_type, final_url
        if status >= 400:
            raise WebClipError(f"抓取失败：HTTP {status}")
        content_type = str(hdrs.get("content-type") or "").lower()
        if (
            content_type
            and "html" not in content_type
            and "text/plain" not in content_type
        ):
            mime = content_type.split(";")[0].strip()
            raise WebClipError(f"不是网页内容（Content-Type: {mime}）")
        final_url = _url

    try:
        result = safe_get(
            target,
            policy="webclip",
            allow_private=bool(allow_private),
            timeout=timeout,
            max_bytes=max_bytes,
            headers=headers,
            on_headers=_check_headers,
        )
    except WebClipError:
        raise
    except DownloadError as exc:
        raise WebClipError(f"抓取失败：{exc}") from exc

    final_url = result.final_url or final_url
    content_type = str(result.headers.get("content-type") or content_type).lower()
    text = _decode_html(result.content, result.encoding or parse_charset(content_type))
    if "html" not in content_type and "text/plain" in content_type:
        # 纯文本页面（如 .txt 笔记）按预排版包裹，复用同一套渲染
        text = f"<html><body><pre>{html_lib.escape(text)}</pre></body></html>"
    return text, final_url


def _text(tag: Tag) -> str:
    """取节点纯文本并折叠空白（丢弃行内加粗/链接等标记，保留文字）。"""
    return re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()


def _extract_title(soup: BeautifulSoup) -> str:
    for meta in soup.find_all("meta"):
        key = (meta.get("property") or meta.get("name") or "").lower()
        if key in ("og:title", "twitter:title"):
            content = (meta.get("content") or "").strip()
            if content:
                return re.sub(r"\s+", " ", content)
    if soup.title:
        text = soup.title.get_text(" ", strip=True)
        if text:
            return re.sub(r"\s+", " ", text)
    h1 = soup.find("h1")
    if h1:
        text = _text(h1)
        if text:
            return text
    return ""


def _link_text_length(tag: Tag, cache: dict[int, int]) -> int:
    key = id(tag)
    if key not in cache:
        cache[key] = sum(len(a.get_text(" ", strip=True)) for a in tag.find_all("a"))
    return cache[key]


def _pick_container(soup: BeautifulSoup) -> Tag:
    """选正文容器：语义容器优先，其次按段落密度打分。"""
    body = soup.body or soup
    body_len = len(body.get_text(" ", strip=True))

    for selector in ("article", "main", "[role='main']", "[itemprop='articleBody']"):
        nodes = soup.select(selector)
        if not nodes:
            continue
        best = max(nodes, key=lambda node: len(node.get_text(" ", strip=True)))
        best_len = len(best.get_text(" ", strip=True))
        # 语义容器太短（常见于「摘要用 article、正文在 div」的站点）就不采信
        if best_len >= 200 and best_len >= body_len * 0.35:
            return best

    scores: dict[int, int] = {}
    tags: dict[int, Tag] = {}
    link_cache: dict[int, int] = {}
    for paragraph in body.find_all("p"):
        text = paragraph.get_text(" ", strip=True)
        if len(text) < 20:
            continue
        parent = paragraph.parent
        for ancestor in (parent, parent.parent if parent is not None else None):
            if not isinstance(ancestor, Tag) or ancestor.name not in (
                "div",
                "section",
                "article",
                "main",
                "td",
            ):
                continue
            key = id(ancestor)
            tags[key] = ancestor
            penalty = _link_text_length(ancestor, link_cache) // 3
            scores[key] = scores.get(key, 0) + max(len(text) - penalty, 0)
    if scores:
        best_key = max(scores, key=scores.get)
        if scores[best_key] >= 200:
            return tags[best_key]
    return body


def _render_list(node: Tag, ordered: bool) -> list[str]:
    lines: list[str] = []
    for index, item in enumerate(node.find_all("li", recursive=False), start=1):
        text = _text(item)
        if text:
            lines.append(f"{index}. {text}" if ordered else f"- {text}")
    return lines


def _render_table(table: Tag) -> str:
    rows: list[str] = []
    for row in table.find_all("tr"):
        cells = [_text(cell) for cell in row.find_all(["th", "td"], recursive=False)]
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    if not rows:
        return ""
    columns = max(len(rows[0].strip("|").split("|")), 1)
    separator = "| " + " | ".join("---" for _ in range(columns)) + " |"
    return "\n".join([rows[0], separator, *rows[1:]])


def _render(node: Tag, base_url: str) -> list[str]:
    name = (node.name or "").lower()
    if name in _DROP_TAGS:
        return []

    heading = _HEADING_RE.match(name)
    if heading:
        text = _text(node)
        return [f"{'#' * int(heading.group(1))} {text}"] if text else []
    if name == "p":
        text = _text(node)
        return [text] if text else []
    if name == "pre":
        code = node.get_text("\n", strip=False).strip("\n")
        return [f"```\n{code}\n```"] if code.strip() else []
    if name in ("ul", "ol"):
        return _render_list(node, ordered=name == "ol")
    if name == "blockquote":
        inner = _render_children(node, base_url)
        return ["> " + line if line else ">" for line in "\n".join(inner).splitlines()]
    if name == "table":
        rendered = _render_table(node)
        return [rendered] if rendered else []
    if name == "figcaption":
        text = _text(node)
        return [f"*{text}*"] if text else []
    if name == "img":
        src = (node.get("src") or node.get("data-src") or "").strip()
        alt = (node.get("alt") or "").strip()
        if not src:
            return []
        if src.startswith(("data:", "blob:")):
            # 内联 base64 / 会话 blob 不落库：会把正文撑爆并污染索引与上下文
            return [f"[图片：{alt}]" if alt else "[图片]"]
        resolved = urljoin(base_url, src)
        if not resolved.startswith(("http://", "https://")):
            # 没有 base URL 的相对地址、javascript:/file: 一律只留占位
            return [f"[图片：{alt}]" if alt else "[图片]"]
        return [f"![{alt}]({resolved})"]
    if name == "hr":
        return ["---"]
    return _render_children(node, base_url)


def _render_children(node: Tag, base_url: str) -> list[str]:
    blocks: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        text = re.sub(r"\s+", " ", "".join(buffer)).strip()
        if text:
            blocks.append(text)
        buffer.clear()

    for child in node.children:
        if isinstance(child, NavigableString):
            buffer.append(str(child))
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        if name == "br":
            buffer.append(" ")
            continue
        if name in _INLINE_TAGS:
            buffer.append(child.get_text(" ", strip=True))
            continue
        flush()
        blocks.extend(_render(child, base_url))
    flush()
    return blocks


def extract_article(html: str, url: str) -> tuple[str, str]:
    """把 HTML 提取为 (标题, Markdown 正文)。纯函数，便于单测。"""
    soup = BeautifulSoup(html, "html.parser")
    title = _extract_title(soup)
    for tag in soup.find_all(_DROP_TAGS):
        tag.decompose()
    container = _pick_container(soup)
    blocks = [block for block in _render(container, url) if block.strip()]
    markdown = re.sub(r"\n{3,}", "\n\n", "\n\n".join(blocks)).strip()
    return title, markdown


def _slugify(text: str) -> str:
    value = _FILENAME_BAD.sub("", text or "").strip()
    value = re.sub(r"\s+", "-", value).strip(".-_ ")
    if value.startswith("网页-"):
        value = value[3:]
    return value[:40].rstrip(".-_ ")


def build_filename(title: str, url: str) -> str:
    """网页文件名：`网页-<标题slug>-<URL哈希8位>.md`（同 URL 重复剪藏落在同名文件）。"""
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
    slug = _slugify(title) or _slugify(urlparse(url).netloc) or "page"
    return f"网页-{slug}-{digest}.md"


def _canonical_url(html: str) -> str:
    """从 HTML 里找 canonical / og:url（浏览器粘贴导入时用来补来源 URL）。"""
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:  # noqa: BLE001 - 补来源失败不影响正文提取
        return ""
    for link in soup.find_all("link"):
        rel = link.get("rel") or []
        if isinstance(rel, str):
            rel = rel.split()
        if "canonical" in [str(item).lower() for item in rel]:
            href = (link.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                return href
    for meta in soup.find_all("meta"):
        if (meta.get("property") or "").lower() == "og:url":
            content = (meta.get("content") or "").strip()
            if content.startswith(("http://", "https://")):
                return content
    return ""


def clip_html(
    html: str,
    url: str = "",
    *,
    title: str | None = None,
    final_url: str | None = None,
) -> WebClip:
    """HTML → 带来源头的 Markdown 文档。正文过短时抛 WebClipError。

    url 可为空（浏览器粘贴导入）：先尝试 canonical / og:url 补来源，
    都取不到时来源标注「手动粘贴」。
    """
    given = (final_url or url or "").strip()
    canonical = "" if given else _canonical_url(html)
    base_url = given or canonical
    extracted_title, markdown = extract_article(html, base_url)
    display_title = re.sub(
        r"\s+",
        " ",
        title or extracted_title or urlparse(base_url).netloc or "网页剪藏",
    ).strip()
    if len(markdown) < MIN_CONTENT_CHARS:
        raise WebClipError("未能从页面提取到正文（可能是脚本渲染页面或需要登录）")
    identity = (url or "").strip() or base_url
    if not identity:
        # 无网址、无 canonical：用正文哈希做身份，避免不同页面都叫「网页-网页剪藏」
        identity = "paste:" + hashlib.sha1(markdown.encode("utf-8")).hexdigest()[:16]
    body = (
        f"# {display_title}\n\n"
        f"> 来源：{base_url or '手动粘贴'}\n"
        f"> 抓取时间：{datetime.now():%Y-%m-%d %H:%M}\n\n"
        f"{markdown}\n"
    )
    return WebClip(
        url=(url or "").strip(),
        final_url=base_url,
        title=display_title,
        markdown=body,
        char_count=len(body),
        filename=build_filename(display_title, identity),
    )


def clip_url(
    url: str,
    *,
    title: str | None = None,
    timeout: float = TIMEOUT_S,
    max_bytes: int = MAX_BYTES,
    allow_private: bool | None = None,
) -> WebClip:
    """抓取 URL 并提取正文（网络调用 + 纯文本处理）。"""
    if allow_private is None:
        allow_private = _allow_private_clip()
    page, final_url = fetch_html(
        url, timeout=timeout, max_bytes=max_bytes, allow_private=bool(allow_private)
    )
    return clip_html(page, url, title=title, final_url=final_url)

"""统一安全下载器（权限模型 v2 · Phase 0 §5.6 / C1）。

agent 可控的服务端抓取（web_fetch / 网页剪藏 import-url）必须走这里，
防止 SSRF 读取本机/内网服务或云元数据：

- 仅允许 http/https；拒绝 URL 内嵌账号密码、控制字符与非标准端口（默认 80/443）；
- 域名拒绝 localhost / *.localhost / *.local / *.internal；
- 解析域名的**全部** A/AAAA 地址并逐个校验：默认只允许公网地址；
  「webclip」策略在管理员开启 `webclip_allow_private` 时额外允许 RFC1918 / IPv6 ULA，
  但回环、link-local、云 metadata、未指定/保留/组播地址永远拒绝；web_fetch 始终只允许公网；
- 非标准 IP 写法（十进制/八进制/127.1 等）拒绝；
- 逐跳手动处理重定向（最多 max_redirects 跳），每一跳重新校验协议/端口/域名并重新解析校验 IP；
- 连接时直接连到**已校验的 IP**（自建 pinned http.client 连接，TLS SNI/证书校验仍用原域名），
  防止 DNS rebinding 在校验与连接之间换 IP；
- 限制超时与响应体大小；可带 on_headers 回调在读取正文前检查状态码/内容类型。

注意：管理员自己在设置页配置的端点（provider base_url、SearXNG、OpenSearch、
本地模型、OCR worker）不属于 agent 可控抓取，不经过本下载器。
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import ssl
import socket
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urljoin, urlparse

DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 5
MAX_URL_LEN = 4096
_ALLOWED_PORTS = frozenset({80, 443})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal")
_CHARSET_RE = re.compile(rb'charset=["\']?([\w-]+)', re.IGNORECASE)
_HEADER_CHARSET_RE = re.compile(r"charset\s*=\s*\"?([\w-]+)", re.IGNORECASE)
_NUMERIC_HOST_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3}\.?$"
)


class DownloadError(RuntimeError):
    """下载失败（URL 非法 / 被安全策略拒绝 / 网络错误 / 超限）。"""


@dataclass
class DownloadResult:
    url: str
    final_url: str
    status_code: int
    content: bytes
    headers: dict[str, str] = field(default_factory=dict)
    redirects: list[str] = field(default_factory=list)
    encoding: str | None = None

    @property
    def content_type(self) -> str:
        return str(self.headers.get("content-type") or "")


def parse_charset(content_type: str | None) -> str | None:
    m = _HEADER_CHARSET_RE.search(str(content_type or ""))
    return m.group(1) if m else None


def decode_body(raw: bytes, encoding: str | None = None) -> str:
    """按 charset → meta charset → utf-8 → gb18030 → latin-1 顺序解码。"""
    candidates: list[str] = []
    if encoding:
        candidates.append(encoding)
    meta = _CHARSET_RE.search(raw[:4096] if isinstance(raw, bytes) else b"")
    if meta:
        try:
            candidates.append(meta.group(1).decode("ascii", "ignore"))
        except Exception:  # noqa: BLE001
            pass
    candidates.extend(["utf-8", "gb18030", "latin-1"])
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


# ---------------- IP / 主机校验 ----------------


def classify_ip(ip) -> str:
    """把 IP 归类：public / private / loopback / link_local / metadata / reserved。"""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.strip("[]"))
    # IPv4 映射的 IPv6（::ffff:127.0.0.1）按内嵌 IPv4 判定
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None:
        inner = classify_ip(ip.sixtofour)
        if inner != "public":
            return inner
    text = str(ip).lower()
    if text in ("169.254.169.254", "fd00:ec2::254"):
        return "metadata"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link_local"
    if isinstance(ip, ipaddress.IPv6Address) and ip in ipaddress.ip_network("fe80::/10"):
        return "link_local"
    if ip.is_unspecified or ip.is_multicast:
        return "reserved"
    if ip.is_private:
        return "private"
    if not ip.is_global:
        return "reserved"
    return "public"


def _category_reason(category: str) -> str:
    return {
        "loopback": "回环地址",
        "link_local": "链路本地地址",
        "metadata": "云元数据地址",
        "private": "内网私有地址",
        "reserved": "未指定/保留/组播地址",
    }.get(category, "非公网地址")


def _ip_allowed(category: str, *, policy: str, allow_private: bool) -> bool:
    if category == "public":
        return True
    if policy == "webclip" and allow_private and category == "private":
        return True
    return False


def _parse_ip_literal(host: str):
    """把 host 解析为 IP；非标准数字写法（127.1 / 十进制 / 八进制）直接拒绝。"""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    # "[::1]" / IPv6 zone id
    if "%" in host:
        raise DownloadError(f"不支持的主机地址写法：{host}")
    if _NUMERIC_HOST_RE.match(host):
        # 十进制/八进制/0x/省略段等数字写法：即便能转成 IP 也不接受
        raise DownloadError(f"不接受非标准 IP 写法：{host}")
    return None


def _validate_url_shape(url: str, *, allowed_ports=_ALLOWED_PORTS):
    if not isinstance(url, str):
        raise DownloadError("链接无效")
    value = url.strip()
    if not value:
        raise DownloadError("链接为空")
    if len(value) > MAX_URL_LEN:
        raise DownloadError("URL 过长")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise DownloadError("URL 包含控制字符")
    try:
        parsed = urlparse(value)
    except Exception as exc:  # noqa: BLE001
        raise DownloadError(f"链接无效：{exc}") from exc
    if parsed.scheme not in ("http", "https"):
        raise DownloadError("仅支持 http/https 链接")
    if not parsed.netloc or not parsed.hostname:
        raise DownloadError("URL 缺少主机名")
    if parsed.username or parsed.password:
        raise DownloadError("URL 不能包含账号密码")
    try:
        port = parsed.port
    except ValueError as exc:
        raise DownloadError("URL 端口无效") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    if port not in allowed_ports:
        raise DownloadError(f"不允许的端口：{port}（仅支持 80/443）")
    host = str(parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise DownloadError("URL 缺少主机名")
    if host in ("localhost",) or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise DownloadError(f"不允许访问本机/内网主机：{host}")
    return value, parsed, host, int(port)


def _default_resolver(host: str, port: int):
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


# 测试可替换的解析器钩子
_resolver = _default_resolver


def resolve_host_ips(host: str, port: int) -> list[str]:
    """解析 host 的全部 A/AAAA 地址（去重，保留解析顺序）。"""
    literal = _parse_ip_literal(host)
    if literal is not None:
        return [str(literal)]
    try:
        infos = _resolver(host, port)
    except Exception as exc:  # noqa: BLE001
        raise DownloadError(f"无法解析域名：{host}（{exc}）") from exc
    out: list[str] = []
    for info in infos or []:
        try:
            addr = info[4][0]
        except Exception:  # noqa: BLE001
            continue
        text = str(addr).split("%", 1)[0].strip()
        if text and text not in out:
            out.append(text)
    if not out:
        raise DownloadError(f"无法解析域名：{host}")
    return out


def resolve_and_validate(
    host: str,
    port: int,
    *,
    policy: str,
    allow_private: bool,
) -> list[str]:
    """解析全部 IP 并逐个校验；任意一个不被允许即拒绝（防多 A 记录绕过）。"""
    ips = resolve_host_ips(host, port)
    validated: list[str] = []
    for addr in ips:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise DownloadError(f"解析到无效地址：{addr}") from exc
        category = classify_ip(ip)
        if not _ip_allowed(category, policy=policy, allow_private=allow_private):
            raise DownloadError(
                f"出于安全考虑不允许访问{_category_reason(category)}：{host} ({ip})"
            )
        validated.append(str(ip))
    return validated


# ---------------- pinned HTTP(S) 连接 ----------------


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port, ips, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ips = list(ips)

    def _connect_any(self):
        last: OSError | None = None
        for ip in self._ips:
            try:
                return socket.create_connection((ip, self.port), self.timeout)
            except OSError as exc:
                last = exc
        raise last or OSError("连接失败")

    def connect(self):
        self.sock = self._connect_any()
        if getattr(self, "_tunnel_host", None):
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, ips, timeout, context=None):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ips = list(ips)

    def _connect_any(self):
        last: OSError | None = None
        for ip in self._ips:
            try:
                return socket.create_connection((ip, self.port), self.timeout)
            except OSError as exc:
                last = exc
        raise last or OSError("连接失败")

    def connect(self):
        sock = self._connect_any()
        tunnel_host = getattr(self, "_tunnel_host", None)
        server_hostname = tunnel_host or self.host
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)
        if tunnel_host:
            self._tunnel()


def _request_hop(
    url: str,
    parsed,
    host: str,
    port: int,
    ips: list[str],
    *,
    timeout: float,
    max_bytes: int,
    headers: dict[str, str],
    on_headers: Callable[[int, dict[str, str], str], None] | None,
) -> tuple[int, dict[str, str], bytes, str | None]:
    """发一次 GET（不跟随重定向）。返回 (status, headers, body, location)。"""
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    req_headers = {
        "Connection": "close",
        "Accept-Encoding": "identity",
        **{str(k): str(v) for k, v in (headers or {}).items()},
    }
    if parsed.scheme == "https":
        context = ssl.create_default_context()
        conn: http.client.HTTPConnection = _PinnedHTTPSConnection(
            host, port, ips, timeout, context=context
        )
    else:
        conn = _PinnedHTTPConnection(host, port, ips, timeout)
    try:
        conn.request("GET", path, headers=req_headers)
        resp = conn.getresponse()
        status = int(resp.status)
        resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
        if status in _REDIRECT_STATUSES and resp_headers.get("location"):
            return status, resp_headers, b"", resp_headers.get("location")
        if on_headers is not None:
            on_headers(status, resp_headers, url)
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise DownloadError(
                f"响应体超过 {max(1, max_bytes // (1024 * 1024))}MB 上限"
            )
        return status, resp_headers, body, None
    except DownloadError:
        raise
    except (socket.timeout, TimeoutError) as exc:
        raise DownloadError("请求超时") from exc
    except ssl.SSLError as exc:
        raise DownloadError(f"TLS 握手失败：{exc}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise DownloadError(f"网络错误：{exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def safe_get(
    url: str,
    *,
    policy: str = "public",
    allow_private: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    headers: dict[str, str] | None = None,
    on_headers: Callable[[int, dict[str, str], str], None] | None = None,
) -> DownloadResult:
    """安全下载 URL（GET，手动逐跳重定向 + 全部解析 IP 校验 + 连接 IP 固定）。

    policy: "public"（web_fetch：只允许公网）或 "webclip"（allow_private 时允许
    RFC1918 / IPv6 ULA，回环/link-local/metadata 仍永远拒绝）。
    """
    if policy not in ("public", "webclip"):
        raise DownloadError(f"未知抓取策略：{policy}")
    if policy == "public":
        allow_private = False
    original = str(url or "").strip()
    current = original
    redirects: list[str] = []
    for hop in range(max(0, int(max_redirects)) + 1):
        norm_url, parsed, host, port = _validate_url_shape(current)
        ips = resolve_and_validate(
            host, port, policy=policy, allow_private=bool(allow_private)
        )
        status, resp_headers, body, location = _request_hop(
            norm_url,
            parsed,
            host,
            port,
            ips,
            timeout=float(timeout),
            max_bytes=int(max_bytes),
            headers=headers or {},
            on_headers=on_headers,
        )
        if location is not None:
            if hop >= max(0, int(max_redirects)):
                raise DownloadError(f"重定向次数过多（超过 {max_redirects} 次）")
            next_url = urljoin(norm_url, location.strip())
            redirects.append(next_url)
            current = next_url
            continue
        return DownloadResult(
            url=original,
            final_url=norm_url,
            status_code=status,
            content=body,
            headers=resp_headers,
            redirects=redirects,
            encoding=parse_charset(resp_headers.get("content-type")),
        )
    raise DownloadError("重定向次数过多")

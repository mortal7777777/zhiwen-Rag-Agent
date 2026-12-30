"""出站 HTTP 代理容错：系统代理不可用时自动回退直连。

httpx 默认 trust_env 会读取 Windows 系统代理（注册表 ProxyServer，如
127.0.0.1:7890）：代理软件（Clash 等）未启动时，所有出站请求直接报
WinError 10061 连接被拒——代理不应成为强制前提。

本模块提供 ProxyFallbackTransport：请求先按系统代理发送，代理连接被拒
（ConnectError）时自动回退直连（进程内只回退一次，之后直接走直连），
并统一提供客户端工厂。回环地址（localhost）不在代理检测范围内，
OpenSearch/SearXNG 等本地服务请继续使用普通 httpx.Client。
"""

from __future__ import annotations

import logging
import urllib.request

import httpx

logger = logging.getLogger(__name__)


def system_proxy() -> str | None:
    """读取系统/环境代理（https 优先，回退 http）。"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return None
    return proxies.get("https") or proxies.get("http")


def proxy_reachable(timeout: float = 0.5) -> bool:
    """系统代理端口是否可连；未配置代理时返回 True（无需跳过直连路径）。

    DDGS（primp）等库读系统代理且无法禁用：Clash 未启动时逐个引擎白等
    连接拒绝（实测多引擎合计十几秒），调用方可先探测再跳过代理依赖的源
    （2026-10-14 起用于联网搜索/欢迎页热点的降级链）。
    """
    import socket
    from urllib.parse import urlparse

    proxy = system_proxy()
    if not proxy:
        return True
    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    host = parsed.hostname
    if not host:
        return True
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class ProxyFallbackTransport(httpx.BaseTransport):
    """优先走系统代理，代理连接被拒时回退直连。"""

    def __init__(self) -> None:
        proxy = system_proxy()
        self._direct = httpx.HTTPTransport()
        self._proxied = httpx.HTTPTransport(proxy=proxy) if proxy else None
        self._fallen_back = False

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._proxied is not None and not self._fallen_back:
            try:
                return self._proxied.handle_request(request)
            except httpx.ConnectError as exc:
                self._fallen_back = True
                logger.warning("系统代理不可用（%s），出站请求回退直连", exc)
        return self._direct.handle_request(request)

    def close(self) -> None:
        self._direct.close()
        if self._proxied is not None:
            self._proxied.close()


def make_httpx_client(**kwargs) -> httpx.Client:
    """创建带代理回退的 httpx 客户端（用于远端 API 出站调用）。

    用法与 httpx.Client 一致（timeout 等参数透传）；
    回环/本地服务不需要代理，请用 make_local_client。
    """
    headers = dict(kwargs.pop("headers", None) or {})
    # 同 rag/store.py：httpx 0.28 声明 zstd 但无解码器，远端回 zstd 时挂起
    headers.setdefault("Accept-Encoding", "gzip, deflate")
    return httpx.Client(
        transport=ProxyFallbackTransport(),
        trust_env=False,
        headers=headers,
        **kwargs,
    )


class LoopbackTransport(httpx.BaseTransport):
    """本机回环传输：localhost 优先 IPv4，连不上再兜底 IPv6。

    2026-12-22 实测（Windows）：``localhost`` 先解析到 ``::1``；回环 IPv6
    端口无人监听时 connect 要被系统拖约 2s 才失败，httpcore 逐地址串行
    尝试且各自吃满 connect timeout——OpenSearch 未就绪时一次探活要 ~4.1s
    （前端 4s 超时直接判成「无法连接后端服务」），就绪后每次新建客户端
    也要白等 2s 才切到 127.0.0.1。这里对 localhost 先绑 IPv4
    （local_address="0.0.0.0"，getaddrinfo 只剩 IPv4）并把 connect 压到
    ≤0.5s（本机监听由内核即时 accept，0.5s 足够）；失败再绑 IPv6
    （local_address="::"）兜底只监听 ::1 的服务。非 localhost 主机与
    IPv6 字面量仍走默认双栈传输。
    """

    _LOCAL_CONNECT_TIMEOUT_S = 0.5

    def __init__(self) -> None:
        self._ipv4 = httpx.HTTPTransport(local_address="0.0.0.0")
        self._ipv6 = httpx.HTTPTransport(local_address="::")
        self._default = httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        if host != "localhost" and not host.endswith(".localhost"):
            return self._default.handle_request(request)
        extensions = dict(request.extensions)
        timeout = dict(extensions.get("timeout") or {})
        if timeout:
            raw_connect = timeout.get("connect")
            timeout["connect"] = (
                self._LOCAL_CONNECT_TIMEOUT_S
                if raw_connect is None
                else min(float(raw_connect), self._LOCAL_CONNECT_TIMEOUT_S)
            )
            extensions["timeout"] = timeout
            request.extensions = extensions
        try:
            return self._ipv4.handle_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout) as first_exc:
            try:
                return self._ipv6.handle_request(request)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # 两边都不通时保留 IPv4 首试的错误（通常是 "timed out"），
                # 不暴露 IPv6 兜底传输的 getaddrinfo 细节。
                raise first_exc

    def close(self) -> None:
        self._ipv4.close()
        self._ipv6.close()
        self._default.close()


def make_local_client(**kwargs) -> httpx.Client:
    """本地/回环服务客户端：完全不读系统代理。

    OpenSearch / SearXNG 等本机服务若走系统代理（Clash 在运行时会把
    localhost 请求也转发），会得到 502/连接失败；这里显式直连，并经
    LoopbackTransport 避免 Windows 上 localhost 的 ::1 2s 拒绝延迟。
    """
    headers = dict(kwargs.pop("headers", None) or {})
    headers.setdefault("Accept-Encoding", "gzip, deflate")
    transport = kwargs.pop("transport", None)
    if transport is None:
        transport = LoopbackTransport()
    return httpx.Client(
        trust_env=False, headers=headers, transport=transport, **kwargs
    )


class AsyncProxyFallbackTransport(httpx.AsyncBaseTransport):
    """ProxyFallbackTransport 的异步版（供 AsyncClient 与异步 SDK 用）。

    2026-09-18 实测教训：LLM SDK（anthropic/openai）自建的 httpx 客户端在
    构造时捕获系统代理（如 127.0.0.1:7890）——Clash 关闭后客户端仍打向
    死代理，所有模型调用报 "Connection error." 且重试无效（客户端不重建）。
    故 chat 模型的同步/异步客户端统一改走本模块的工厂。
    """

    def __init__(self) -> None:
        proxy = system_proxy()
        self._direct = httpx.AsyncHTTPTransport()
        self._proxied = httpx.AsyncHTTPTransport(proxy=proxy) if proxy else None
        self._fallen_back = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._proxied is not None and not self._fallen_back:
            try:
                return await self._proxied.handle_async_request(request)
            except httpx.ConnectError as exc:
                self._fallen_back = True
                logger.warning("系统代理不可用（%s），异步出站请求回退直连", exc)
        return await self._direct.handle_async_request(request)

    async def aclose(self) -> None:
        await self._direct.aclose()
        if self._proxied is not None:
            await self._proxied.aclose()


def make_async_httpx_client(**kwargs) -> httpx.AsyncClient:
    """创建带代理回退的异步 httpx 客户端（异步 SDK 出站调用用）。"""
    headers = dict(kwargs.pop("headers", None) or {})
    headers.setdefault("Accept-Encoding", "gzip, deflate")
    return httpx.AsyncClient(
        transport=AsyncProxyFallbackTransport(),
        trust_env=False,
        headers=headers,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# httpx2 变体：本环境的 anthropic SDK 校验 http_client 必须是 httpx2.Client
# （httpx 的 Client 会被拒收："this SDK uses httpx2"），故单独提供一组。
# ---------------------------------------------------------------------------

try:  # 未安装 httpx2 的环境仅 anthropic 路径受影响
    import httpx2

    class ProxyFallbackTransport2(httpx2.BaseTransport):
        """httpx2 版代理回退传输（anthropic SDK 客户端用）。"""

        def __init__(self) -> None:
            proxy = system_proxy()
            self._direct = httpx2.HTTPTransport(trust_env=False)
            self._proxied = (
                httpx2.HTTPTransport(proxy=proxy, trust_env=False) if proxy else None
            )
            self._fallen_back = False

        def handle_request(self, request: httpx2.Request) -> httpx2.Response:
            if self._proxied is not None and not self._fallen_back:
                try:
                    return self._proxied.handle_request(request)
                except httpx2.ConnectError as exc:
                    self._fallen_back = True
                    logger.warning("系统代理不可用（%s），出站请求回退直连", exc)
            return self._direct.handle_request(request)

        def close(self) -> None:
            self._direct.close()
            if self._proxied is not None:
                self._proxied.close()

    class AsyncProxyFallbackTransport2(httpx2.AsyncBaseTransport):
        """httpx2 版异步代理回退传输。"""

        def __init__(self) -> None:
            proxy = system_proxy()
            self._direct = httpx2.AsyncHTTPTransport(trust_env=False)
            self._proxied = (
                httpx2.AsyncHTTPTransport(proxy=proxy, trust_env=False) if proxy else None
            )
            self._fallen_back = False

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            if self._proxied is not None and not self._fallen_back:
                try:
                    return await self._proxied.handle_async_request(request)
                except httpx2.ConnectError as exc:
                    self._fallen_back = True
                    logger.warning("系统代理不可用（%s），异步出站请求回退直连", exc)
            return await self._direct.handle_async_request(request)

        async def aclose(self) -> None:
            await self._direct.aclose()
            if self._proxied is not None:
                await self._proxied.aclose()

    def make_httpx2_client(**kwargs) -> "httpx2.Client":
        """创建带代理回退的 httpx2 客户端（anthropic SDK 出站调用用）。"""
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("Accept-Encoding", "gzip, deflate")
        return httpx2.Client(
            transport=ProxyFallbackTransport2(),
            trust_env=False,
            headers=headers,
            **kwargs,
        )

    def make_async_httpx2_client(**kwargs) -> "httpx2.AsyncClient":
        """创建带代理回退的 httpx2 异步客户端。"""
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("Accept-Encoding", "gzip, deflate")
        return httpx2.AsyncClient(
            transport=AsyncProxyFallbackTransport2(),
            trust_env=False,
            headers=headers,
            **kwargs,
        )

except ImportError:  # pragma: no cover
    httpx2 = None

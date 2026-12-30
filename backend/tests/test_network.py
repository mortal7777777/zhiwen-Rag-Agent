"""代理回退直连容错（app/network.py）的单元测试。

用本地 HTTPServer 模拟远端 API：系统代理指向必然拒绝连接的端口时，
make_httpx_client 应先试代理（ConnectError）再回退直连成功。
"""

from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
import time

import httpx
import pytest

from app import network
from app.network import make_httpx_client, make_local_client


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def local_server():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_fallback_to_direct_when_proxy_dead(local_server, monkeypatch):
    """系统代理指向无监听端口（如 Clash 未启动）：请求应回退直连成功。"""
    monkeypatch.setattr(
        "app.network.system_proxy", lambda: "http://127.0.0.1:1"
    )
    port = local_server.server_address[1]
    with make_httpx_client(timeout=5) as client:
        resp = client.get(f"http://127.0.0.1:{port}/")
        assert resp.status_code == 200
        # 已回退后（进程内不再走代理）第二次请求同样成功
        resp2 = client.get(f"http://127.0.0.1:{port}/")
        assert resp2.status_code == 200


def test_direct_when_no_proxy(local_server, monkeypatch):
    """无系统代理配置：直接请求成功。"""
    monkeypatch.setattr("app.network.system_proxy", lambda: None)
    port = local_server.server_address[1]
    with make_httpx_client(timeout=5) as client:
        resp = client.get(f"http://127.0.0.1:{port}/")
        assert resp.status_code == 200


def test_proxy_used_when_alive(local_server, monkeypatch):
    """系统代理指向可达端口：请求走代理分支成功。"""
    # 用本地 server 自身充当"代理"（HTTP 代理能转发普通 GET）
    proxy_port = local_server.server_address[1]
    monkeypatch.setattr(
        "app.network.system_proxy", lambda: f"http://127.0.0.1:{proxy_port}"
    )
    port = local_server.server_address[1]
    with make_httpx_client(timeout=5) as client:
        resp = client.get(f"http://127.0.0.1:{port}/")
        assert resp.status_code == 200


def test_proxy_reachable_false_when_refused(monkeypatch):
    """系统代理指向无监听端口（Clash 未启动）：探测应为不可达。"""
    monkeypatch.setattr("app.network.system_proxy", lambda: "http://127.0.0.1:1")
    assert network.proxy_reachable(timeout=0.3) is False


def test_proxy_reachable_true_without_proxy(monkeypatch):
    """未配置代理：返回 True（表达"无需跳过依赖代理的路径"）。"""
    monkeypatch.setattr("app.network.system_proxy", lambda: None)
    assert network.proxy_reachable() is True


def test_proxy_reachable_true_when_listening(local_server, monkeypatch):
    """系统代理端口有监听：探测应为可达。"""
    proxy_port = local_server.server_address[1]
    monkeypatch.setattr(
        "app.network.system_proxy", lambda: f"http://127.0.0.1:{proxy_port}"
    )
    assert network.proxy_reachable(timeout=1.0) is True


# ---------------------------------------------------------------------------
# LoopbackTransport：localhost 优先 IPv4（Windows ::1 拒绝要等 ~2s）
# ---------------------------------------------------------------------------


def test_local_client_reaches_localhost_via_ipv4_quickly(local_server):
    """localhost 访问只监听 127.0.0.1 的服务应直接走 IPv4，不吃 ::1 延迟。"""
    port = local_server.server_address[1]
    started = time.perf_counter()
    with make_local_client(timeout=2.0) as client:
        resp = client.get(f"http://localhost:{port}/")
    elapsed = time.perf_counter() - started
    assert resp.status_code == 200
    # 修复前 Windows 上每次新建客户端先等 ::1 拒绝 ~2s；本机请求实际 <100ms
    assert elapsed < 1.5, f"localhost 请求耗时 {elapsed:.2f}s，疑似又走了 ::1"


class _FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls = 0

    def handle_request(self, request):
        self.calls += 1
        return self.handler(request)

    def close(self):
        pass


def _ok(request):
    return httpx.Response(200, request=request)


def _make_request(url: str) -> httpx.Request:
    request = httpx.Request("GET", url)
    request.extensions["timeout"] = {
        "connect": 2.0,
        "read": 2.0,
        "write": 2.0,
        "pool": 2.0,
    }
    return request


def test_loopback_transport_prefers_ipv4_then_falls_back_ipv6():
    def ipv4_timeout(request):
        raise httpx.ConnectTimeout("ipv4 timeout", request=request)

    transport = network.LoopbackTransport()
    transport._ipv4 = _FakeTransport(ipv4_timeout)
    transport._ipv6 = _FakeTransport(_ok)
    transport._default = _FakeTransport(_ok)

    request = _make_request("http://localhost:9200/_cluster/health")
    resp = transport.handle_request(request)

    assert resp.status_code == 200
    assert transport._ipv4.calls == 1
    assert transport._ipv6.calls == 1
    assert transport._default.calls == 0
    # IPv4 首试 connect 超时被压到 0.5s，避免 2s+2s 拖穿前端 4s 超时
    assert request.extensions["timeout"]["connect"] == 0.5


def test_loopback_transport_keeps_first_error_when_both_families_fail():
    def ipv4_fail(request):
        raise httpx.ConnectTimeout("ipv4 timeout", request=request)

    def ipv6_fail(request):
        raise httpx.ConnectError("ipv6 failed", request=request)

    transport = network.LoopbackTransport()
    transport._ipv4 = _FakeTransport(ipv4_fail)
    transport._ipv6 = _FakeTransport(ipv6_fail)
    transport._default = _FakeTransport(_ok)

    with pytest.raises(httpx.ConnectTimeout, match="ipv4 timeout"):
        transport.handle_request(_make_request("http://localhost:9200/"))


def test_loopback_transport_leaves_non_localhost_on_default():
    transport = network.LoopbackTransport()
    transport._ipv4 = _FakeTransport(_ok)
    transport._ipv6 = _FakeTransport(_ok)
    transport._default = _FakeTransport(_ok)

    request = _make_request("http://[::1]:9200/")
    resp = transport.handle_request(request)

    assert resp.status_code == 200
    assert transport._default.calls == 1
    assert transport._ipv4.calls == 0
    assert request.extensions["timeout"]["connect"] == 2.0

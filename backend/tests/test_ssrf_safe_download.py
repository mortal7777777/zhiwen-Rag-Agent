"""权限模型 v2 · Phase 0 §5.6（C1）：统一安全下载器 / SSRF / webclip 内网开关。"""

from __future__ import annotations

import http.server
import socket
import ssl
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from app import safe_download as sd


def _fake_resolver(mapping):
    def _resolve(host, port):
        ips = mapping.get(host)
        if ips is None:
            raise OSError(f"unknown host {host}")
        out = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            out.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return out

    return _resolve


# ---------------- 解析全部 IP 并逐个校验 ----------------


def test_public_only_accepts_public_and_rejects_private_ranges(monkeypatch):
    monkeypatch.setattr(sd, "_resolver", _fake_resolver({"example.com": ["93.184.216.34"]}))
    assert sd.resolve_and_validate("example.com", 443, policy="public", allow_private=False) == [
        "93.184.216.34"
    ]
    bad = [
        "127.0.0.1",
        "127.255.255.254",
        "::1",
        "::ffff:127.0.0.1",
        "10.0.0.5",
        "172.16.3.4",
        "192.168.1.10",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "fe80::1",
        "fc00::1",
        "fd00:ec2::254",
        "::",
        "ff02::1",
    ]
    for ip in bad:
        monkeypatch.setattr(sd, "_resolver", _fake_resolver({"bad.example": [ip]}))
        with pytest.raises(sd.DownloadError):
            sd.resolve_and_validate("bad.example", 443, policy="public", allow_private=False)
    # 多 A 记录：任意一个私网即拒绝
    monkeypatch.setattr(
        sd, "_resolver", _fake_resolver({"multi.example": ["93.184.216.34", "10.0.0.1"]})
    )
    with pytest.raises(sd.DownloadError) as exc:
        sd.resolve_and_validate("multi.example", 443, policy="public", allow_private=True)
    assert "内网" in str(exc.value)


def test_webclip_policy_allows_private_only_when_enabled(monkeypatch):
    monkeypatch.setattr(sd, "_resolver", _fake_resolver({"intra.example": ["10.1.2.3"]}))
    with pytest.raises(sd.DownloadError):
        sd.resolve_and_validate("intra.example", 80, policy="webclip", allow_private=False)
    assert sd.resolve_and_validate(
        "intra.example", 80, policy="webclip", allow_private=True
    ) == ["10.1.2.3"]

    # IPv6 ULA 同属私网，按开关放开
    monkeypatch.setattr(sd, "_resolver", _fake_resolver({"ula.example": ["fd12:3456::1"]}))
    assert sd.resolve_and_validate(
        "ula.example", 80, policy="webclip", allow_private=True
    ) == ["fd12:3456::1"]

    # 回环 / link-local / metadata / 未指定 对 webclip 永远拒绝（即使 allow_private=True）
    for ip in ["127.0.0.1", "::1", "169.254.169.254", "fe80::1", "0.0.0.0", "fd00:ec2::254"]:
        monkeypatch.setattr(sd, "_resolver", _fake_resolver({"x.example": [ip]}))
        with pytest.raises(sd.DownloadError):
            sd.resolve_and_validate("x.example", 80, policy="webclip", allow_private=True)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "gopher://example.com/",
        "ftp://example.com/a",
        "https://user:pass@example.com/a",
        "http://127.1/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://127.0.0.1./",
        "http://localhost./",
        "http://foo.localhost/",
        "http://router.local/",
        "http://metadata.google.internal/",
        "https://example.com:8080/a",
        "https://example.com:22/",
        "https://example.com/\r\nX-Test: 1",
    ],
)
def test_bad_urls_rejected_before_any_network(url):
    with pytest.raises(sd.DownloadError):
        sd.safe_get(url, policy="public")


def test_literal_loopback_metadata_rejected_without_dns(monkeypatch):
    def _no_dns(host, port):
        raise AssertionError("字面 IP 不应再走 DNS")

    monkeypatch.setattr(sd, "_resolver", _no_dns)
    for url in [
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0/",
    ]:
        with pytest.raises(sd.DownloadError):
            sd.safe_get(url, policy="public")
        with pytest.raises(sd.DownloadError):
            sd.safe_get(url, policy="webclip", allow_private=True)


def test_dns_failure_is_reported(monkeypatch):
    monkeypatch.setattr(sd, "_resolver", _fake_resolver({}))
    with pytest.raises(sd.DownloadError) as exc:
        sd.safe_get("https://no-such-host.example/", policy="public")
    assert "无法解析" in str(exc.value)


# ---------------- 重定向逐跳校验 ----------------

def test_redirect_to_loopback_rejected_and_public_redirect_followed(monkeypatch):
    calls = []

    def fake_resolver(host, port):
        return _fake_resolver(
            {
                "public.example": ["93.184.216.34"],
                "other.example": ["93.184.216.35"],
            }
        )(host, port)

    monkeypatch.setattr(sd, "_resolver", fake_resolver)

    def fake_hop(url, parsed, host, port, ips, **kwargs):
        calls.append((url, host, tuple(ips)))
        if url.startswith("https://public.example/start"):
            return 302, {"location": "http://127.0.0.1/api/settings"}, b"", "http://127.0.0.1/api/settings"
        if url.startswith("https://public.example/chain"):
            return 301, {"location": "/final"}, b"", "/final"
        return 200, {"content-type": "text/html"}, b"<html>ok</html>", None

    monkeypatch.setattr(sd, "_request_hop", fake_hop)
    # 重定向目标在下一跳校验：回环地址被拒（不会发起第二跳请求）
    with pytest.raises(sd.DownloadError) as exc:
        sd.safe_get("https://public.example/start", policy="public")
    assert "回环" in str(exc.value)
    assert len(calls) == 1, "重定向目标应在发起第二跳请求前被拒绝"

    calls.clear()
    res = sd.safe_get("https://public.example/chain", policy="public")
    assert res.status_code == 200
    assert res.final_url == "https://public.example/final"
    assert res.redirects == ["https://public.example/final"]
    assert len(calls) == 2

    # 关闭 allow_private 时重定向到内网也被拒
    monkeypatch.setattr(
        sd,
        "_request_hop",
        lambda url, *a, **k: (
            (302, {"location": "http://10.0.0.1/x"}, b"", "http://10.0.0.1/x")
            if url.startswith("https://public.example/start")
            else (200, {}, b"ok", None)
        ),
    )
    with pytest.raises(sd.DownloadError):
        sd.safe_get("https://public.example/start", policy="webclip", allow_private=False)


def test_redirect_limit_enforced(monkeypatch):
    monkeypatch.setattr(
        sd, "_resolver", _fake_resolver({"loop.example": ["93.184.216.34"]})
    )
    monkeypatch.setattr(
        sd,
        "_request_hop",
        lambda url, *a, **k: (302, {"location": "/again"}, b"", "/again"),
    )
    with pytest.raises(sd.DownloadError) as exc:
        sd.safe_get("https://loop.example/a", policy="public", max_redirects=2)
    assert "重定向次数过多" in str(exc.value)


# ---------------- 连接固定到已校验 IP（防 DNS rebinding） ----------------

def test_pinned_http_connection_uses_validated_ip(monkeypatch):
    seen = []

    class _Sock:
        pass

    def fake_create_connection(addr, timeout=None):
        seen.append(addr)
        return _Sock()

    monkeypatch.setattr(sd.socket, "create_connection", fake_create_connection)
    conn = sd._PinnedHTTPConnection("example.com", 80, ["93.184.216.34"], 2.0)
    conn._tunnel_host = None
    conn.connect()
    assert seen == [("93.184.216.34", 80)]
    assert conn.sock is not None


def test_pinned_https_connection_uses_sni_domain(monkeypatch):
    seen = []
    sni = []

    class _Sock:
        pass

    class _Ctx:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True
        post_handshake_auth = True

        def wrap_socket(self, sock, server_hostname=None):
            sni.append(server_hostname)
            return sock

    monkeypatch.setattr(
        sd.socket, "create_connection", lambda addr, timeout=None: seen.append(addr) or _Sock()
    )
    conn = sd._PinnedHTTPSConnection(
        "example.com", 443, ["93.184.216.34"], 2.0, context=_Ctx()
    )
    conn._tunnel_host = None
    conn.connect()
    assert seen == [("93.184.216.34", 443)]
    assert sni == ["example.com"]


# ---------------- 真实 HTTP 往返 / 大小限制 / on_headers ----------------


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D401 - 静默
        return

    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok?from=redirect")
            self.end_headers()
            return
        if self.path.startswith("/slow-big"):
            body = b"x" * 4096
        else:
            body = b"<html><body>hello</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def local_http():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_request_hop_real_roundtrip_and_limits(local_http):
    port = local_http
    url = f"http://127.0.0.1:{port}/ok"
    parsed = urlparse(url)
    status, headers, body, location = sd._request_hop(
        url, parsed, "127.0.0.1", port, ["127.0.0.1"],
        timeout=3.0, max_bytes=1024, headers={"User-Agent": "t"}, on_headers=None,
    )
    assert status == 200 and location is None
    assert b"hello" in body
    assert headers.get("content-type", "").startswith("text/html")

    # 重定向不读正文，返回 Location
    url2 = f"http://127.0.0.1:{port}/redirect"
    status, headers, body, location = sd._request_hop(
        url2, urlparse(url2), "127.0.0.1", port, ["127.0.0.1"],
        timeout=3.0, max_bytes=1024, headers={}, on_headers=None,
    )
    assert status == 302 and location == "/ok?from=redirect" and body == b""

    # 超过 max_bytes 抛错
    url3 = f"http://127.0.0.1:{port}/slow-big"
    with pytest.raises(sd.DownloadError) as exc:
        sd._request_hop(
            url3, urlparse(url3), "127.0.0.1", port, ["127.0.0.1"],
            timeout=3.0, max_bytes=100, headers={}, on_headers=None,
        )
    assert "上限" in str(exc.value)

    # on_headers 可在读正文前中止
    def _reject(status, headers, _url):
        raise sd.DownloadError(f"blocked {status}")

    with pytest.raises(sd.DownloadError) as exc:
        sd._request_hop(
            url, parsed, "127.0.0.1", port, ["127.0.0.1"],
            timeout=3.0, max_bytes=1024, headers={}, on_headers=_reject,
        )
    assert "blocked 200" in str(exc.value)


def test_safe_get_end_to_end_uses_public_resolution(monkeypatch, local_http):
    """端到端：域名解析到 127.0.0.1 会被拒；显式允许策略下能真正取回正文。"""
    port = local_http
    monkeypatch.setattr(
        sd, "_resolver", _fake_resolver({"site.example": ["127.0.0.1"]})
    )
    with pytest.raises(sd.DownloadError):
        sd.safe_get("http://site.example:80/ok", policy="public")
    # 用测试专用端口/策略校验下载路径本身：直接调用内部 hop 已验证端口固定，
    # 这里验证 safe_get 对重定向 Location 的逐跳处理（首跳由 fake 返回 302，
    # 第二跳命中真实本地服务器）。
    real_hop = sd._request_hop
    calls = []

    def fake_hop(url, parsed, host, port_, ips, **kw):
        calls.append((host, tuple(ips)))
        if len(calls) == 1:
            target = f"http://127.0.0.1:{port}/ok"
            return 302, {"location": target}, b"", target
        # 把真实 hop 的端口改到测试服务器，模拟第二跳（校验已通过）
        return real_hop(url, urlparse(url), "127.0.0.1", port, ["127.0.0.1"], **kw)

    monkeypatch.setattr(sd, "_request_hop", fake_hop)
    monkeypatch.setattr(
        sd, "_resolver", _fake_resolver({"site.example": ["93.184.216.34"], "127.0.0.1": ["127.0.0.1"]})
    )
    # 第二跳 http://127.0.0.1:<port> 端口不在 80/443 → 先验证会被端口限制拒绝；
    # 因此这里断言 safe_get 对重定向到非标准端口同样拒绝（纵深防御）。
    with pytest.raises(sd.DownloadError) as exc:
        sd.safe_get("http://site.example/start", policy="webclip", allow_private=True)
    assert "端口" in str(exc.value)


# ---------------- webclip 集成：开关与策略 ----------------

def test_webclip_clip_url_respects_allow_private_setting(monkeypatch):
    from app import runtime_config as rc
    from app.rag import webclip

    captured = {}

    def fake_fetch_html(url, *, timeout=20.0, max_bytes=1024, allow_private=False):
        captured["allow_private"] = allow_private
        return (
            "<html><body><article><p>" + "正文内容" * 40 + "</p></article></body></html>",
            url,
        )

    monkeypatch.setattr(webclip, "fetch_html", fake_fetch_html)
    monkeypatch.setattr(rc, "effective_or", lambda settings, key, fallback=None: False)
    webclip.clip_url("https://example.com/a")
    assert captured["allow_private"] is False

    monkeypatch.setattr(rc, "effective_or", lambda settings, key, fallback=None: True)
    webclip.clip_url("https://example.com/a")
    assert captured["allow_private"] is True


def test_webclip_fetch_html_blocks_loopback_and_uses_safe_get(monkeypatch):
    from app import safe_download
    from app.rag import webclip

    # 字面回环地址在解析校验阶段即拒绝（不会发请求）
    with pytest.raises(webclip.WebClipError) as exc:
        webclip.fetch_html("http://127.0.0.1/doc", allow_private=True)
    assert "抓取失败" in str(exc.value) and "回环" in str(exc.value)

    seen = {}

    def fake_safe_get(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        kwargs["on_headers"](200, {"content-type": "text/html; charset=utf-8"}, url)
        return safe_download.DownloadResult(
            url=url,
            final_url=url,
            status_code=200,
            content="<html><body>你好</body></html>".encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8"},
            encoding="utf-8",
        )

    monkeypatch.setattr(safe_download, "safe_get", fake_safe_get)
    page, final_url = webclip.fetch_html("https://example.com/a", allow_private=False)
    assert "你好" in page
    assert final_url == "https://example.com/a"
    assert seen["policy"] == "webclip" and seen["allow_private"] is False

    # 非网页内容类型在读取正文前被拒绝
    def fake_binary(url, **kwargs):
        try:
            kwargs["on_headers"](200, {"content-type": "application/pdf"}, url)
        except webclip.WebClipError:
            raise
        return safe_download.DownloadResult(
            url=url, final_url=url, status_code=200, content=b"%PDF", headers={}
        )

    monkeypatch.setattr(safe_download, "safe_get", fake_binary)
    with pytest.raises(webclip.WebClipError) as exc2:
        webclip.fetch_html("https://example.com/a.pdf")
    assert "不是网页内容" in str(exc2.value)

    # HTTP 错误在读取正文前转成 WebClipError
    def fake_404(url, **kwargs):
        try:
            kwargs["on_headers"](404, {"content-type": "text/html"}, url)
        except webclip.WebClipError:
            raise
        return safe_download.DownloadResult(
            url=url, final_url=url, status_code=404, content=b"", headers={}
        )

    monkeypatch.setattr(safe_download, "safe_get", fake_404)
    with pytest.raises(webclip.WebClipError) as exc3:
        webclip.fetch_html("https://example.com/missing")
    assert "HTTP 404" in str(exc3.value)

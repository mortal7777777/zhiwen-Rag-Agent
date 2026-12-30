"""目录选择器本机校验：直连回环 / nginx 反代 / 公网伪造三种来源。"""

from starlette.requests import Request

from app.api.fs import _client_is_local


def _req(client_host: str, headers: dict | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/fs/browse",
            "headers": raw,
            "client": (client_host, 12345),
        }
    )


def test_loopback_client_allowed():
    assert _client_is_local(_req("127.0.0.1"))
    assert _client_is_local(_req("::1"))
    assert _client_is_local(_req("localhost"))


def test_nginx_private_peer_trusts_loopback_x_real_ip():
    assert _client_is_local(_req("172.18.0.5", {"X-Real-IP": "127.0.0.1"}))
    assert _client_is_local(_req("172.18.0.5", {"X-Real-IP": "::1"}))


def test_private_peer_without_loopback_source_denied():
    assert not _client_is_local(_req("172.18.0.5"))
    assert not _client_is_local(_req("172.18.0.5", {"X-Real-IP": "8.8.8.8"}))


def test_public_peer_cannot_spoof_x_real_ip():
    assert not _client_is_local(_req("8.8.8.8", {"X-Real-IP": "127.0.0.1"}))


def test_require_local_or_token_requires_token_not_loopback():
    """C3：loopback 不再可信——没有有效令牌一律 401，带令牌任意来源放行。"""
    import pytest
    from fastapi import HTTPException

    from app import api_auth
    from app.api.fs import require_local_or_token

    for host in ("127.0.0.1", "192.168.1.50"):
        with pytest.raises(HTTPException) as exc:
            require_local_or_token(_req(host))
        assert exc.value.status_code == 401

    token = api_auth.get_active_token()
    assert token
    headers = {"Authorization": f"Bearer {token}"}
    require_local_or_token(_req("127.0.0.1", headers))
    require_local_or_token(_req("192.168.1.50", headers))
    with pytest.raises(HTTPException) as exc:
        require_local_or_token(_req("127.0.0.1", {"Authorization": "Bearer wrong"}))
    assert exc.value.status_code == 401


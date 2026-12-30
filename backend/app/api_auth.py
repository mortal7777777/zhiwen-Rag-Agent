"""全局 API Token 认证（权限模型 v2 · C3：默认开启）。

默认行为（2026-12-22 起）：
- 中间件**始终启用**，覆盖除 `/api/livez`、`/api/readyz` 外的全部 `/api/*`
  （含 GET / SSE / 导出 / 提示词 / 扩展 / agent 控制）；
- 令牌来源优先级：
  1. `ZHIWEN_API_TOKEN` 环境变量（显式覆盖；桌面端由 Electron 主进程每次启动
     生成内存随机令牌后通过该环境变量注入后端）；
  2. `data_dir/.api_token` 文件（Web/CLI 形态）：不存在时首次启动自动生成
     `secrets.token_urlsafe(32)` 并写盘（收紧 ACL），日志打印一次；
- 拿不到令牌时 fail-closed（401），不再退化为“仅限本机 / 无认证”。

为什么是纯 ASGI 中间件而不是 BaseHTTPMiddleware：Agent SSE 是长连接流式
响应，BaseHTTPMiddleware 的响应包装在流式/取消场景有历史坑；纯 ASGI 只在
请求进入时检查一次，响应（含 SSE 流）零开销透传。

令牌来源请求头：`Authorization: Bearer <token>`（标准）或
`X-Zhiwen-Token: <token>`（curl/脚本便捷）。比较用 hmac.compare_digest。
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
from pathlib import Path

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

API_TOKEN_EXEMPT_PATHS = frozenset({"/api/livez", "/api/readyz"})
API_TOKEN_FILENAME = ".api_token"

_state_lock = threading.Lock()
_state: dict = {"token": "", "source": "", "file": "", "initialized": False}


def _env_token() -> str:
    return os.environ.get("ZHIWEN_API_TOKEN", "").strip()


def _data_dir(settings=None) -> Path:
    if settings is None:
        from .config import get_settings

        settings = get_settings()
    try:
        from .runtime_config import effective

        value = effective(settings, "data_dir")
    except Exception:  # noqa: BLE001
        value = getattr(settings, "data_dir", None)
    if value:
        return Path(str(value)).expanduser().resolve()
    from .config import PROJECT_ROOT

    return (PROJECT_ROOT / "data").resolve()


def _tighten_permissions(path: Path) -> None:
    """尽量收紧令牌文件权限：POSIX 0600；Windows 去掉继承并只授权当前用户。"""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if os.name == "nt":
        try:
            import getpass
            import subprocess

            user = getpass.getuser()
            subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    f"/grant:r",
                    f"{user}:F",
                ],
                capture_output=True,
                timeout=15,
            )
        except Exception:  # noqa: BLE001 - 权限收紧失败不影响启动（文件仍受目录权限保护）
            pass


def init_api_token(settings=None) -> dict:
    """启动时解析令牌（env 覆盖 > 文件复用 > 首次生成并写盘）。"""
    env = _env_token()
    if env:
        with _state_lock:
            _state.update(token=env, source="env", file="", initialized=True)
        return {"token": env, "source": "env", "file": "", "generated": False}
    data_dir = _data_dir(settings)
    token_file = data_dir / API_TOKEN_FILENAME
    token = ""
    if token_file.is_file():
        try:
            token = token_file.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
    generated = False
    if not token:
        data_dir.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(32)
        token_file.write_text(token + "\n", encoding="utf-8")
        _tighten_permissions(token_file)
        generated = True
    with _state_lock:
        _state.update(
            token=token,
            source="generated" if generated else "file",
            file=str(token_file),
            initialized=True,
        )
    return {
        "token": token,
        "source": "generated" if generated else "file",
        "file": str(token_file),
        "generated": generated,
    }


def reset_api_token_state() -> None:
    """清空进程内令牌状态（测试/重新初始化用）。"""
    with _state_lock:
        _state.update(token="", source="", file="", initialized=False)


def get_active_token(settings=None) -> str:
    """当前生效的 API Token（中间件/路由守卫每次请求读取，支持运行时变化）。"""
    env = _env_token()
    if env:
        return env
    with _state_lock:
        if _state.get("initialized") and _state.get("token"):
            return str(_state["token"])
    try:
        return str(init_api_token(settings).get("token") or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("初始化 API Token 失败：%s", exc)
        return ""


def get_api_token_info() -> dict:
    """令牌元信息（不返回令牌本身）：来源与文件路径。"""
    env = _env_token()
    if env:
        return {"source": "env", "file": "", "configured": True}
    with _state_lock:
        return {
            "source": str(_state.get("source") or ""),
            "file": str(_state.get("file") or ""),
            "configured": bool(_state.get("token")),
        }


def _header_value(headers, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
        if value:
            return str(value).strip()
    except Exception:  # noqa: BLE001
        pass
    lowered = name.lower()
    try:
        items = headers.items()
    except Exception:  # noqa: BLE001
        return ""
    try:
        for key, value in items:
            if str(key).lower() == lowered:
                return str(value).strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def extract_request_tokens(headers) -> list[str]:
    """从请求头取全部候选令牌：Authorization: Bearer 与 X-Zhiwen-Token。"""
    tokens: list[str] = []
    auth = _header_value(headers, "authorization")
    if auth:
        parts = auth.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            value = parts[1].strip()
            if value:
                tokens.append(value)
    custom = _header_value(headers, "x-zhiwen-token")
    if custom:
        tokens.append(custom)
    return tokens


def extract_request_token(headers) -> str:
    """从请求头取令牌：Authorization: Bearer 优先，其次 X-Zhiwen-Token。"""
    tokens = extract_request_tokens(headers)
    return tokens[0] if tokens else ""


def token_matches(candidate: str, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return hmac.compare_digest(
        candidate.encode("utf-8"), expected.encode("utf-8")
    )


def token_matches_request(request, token: str) -> bool:
    headers = getattr(request, "headers", None)
    return any(token_matches(c, token) for c in extract_request_tokens(headers))


class ApiTokenMiddleware:
    """校验全局 API Token；未匹配（或未配置令牌）返回 401。"""

    def __init__(
        self,
        app: ASGIApp,
        token: str | None = None,
        exempt_paths: frozenset[str] = API_TOKEN_EXEMPT_PATHS,
        token_provider=None,
    ) -> None:
        self.app = app
        self.token = (token or "").encode("utf-8")
        self.exempt_paths = frozenset(exempt_paths)
        self.token_provider = token_provider

    def _expected_token(self) -> bytes:
        if self.token_provider is not None:
            try:
                return str(self.token_provider() or "").encode("utf-8")
            except Exception:  # noqa: BLE001
                return b""
        return self.token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        if (
            not path.startswith("/api/")
            or path in self.exempt_paths
            or scope.get("method") == "OPTIONS"
        ):
            await self.app(scope, receive, send)
            return
        if self._token_ok(scope):
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            status_code=401,
            content={"detail": "未授权：缺少或错误的 API Token"},
            headers={"X-Zhiwen-Unauthorized": "api-token"},
        )
        await response(scope, receive, send)

    def _token_ok(self, scope: Scope) -> bool:
        expected = self._expected_token()
        if not expected:
            return False  # fail-closed：拿不到令牌不放行
        headers = scope.get("headers") or []
        candidates: list[bytes] = []
        for key, value in headers:
            if key == b"authorization":
                parts = value.split(None, 1)
                if len(parts) == 2 and parts[0].lower() == b"bearer":
                    token = parts[1].strip()
                    if token:
                        candidates.append(token)
            elif key == b"x-zhiwen-token":
                token = value.strip()
                if token:
                    candidates.append(token)
        return any(hmac.compare_digest(token, expected) for token in candidates)

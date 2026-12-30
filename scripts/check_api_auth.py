#!/usr/bin/env python3
"""守门：管理 API 鉴权收敛（权限模型 v2 · C3，2026-12-22）。

检查项：
1. 后端必须**无条件**挂载 ApiTokenMiddleware（不得再被 `if settings.api_token` 包裹）；
2. 除 /api/livez、/api/readyz 外，全部 /api/* 路由在无令牌（含 loopback 来源）时
   必须返回 401——通过真实挂载的 app + TestClient 逐路由探活验证（中间件在
   handler 之前拒绝，不会执行任何业务副作用）；
3. 探针路径必须放行（不返回 401）；
4. require_local_or_token 不再把 loopback 当可信（无令牌的 loopback 请求 401）。

CI（.github/workflows/ci.yml）与 pre-commit 都跑。
"""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
MAIN_PY = BACKEND / "app" / "main.py"

EXEMPT = {"/api/livez", "/api/readyz"}


def _check_middleware_unconditional() -> list[str]:
    problems: list[str] = []
    src = MAIN_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    has_middleware = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "add_middleware" and node.args:
                first = node.args[0]
                name = getattr(first, "id", "") or getattr(first, "attr", "")
                if name == "ApiTokenMiddleware":
                    has_middleware = True
    if not has_middleware:
        problems.append("main.py 未挂载 ApiTokenMiddleware")
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test_src = ast.get_source_segment(src, node.test) or ""
            body_src = "\n".join(
                (ast.get_source_segment(src, stmt) or "") for stmt in node.body
            )
            if "ApiTokenMiddleware" in body_src and "api_token" in test_src:
                problems.append(
                    f"main.py:{node.lineno} ApiTokenMiddleware 仍被条件包裹（默认必须开启）"
                )
    return problems


def _check_routes() -> list[str]:
    problems: list[str] = []
    sys.path.insert(0, str(BACKEND))
    os.environ.setdefault("ZHIWEN_API_TOKEN", "guard-check-token")
    os.environ.setdefault("ZHIWEN_SUPERVISE_EXTENSIONS", "0")
    from fastapi.testclient import TestClient

    from app.main import app

    middleware_names = [
        getattr(m, "cls", None).__name__
        if getattr(m, "cls", None) is not None
        else type(m).__name__
        for m in getattr(app, "user_middleware", [])
    ]
    if "ApiTokenMiddleware" not in middleware_names:
        problems.append(f"app.user_middleware 缺少 ApiTokenMiddleware：{middleware_names}")

    client = TestClient(app, raise_server_exceptions=False)
    # 路由枚举走 OpenAPI（FastAPI 新版本 app.routes 里的 include_router 是惰性
    # _IncludedRouter，直接遍历拿不到子路由）；openapi 关闭时回退递归收集。
    paths_methods: dict[str, set[str]] = {}
    try:
        schema = app.openapi()
        for path, ops in (schema.get("paths") or {}).items():
            if not str(path).startswith("/api/"):
                continue
            methods = {
                m.upper()
                for m in (ops or {})
                if m.upper() in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD")
            }
            paths_methods.setdefault(path, set()).update(methods)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"读取 OpenAPI 路由表失败：{exc}")
    if not paths_methods:
        problems.append("未枚举到任何 /api/* 路由（守门失效）")
    scanned = 0
    for path in sorted(paths_methods):
        if path in EXEMPT:
            continue
        methods = sorted(paths_methods[path])
        url = re.sub(r"\{[^}]+\}", "x", path)
        for method in methods:
            if method in ("OPTIONS", "HEAD"):
                continue
            scanned += 1
            try:
                resp = client.request(
                    method, url, headers={"Authorization": ""}, follow_redirects=False
                )
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{method} {path} 探测异常：{exc}")
                continue
            if resp.status_code != 401:
                problems.append(
                    f"{method} {path} 未受令牌保护：无令牌返回 {resp.status_code}"
                )
    for exempt_path in sorted(EXEMPT):
        try:
            resp = client.get(exempt_path, headers={"Authorization": ""})
        except Exception as exc:  # noqa: BLE001
            problems.append(f"探针 {exempt_path} 异常：{exc}")
            continue
        if resp.status_code == 401:
            problems.append(f"探针 {exempt_path} 被错误拦截（401）")
    print(f"[check_api_auth] 扫描 {scanned} 个 /api/* 路由（探针豁免 {len(EXEMPT)} 个）")
    return problems


def _check_no_loopback_trust() -> list[str]:
    problems: list[str] = []
    sys.path.insert(0, str(BACKEND))
    os.environ.setdefault("ZHIWEN_API_TOKEN", "guard-check-token")
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api.fs import require_local_or_token

    try:
        require_local_or_token(
            SimpleNamespace(
                client=SimpleNamespace(host="127.0.0.1"), headers={}
            )
        )
        problems.append("require_local_or_token 仍把 loopback 无令牌请求当可信")
    except HTTPException as exc:
        if exc.status_code != 401:
            problems.append(f"require_local_or_token 无令牌应 401，实际 {exc.status_code}")
    return problems


def main() -> int:
    problems = (
        _check_middleware_unconditional()
        + _check_routes()
        + _check_no_loopback_trust()
    )
    if problems:
        print("[check_api_auth] 发现鉴权守门问题：")
        for item in problems:
            print(f"  - {item}")
        return 1
    print("[check_api_auth] OK：全部 /api/*（除探针）均受默认开启的 API Token 保护")
    return 0


if __name__ == "__main__":
    sys.exit(main())

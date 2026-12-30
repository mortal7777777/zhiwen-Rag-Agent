"""诊断包（C1）：打包脱敏后的应用版本、健康检查、自检、日志尾部与最近运行摘要。

安全边界：
- 设置导出只用 `/api/settings/export` 的默认脱敏口径（key 只留后 4 位）；
- 日志与字符串统一过 `sanitize_text`：先替换当前进程/配置里的真实密钥值，
  再按常见形态（Bearer / api_key= / sk-xxx / x-opencode-session）打码；
- 最近运行只给用量/延迟/状态等摘要，不含问题正文、回答正文与工具入参。
"""

from __future__ import annotations

import json
import os
import platform
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import get_settings

GITHUB_REPO = "mortal7777777/zhiwen-Rag-Agent"
GITHUB_ISSUES_URL = f"https://github.com/{GITHUB_REPO}/issues"

# 先按已知真实值替换，再按形态兜底
_SECRET_VALUE_PATTERNS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/=]{6,}"), r"\1***"),
    (
        re.compile(
            r"(?i)((?:x-api-key|api[_-]?key|access[_-]?token|auth[_-]?token|"
            r"x-opencode-session|secret|password|authorization|token)\s*[:=]\s*[\"']?)"
            r"([^\s\"',;}{]{4,})"
        ),
        r"\1***",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "sk-***"),
)


def _is_secret_name(name: str) -> bool:
    text = str(name or "").lower()
    return any(
        part in text
        for part in (
            "api_key",
            "apikey",
            "token",
            "secret",
            "password",
            "passwd",
            "credential",
        )
    )


def collect_secrets(settings=None) -> list[str]:
    """收集当前环境 / 配置 / 运行时覆盖项里的真实密钥值（用于日志替换）。"""
    if settings is None:
        settings = get_settings()
    values: set[str] = set()
    try:
        for key, value in os.environ.items():
            if isinstance(value, str) and len(value) >= 6 and _is_secret_name(key):
                values.add(value)
    except Exception:  # noqa: BLE001 - 环境读取失败不影响诊断
        pass
    try:
        for name in dir(settings):
            if not _is_secret_name(name):
                continue
            value = getattr(settings, name, None)
            if isinstance(value, str) and len(value) >= 6:
                values.add(value)
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import runtime_config as rc

        overrides = rc.get_overrides()

        def walk(obj: Any, key: str = "") -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    name = str(k)
                    if _is_secret_name(name):
                        if isinstance(v, str) and len(v) >= 4:
                            values.add(v)
                        elif isinstance(v, dict):
                            for vv in v.values():
                                if isinstance(vv, str) and len(vv) >= 4:
                                    values.add(vv)
                    else:
                        walk(v, name)
            elif isinstance(obj, list):
                for item in obj:
                    walk(item, key)
            elif isinstance(obj, str) and _is_secret_name(key) and len(obj) >= 6:
                values.add(obj)

        walk(overrides)
    except Exception:  # noqa: BLE001
        pass
    # 长值优先替换，避免短值先命中长值的一部分
    return sorted((v for v in values if v), key=len, reverse=True)


def sanitize_text(text: Any, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """替换已知密钥值 + 按常见密钥形态打码。"""
    value = str(text if text is not None else "")
    for secret in secrets or ():
        if secret and secret in value:
            value = value.replace(secret, "***")
    for pattern, replacement in _SECRET_VALUE_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def sanitize_obj(obj: Any, secrets: list[str] | tuple[str, ...] = (), depth: int = 0) -> Any:
    """递归清洗字符串值（限制深度与体量，避免诊断包失控）。"""
    if depth > 8:
        return "…"
    if isinstance(obj, str):
        return sanitize_text(obj[:8000], secrets)
    if isinstance(obj, dict):
        out = {}
        for key, value in list(obj.items())[:200]:
            out[sanitize_text(key, secrets)] = sanitize_obj(value, secrets, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [sanitize_obj(item, secrets, depth + 1) for item in list(obj)[:200]]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, datetime):
        return obj.isoformat(timespec="seconds")
    return sanitize_text(str(obj)[:2000], secrets)


def read_log_tail(
    path: Path,
    *,
    max_lines: int = 160,
    max_bytes: int = 200_000,
    max_chars: int = 60_000,
) -> dict | None:
    """读取日志文件尾部（不整文件加载，返回脱敏前原始文本行）。"""
    file_path = Path(path)
    if not file_path.is_file():
        return None
    try:
        size = file_path.stat().st_size
        start = max(0, size - max_bytes)
        with file_path.open("rb") as handle:
            handle.seek(start)
            raw = handle.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # 首行可能是被截断的半行
        truncated = start > 0 or len(lines) > max_lines
        lines = lines[-max_lines:]
        joined = "\n".join(lines)
        if len(joined) > max_chars:
            joined = joined[-max_chars:]
            truncated = True
        return {
            "file": file_path.name,
            "size": size,
            "truncated": truncated,
            "lines": joined.splitlines(),
        }
    except Exception as exc:  # noqa: BLE001 - 日志读取失败不拖垮诊断包
        return {"file": file_path.name, "error": str(exc)[:200], "lines": []}


def read_backend_logs() -> list[dict]:
    """后端应用日志 + uvicorn 输出日志尾部（存在才收）。"""
    from . import logging_config

    candidates: list[tuple[str, Path]] = [
        ("backend/logs/app.log", Path(logging_config.LOG_DIR) / "app.log"),
        ("backend/uvicorn.err.log", Path(logging_config.BACKEND_ROOT) / "uvicorn.err.log"),
        ("backend/uvicorn.out.log", Path(logging_config.BACKEND_ROOT) / "uvicorn.out.log"),
    ]
    out: list[dict] = []
    for label, path in candidates:
        tail = read_log_tail(path)
        if tail is None:
            continue
        tail["file"] = label
        out.append(tail)
    return out


def recent_run_summaries(db, limit: int = 10) -> list[dict]:
    """最近运行摘要（延迟 / 状态 / 用量 / 工具调用数，不含问题与回答正文）。"""
    if db is None:
        return []
    try:
        from .db import repository as repo

        rows = repo.list_agent_runs(db, limit=limit)
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for row in rows or []:
        usage = row.get("token_usage")
        if isinstance(usage, str):
            try:
                usage = json.loads(usage)
            except Exception:  # noqa: BLE001
                usage = {}
        if not isinstance(usage, dict):
            usage = {}
        calls = usage.get("calls") if isinstance(usage.get("calls"), list) else []
        trace = row.get("tool_trace")
        created = row.get("created_at")
        if isinstance(created, datetime):
            created = created.isoformat(timespec="seconds")
        out.append(
            {
                "id": row.get("id"),
                "conversation_id": row.get("conversation_id"),
                "status": row.get("status") or "ok",
                "latency_ms": int(row.get("latency_ms") or 0),
                "answer_len": int(row.get("answer_len") or 0),
                "tool_calls": len(trace) if isinstance(trace, list) else 0,
                "created_at": created,
                "error": str(row.get("error") or "")[:300],
                "usage": {
                    "model": usage.get("model"),
                    "llm_calls": usage.get("llm_calls") or len(calls),
                    "input_tokens": usage.get("prompt_tokens") or usage.get("input_tokens"),
                    "output_tokens": usage.get("completion_tokens") or usage.get("output_tokens"),
                    "cache_hit_tokens": usage.get("cache_hit_tokens"),
                    "cache_miss_tokens": usage.get("cache_miss_tokens"),
                },
            }
        )
    return out


def _settings_export_masked(db) -> dict:
    if db is None:
        return {
            "version": get_settings().version,
            "overrides": {},
            "note": "database_unavailable",
        }
    try:
        from .api.settings import export_settings

        return export_settings(include_keys=0, db=db)
    except Exception as exc:  # noqa: BLE001
        return {
            "version": get_settings().version,
            "overrides": {},
            "error": str(exc)[:200],
        }


def _clean_desktop(raw: Any, secrets: list[str]) -> dict | None:
    if not isinstance(raw, dict):
        return None
    logs = []
    for item in (raw.get("logs") or [])[:5]:
        if not isinstance(item, dict):
            continue
        lines = item.get("lines") if isinstance(item.get("lines"), list) else []
        clean_lines = [
            sanitize_text(str(line)[:500], secrets)
            for line in lines[-160:]
            if str(line).strip()
        ]
        logs.append(
            {
                "name": sanitize_text(str(item.get("name") or ""), secrets)[:120],
                "size": item.get("size") if isinstance(item.get("size"), (int, float)) else None,
                "truncated": bool(item.get("truncated")),
                "lines": clean_lines,
            }
        )
    return {
        "environment": sanitize_text(str(raw.get("environment") or "unknown"), secrets)[:40],
        "version": sanitize_text(str(raw.get("version") or ""), secrets)[:80],
        "platform": sanitize_text(str(raw.get("platform") or ""), secrets)[:160],
        "logs": logs,
    }


def build_diagnostics(db=None, service=None, desktop: dict | None = None) -> dict:
    """组装诊断包（已脱敏）。任何子检查失败都降级为 error 字段而不抛出。"""
    settings = get_settings()
    secrets = collect_secrets(settings)

    try:
        from .api.health import health as health_payload

        health = health_payload(deep=True)
    except Exception as exc:  # noqa: BLE001
        health = {"status": "error", "error": str(exc)[:300]}

    try:
        from .doctor import run_doctor

        doctor = run_doctor(settings, service, db=db)
    except Exception as exc:  # noqa: BLE001
        doctor = {"status": "error", "error": str(exc)[:300], "checks": []}

    backend_label = "sqlite"
    try:
        if getattr(settings, "db_backend", ""):
            backend_label = str(settings.db_backend)
        elif getattr(settings, "mysql_url", ""):
            backend_label = "mysql"
    except Exception:  # noqa: BLE001
        pass

    payload = {
        "schema": 1,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "app": {"name": settings.app_name, "version": settings.version},
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "db_backend": backend_label,
        },
        "health": health,
        "doctor": doctor,
        "settings": _settings_export_masked(db),
        "recent_runs": recent_run_summaries(db, limit=10),
        "logs": {"backend": read_backend_logs()},
        "desktop": _clean_desktop(desktop, secrets),
        "github_issues": GITHUB_ISSUES_URL,
    }
    return sanitize_obj(payload, secrets)

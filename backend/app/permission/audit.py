"""权限决定审计（权限模型 v2 · Phase 0 §5.7）。

- 每次权限决定（自动放行 / 用户批准 / 用户拒绝 / 计划模式拦截 / 硬边界拒绝 /
  hook 拒绝）追加一行 JSON 到 `{meta_dir}/audit/YYYY-MM-DD.jsonl`；
- 决策字段同时写入 `tool_trace` entry（随 agent_runs 落库，不进消息链）；
- 脱敏：`write_file`/编辑类只存内容哈希与长度（不落正文），命令原文保留（未展开），
  路径保留；其它参数截断；
- 拒绝动作也记录（审计范围含被拒决策；但回滚不包含被拒绝动作）；
- 保留期：`maintenance.apply_retention` 按 `retention_traces_days` 清理本目录。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_DATE_FMT = "%Y-%m-%d"


def audit_dir(settings) -> Path | None:
    meta = getattr(settings, "meta_dir", None)
    if not meta:
        return None
    try:
        return Path(meta) / "audit"
    except Exception:  # noqa: BLE001
        return None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def sanitize_args(name: str, args: dict | None) -> dict:
    """审计脱敏：不落写文件正文；命令原文保留；其它参数截断为可安全落盘的标量。"""
    raw = args if isinstance(args, dict) else {}
    if name == "write_file":
        content = str(raw.get("content") or "")
        return {
            "path": str(raw.get("path") or ""),
            "content_sha256": _sha256_text(content),
            "content_len": len(content),
        }
    if name == "edit_file":
        old = str(raw.get("old_string") or "")
        new = str(raw.get("new_string") or "")
        return {
            "path": str(raw.get("path") or ""),
            "old_sha256": _sha256_text(old),
            "old_len": len(old),
            "new_sha256": _sha256_text(new),
            "new_len": len(new),
            "replace_all": bool(raw.get("replace_all", False)),
        }
    if name in ("bash", "command_tool", "bash_background"):
        return {
            "command": str(raw.get("command") or "")[:4000],
            "cwd": str(raw.get("cwd") or "")[:500],
        }
    out: dict = {}
    for key, value in raw.items():
        key_text = str(key)[:64]
        if key_text == "content":
            text = str(value or "")
            out["content_sha256"] = _sha256_text(text)
            out["content_len"] = len(text)
        elif isinstance(value, str):
            out[key_text] = value[:300]
        elif isinstance(value, (int, float, bool)) or value is None:
            out[key_text] = value
        else:
            try:
                out[key_text] = json.dumps(value, ensure_ascii=False)[:300]
            except Exception:  # noqa: BLE001
                out[key_text] = str(value)[:300]
    return out


def record_decision(
    settings,
    *,
    tool: str,
    decision: str,
    policy_source: str = "",
    risk: str = "normal",
    reason: str = "",
    call_id: str = "",
    conversation_id=None,
    args: dict | None = None,
    extra: dict | None = None,
) -> dict | None:
    """写一条权限决定审计（失败只记日志，绝不影响工具执行）。"""
    entry = {
        "ts": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "tool": str(tool or ""),
        "call_id": str(call_id or ""),
        "conversation_id": conversation_id,
        "decision": str(decision or ""),
        "policy_source": str(policy_source or ""),
        "risk": str(risk or "normal"),
        "reason": str(reason or "")[:300],
        "args": sanitize_args(str(tool or ""), args),
    }
    if isinstance(extra, dict):
        for key, value in extra.items():
            if value is not None:
                entry[str(key)] = value
    directory = audit_dir(settings)
    if directory is None:
        return entry
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{datetime.now().strftime(_DATE_FMT)}.jsonl"
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _lock:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception as exc:  # noqa: BLE001
        logger.debug("写权限审计失败：%s", exc)
    return entry


def recent_decisions(
    settings,
    limit: int = 50,
    *,
    decision: str = "",
    tool: str = "",
    policy_source: str = "",
    conversation_id=None,
    max_scan: int = 5000,
) -> list[dict]:
    """读取最近 N 条权限决定审计（最新在前；跨日 JSONL 倒序读取，失败返回 []）。

    可选过滤：decision（allow/ask/deny）、tool（工具名，前缀匹配）、
    policy_source（精确/前缀匹配）、conversation_id。过滤在读取后应用，
    最多扫描 max_scan 条避免大目录全量读入。
    """
    directory = audit_dir(settings)
    if directory is None or not directory.is_dir():
        return []
    try:
        limit = max(1, min(500, int(limit or 50)))
    except (TypeError, ValueError):
        limit = 50
    want_decision = str(decision or "").strip().lower()
    want_tool = str(tool or "").strip().lower()
    want_source = str(policy_source or "").strip().lower()
    want_conv = conversation_id
    out: list[dict] = []
    scanned = 0
    try:
        files = sorted(directory.glob("*.jsonl"), reverse=True)
    except OSError:
        return []
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if scanned >= max_scan:
                return out
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(item, dict):
                continue
            scanned += 1
            if want_decision and str(item.get("decision") or "").lower() != want_decision:
                continue
            if want_tool and not str(item.get("tool") or "").lower().startswith(want_tool):
                continue
            if want_source and str(item.get("policy_source") or "").lower() != want_source:
                continue
            if want_conv is not None and str(item.get("conversation_id")) != str(want_conv):
                continue
            out.append(item)
            if len(out) >= limit:
                return out
    return out


def purge_audit(
    settings,
    days: int,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict:
    """清理超过保留天数的审计 JSONL（按文件名日期判定）。"""
    directory = audit_dir(settings)
    if directory is None or not directory.is_dir() or days <= 0:
        return {"days": int(days or 0), "files": 0, "bytes": 0}
    now = now or datetime.now()
    cutoff = (now - timedelta(days=days)).date()
    files = 0
    total = 0
    for entry in directory.glob("*.jsonl"):
        stem = entry.stem
        try:
            day = datetime.strptime(stem, _DATE_FMT).date()
        except ValueError:
            continue
        if day >= cutoff:
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            continue
        files += 1
        total += size
        if not dry_run:
            try:
                entry.unlink()
            except OSError:
                continue
    return {"days": int(days), "files": files, "bytes": total}

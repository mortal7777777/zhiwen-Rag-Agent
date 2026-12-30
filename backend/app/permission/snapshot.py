"""工作区写入前快照（pre-image，权限模型 v2 · Phase 0 §5.7）。

- 覆盖已有文件前把原内容备份到 `{meta_dir}/workspace_backup/<workspace_hash>/<相对路径>`，
  位于工作区外、受控制面路径保护（agent 的文件/命令工具改不到）；
- 仅覆盖已有普通文件时快照（新建文件无需 pre-image）；
- 跳过 `node_modules` / `.git` / `.venv` / `venv` / `__pycache__` 目录；
- 单文件上限 5MB：超过只记录 sha256 与大小（返回 skipped，提示不可一键回滚）；
- 每次快照追加一行到 `manifest.jsonl`，并按总量配额（默认 200MB）从旧到新清理；
- 保留期：`maintenance.apply_retention` 按 `retention_traces_days` 清理。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_SNAPSHOT_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024
SKIP_PARTS = frozenset({"node_modules", ".git", ".venv", "venv", "__pycache__"})
_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def workspace_hash(workspace) -> str:
    from .paths import canonical_path

    key = canonical_path(workspace)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def workspace_backup_root(settings, workspace) -> Path | None:
    meta = getattr(settings, "meta_dir", None)
    if not meta:
        return None
    try:
        return Path(meta) / "workspace_backup" / workspace_hash(workspace)
    except Exception:  # noqa: BLE001
        return None


def _enforce_quota(root: Path, max_total_bytes: int = MAX_TOTAL_BYTES) -> None:
    """备份目录总大小超出配额时按 mtime 从旧到新删除（保留 manifest）。"""
    try:
        files = [
            p
            for p in root.rglob("*")
            if p.is_file() and p.name != "manifest.jsonl"
        ]
        entries = []
        total = 0
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size
        if total <= max_total_bytes:
            return
        entries.sort(key=lambda item: item[0])
        for _mtime, size, path in entries:
            if total <= max_total_bytes:
                break
            try:
                path.unlink()
                total -= size
                # 顺手清理空的父目录
                parent = path.parent
                while parent != root and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
            except OSError:
                continue
    except Exception as exc:  # noqa: BLE001
        logger.debug("清理工作区备份配额失败：%s", exc)


def backup_before_write(settings, workspace, target) -> dict:
    """覆盖写之前备份原文件内容（返回快照记录；失败不抛异常）。"""
    target_path = Path(target)
    workspace_path = Path(workspace)
    if not target_path.is_file():
        return {"attempted": False, "reason": "not_existing_file"}
    try:
        rel = target_path.resolve().relative_to(workspace_path.resolve())
    except Exception:  # noqa: BLE001
        return {"attempted": False, "reason": "outside_workspace"}
    if any(part in SKIP_PARTS for part in rel.parts):
        return {"attempted": False, "skipped": True, "reason": "skip_dir"}
    try:
        size = target_path.stat().st_size
        raw = target_path.read_bytes()
    except Exception as exc:  # noqa: BLE001
        return {"attempted": False, "error": str(exc)}
    digest = hashlib.sha256(raw).hexdigest()
    if size > MAX_SNAPSHOT_BYTES:
        limit_mb = MAX_SNAPSHOT_BYTES // (1024 * 1024)
        return {
            "attempted": False,
            "skipped": True,
            "reason": f"文件超过 {limit_mb}MB 快照上限，仅记录哈希（不可一键回滚）",
            "path": str(target_path),
            "sha256": digest,
            "size": size,
        }
    root = workspace_backup_root(settings, workspace_path)
    if root is None:
        return {"attempted": False, "error": "meta_dir 未配置"}
    dest = root / rel
    try:
        with _lock:
            dest.parent.mkdir(parents=True, exist_ok=True)
            # 同一路径多次覆盖：首次用 <rel>（兼容既有路径约定），后续快照
            # 追加内容哈希后缀保留历史 pre-image，避免互相覆盖导致无法回滚
            if dest.exists():
                base = dest.with_name(f"{dest.name}.{digest[:8]}")
                candidate = base
                n = 1
                while candidate.exists():
                    candidate = dest.with_name(f"{dest.name}.{digest[:8]}_{n}")
                    n += 1
                dest = candidate
            dest.write_bytes(raw)
            record = {
                "attempted": True,
                "path": str(target_path),
                "rel_path": str(rel).replace("\\", "/"),
                "backup_path": str(dest),
                "sha256": digest,
                "size": size,
                "workspace_hash": root.name,
                "created_at": _now_iso(),
            }
            try:
                manifest = root / "manifest.jsonl"
                with open(manifest, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            except Exception as exc:  # noqa: BLE001
                logger.debug("写快照 manifest 失败：%s", exc)
        _enforce_quota(root)
        return record
    except Exception as exc:  # noqa: BLE001
        return {"attempted": False, "error": str(exc)}


def sha256_file(path) -> str | None:
    """流式计算文件 sha256（不整文件读入内存；失败返回 None）。"""
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _rel_posix(workspace, target) -> str:
    try:
        rel = Path(target).resolve().relative_to(Path(workspace).resolve())
        return str(rel).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return ""


def build_write_rollback(
    settings,
    workspace,
    target,
    *,
    existed: bool,
    post_sha256: str,
    backup: dict | None = None,
) -> dict:
    """构造写/编辑工具的「可回滚记录」（随 tool_trace 落库，回滚 API 读取）。"""
    workspace_path = Path(workspace)
    target_path = Path(target)
    record = {
        "kind": "overwrite" if existed else "create",
        "path": str(target_path),
        "rel_path": _rel_posix(workspace_path, target_path),
        "workspace": str(workspace_path),
        "pre_sha256": "",
        "post_sha256": str(post_sha256 or ""),
        "backup_path": "",
        "undoable": True,
        "reason": "",
    }
    if not existed:
        return record
    if isinstance(backup, dict) and backup.get("attempted"):
        record["pre_sha256"] = str(backup.get("sha256") or "")
        record["backup_path"] = str(backup.get("backup_path") or "")
        if not record["backup_path"]:
            record["undoable"] = False
            record["reason"] = "未生成快照文件，不可一键回滚"
        return record
    record["undoable"] = False
    if isinstance(backup, dict):
        record["pre_sha256"] = str(backup.get("sha256") or "")
        record["reason"] = str(
            backup.get("reason") or backup.get("error") or "未生成快照，不可一键回滚"
        )
    else:
        record["reason"] = "未生成快照，不可一键回滚"
    return record


def build_delete_rollback(workspace, target, trash_path, sha256: str) -> dict:
    """构造删除工具的「可回滚记录」（原文件在 .agent_trash 中）。"""
    return {
        "kind": "delete",
        "path": str(target),
        "rel_path": _rel_posix(workspace, target),
        "workspace": str(workspace),
        "sha256": str(sha256 or ""),
        "trash_path": str(trash_path),
        "undoable": True,
        "reason": "",
    }


def _inside_workspace(workspace, target) -> bool:
    from .paths import canonical_path, real_path

    try:
        ws_key = canonical_path(real_path(workspace))
        target_key = canonical_path(real_path(target))
    except Exception:  # noqa: BLE001
        return False
    if target_key == ws_key:
        return False
    return target_key.startswith(ws_key.rstrip("\\/") + os.sep)


def _trash_dest(workspace: Path, target: Path) -> Path:
    trash_dir = workspace / ".agent_trash" / datetime.now().strftime("%Y-%m-%d")
    trash_dir.mkdir(parents=True, exist_ok=True)
    dest = trash_dir / target.name
    n = 1
    while dest.exists():
        dest = trash_dir / f"{target.stem}_{n}{target.suffix}"
        n += 1
    return dest


def rollback_operation(record: dict) -> dict:
    """回滚单条文件操作（单 tool_call 粒度，冲突检测：当前 hash 与记录一致才回滚）。"""
    rec = record if isinstance(record, dict) else {}
    kind = str(rec.get("kind") or "")
    raw_path = str(rec.get("path") or "")
    workspace = str(rec.get("workspace") or "")
    result = {
        "ok": False,
        "kind": kind,
        "path": raw_path,
        "rel_path": str(rec.get("rel_path") or ""),
        "action": "",
        "reason": "",
    }
    if not rec.get("undoable", False):
        result["reason"] = str(rec.get("reason") or "该操作不可一键回滚")
        return result
    if kind not in ("overwrite", "create", "delete"):
        result["reason"] = f"不支持的回滚类型：{kind or '未知'}"
        return result
    if not raw_path or not workspace:
        result["reason"] = "缺少路径或工作区信息"
        return result
    if not _inside_workspace(workspace, raw_path):
        result["reason"] = "目标路径不在工作区内，拒绝回滚"
        return result
    target = Path(raw_path)
    try:
        if kind == "overwrite":
            backup_path = str(rec.get("backup_path") or "")
            if not target.is_file():
                result["reason"] = "目标文件不存在（可能已被移动或删除），无法回滚"
                return result
            current = sha256_file(target)
            if current != str(rec.get("post_sha256") or ""):
                result["reason"] = "文件内容已被修改（与操作后哈希不一致），跳过回滚"
                return result
            backup = Path(backup_path)
            if not backup_path or not backup.is_file():
                result["reason"] = "快照文件不存在（可能已过期清理），无法回滚"
                return result
            raw = backup.read_bytes()
            pre_sha = str(rec.get("pre_sha256") or "")
            if pre_sha and hashlib.sha256(raw).hexdigest() != pre_sha:
                result["reason"] = "快照内容校验失败（哈希不一致），拒绝回滚"
                return result
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.rollback.tmp")
            try:
                tmp.write_bytes(raw)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
            result.update(ok=True, action="restored", reason="")
            return result
        if kind == "create":
            if not target.is_file():
                result["reason"] = "目标文件不存在（可能已被移动或删除），无需回滚"
                return result
            current = sha256_file(target)
            if current != str(rec.get("post_sha256") or ""):
                result["reason"] = "文件内容已被修改（与操作后哈希不一致），跳过回滚"
                return result
            dest = _trash_dest(Path(workspace), target)
            target.rename(dest)
            result.update(
                ok=True,
                action="trashed",
                trash_path=str(dest),
                reason="",
            )
            return result
        # delete：从回收站恢复
        if target.exists():
            result["reason"] = "原路径已存在文件，无法从回收站恢复（冲突）"
            return result
        trash_path = str(rec.get("trash_path") or "")
        trash = Path(trash_path)
        if not trash_path or not trash.is_file():
            result["reason"] = "回收站中的文件不存在，无法恢复"
            return result
        want_sha = str(rec.get("sha256") or "")
        if want_sha and sha256_file(trash) != want_sha:
            result["reason"] = "回收站文件内容已变化（哈希不一致），拒绝恢复"
            return result
        target.parent.mkdir(parents=True, exist_ok=True)
        trash.rename(target)
        result.update(ok=True, action="restored_from_trash", reason="")
        return result
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"回滚失败：{exc}"
        return result


def summarize_operations(trace) -> dict:
    """把 tool_trace 整理成「本次操作清单」（回滚 UI 用；只读、无副作用）。"""
    items = trace if isinstance(trace, list) else []
    operations: list[dict] = []
    counts = {"total": 0, "auto": 0, "approved": 0, "denied": 0, "undoable": 0}
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            continue
        if entry.get("_truncated"):
            continue
        name = str(entry.get("name") or "")
        if not name:
            continue
        decision = str(entry.get("decision") or "")
        policy_source = str(entry.get("policy_source") or "")
        rollback = entry.get("rollback") if isinstance(entry.get("rollback"), dict) else None
        permission = str(entry.get("permission") or "")
        step = entry.get("step")
        try:
            step = int(step) if step is not None else idx + 1
        except (TypeError, ValueError):
            step = idx + 1
        denied = decision == "deny" or permission in (
            "denied",
            "hard_denied",
            "plan_only",
            "hook_denied",
            "readonly_denied",
        )
        undoable = bool(rollback and rollback.get("undoable") and not denied)
        args = entry.get("arguments") if isinstance(entry.get("arguments"), dict) else {}
        path = str(
            (rollback or {}).get("path")
            or args.get("path")
            or args.get("cwd")
            or ""
        )
        rel_path = str((rollback or {}).get("rel_path") or "")
        item = {
            "step": step,
            "call_id": str(entry.get("call_id") or ""),
            "name": name,
            "summary": str(entry.get("summary") or ""),
            "path": path,
            "rel_path": rel_path,
            "decision": decision,
            "policy_source": policy_source,
            "risk": str(entry.get("risk") or "normal"),
            "capability": str(entry.get("capability") or ""),
            "reason": str(entry.get("decision_reason") or ""),
            "denied": denied,
            "rollback_kind": str((rollback or {}).get("kind") or ""),
            "undoable": undoable,
            "undo_reason": (
                ""
                if undoable
                else str((rollback or {}).get("reason") or "")
                or ("被拒绝的操作不在回滚范围" if denied else "")
            ),
            "trash_path": str((rollback or {}).get("trash_path") or ""),
        }
        operations.append(item)
        counts["total"] += 1
        if denied:
            counts["denied"] += 1
        elif decision == "allow":
            if policy_source == "user_approved":
                counts["approved"] += 1
            else:
                counts["auto"] += 1
        if undoable:
            counts["undoable"] += 1
    return {"operations": operations, "counts": counts}


def rollback_run_operations(
    settings,
    trace,
    *,
    steps: list | None = None,
    call_ids: list | None = None,
) -> dict:
    """按 run 的 tool_trace 回滚文件操作（默认全部可回滚项按逆序执行）。

    只回滚记录里标记 undoable 且未被拒绝的操作；返回逐项结果（部分失败不中断）。
    """
    from .audit import record_decision

    items = trace if isinstance(trace, list) else []
    selected: list[tuple[int, dict]] = []
    want_steps: set[int] = set()
    for raw in steps or []:
        try:
            want_steps.add(int(raw))
        except (TypeError, ValueError):
            continue
    want_ids = {str(c) for c in (call_ids or []) if str(c)}
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict) or not isinstance(entry.get("rollback"), dict):
            continue
        step = entry.get("step")
        try:
            step = int(step) if step is not None else idx + 1
        except (TypeError, ValueError):
            step = idx + 1
        if want_steps or want_ids:
            if step not in want_steps and str(entry.get("call_id") or "") not in want_ids:
                continue
        selected.append((step, entry))
    results: list[dict] = []
    for step, entry in reversed(selected):
        res = rollback_operation(entry.get("rollback") or {})
        res["step"] = step
        res["name"] = str(entry.get("name") or "")
        res["call_id"] = str(entry.get("call_id") or "")
        results.append(res)
        try:
            record_decision(
                settings,
                tool=str(entry.get("name") or ""),
                decision="allow" if res.get("ok") else "deny",
                policy_source="user_rollback",
                risk="normal",
                reason=str(res.get("reason") or ""),
                call_id=str(entry.get("call_id") or ""),
                args=entry.get("arguments") or {},
                extra={
                    "capability": str(entry.get("capability") or ""),
                    "reason_code": "rollback_ok" if res.get("ok") else "rollback_failed",
                    "rollback": {
                        "step": step,
                        "action": res.get("action") or "",
                        "ok": bool(res.get("ok")),
                    },
                },
            )
        except Exception:  # noqa: BLE001 - 审计失败不影响回滚
            pass
    failed = sum(1 for r in results if not r.get("ok"))
    return {
        "ok": failed == 0,
        "succeeded": len(results) - failed,
        "failed": failed,
        "results": results,
    }


def purge_workspace_backups(
    settings,
    days: int,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict:
    """删除超过保留天数的工作区 pre-image 快照文件。"""
    meta = getattr(settings, "meta_dir", None)
    root = Path(meta) / "workspace_backup" if meta else None
    if root is None or not root.is_dir() or days <= 0:
        return {"days": int(days or 0), "files": 0, "bytes": 0}
    now = now or datetime.now()
    cutoff_ts = (now - timedelta(days=days)).timestamp()
    files = 0
    total = 0
    for path in list(root.rglob("*")):
        if not path.is_file() or path.name == "manifest.jsonl":
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime >= cutoff_ts:
            continue
        files += 1
        total += stat.st_size
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                continue
            parent = path.parent
            while parent != root and parent.is_dir() and not any(parent.iterdir()):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
    if not dry_run and files:
        # manifest 也按保留期一并清理旧行
        for manifest in root.glob("*/manifest.jsonl"):
            try:
                lines = manifest.read_text(encoding="utf-8").splitlines()
                kept = []
                for line in lines:
                    try:
                        item = json.loads(line)
                        created = str(item.get("created_at") or "")
                        ts = datetime.fromisoformat(created).timestamp()
                    except Exception:  # noqa: BLE001
                        kept.append(line)
                        continue
                    if ts >= cutoff_ts:
                        kept.append(line)
                manifest.write_text(
                    "\n".join(kept) + ("\n" if kept else ""), encoding="utf-8"
                )
            except Exception:  # noqa: BLE001
                continue
    return {"days": int(days), "files": files, "bytes": total}

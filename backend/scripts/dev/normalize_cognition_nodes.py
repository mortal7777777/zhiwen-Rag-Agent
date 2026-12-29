"""认知库节点文件规范化（B1 存量迁移；只规范化重写，不调用模型）。

背景：修复前 `schema._extra_fields()` 漏排除 16 个核心扩展字段，86 个
skill_digest 文件的 frontmatter 出现重复键（skill_name/summary/... 各写两遍）。
写入器修复后，本脚本把存量文件按 `canonical_node_file` / `canonical_block`
重写为唯一键格式；解析后的语义字段逐项比对，不等价则跳过报错。

用法（在 backend/ 下执行）：
    python scripts/dev/normalize_cognition_nodes.py            # 默认 dry-run
    python scripts/dev/normalize_cognition_nodes.py --dry-run  # 只报告不写盘
    python scripts/dev/normalize_cognition_nodes.py --apply    # 备份后重写

- `--dry-run` 输出：重复键统计/受影响文件、每文件前后字节数与变化量、解析
  失败列表，以及 learning_actions 引用扫描（`before_snapshot.files[].path`
  命中的已应用动作、`payload_after._expected_block_hash` 指向被迁移节点的动作、
  proposed 动作对目标节点 id 的引用）；
- `--apply`：先整目录备份到 `_meta/backups/<date>/` 并写 `normalize_report.json`，
  再逐文件原子写；有后端进程持有单实例锁时拒绝执行（`--force` 覆盖）；
- 已知取舍（方案 M1）：旧 86 条 applied `digest_update` 的 before 快照为空，
  规范化改写后其 after_hash 不再匹配 → 这些动作失去可撤销性（revert 409）；
  脚本不修改 DB 快照，并在报告中如实列出。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from app.cognition.schema import (  # noqa: E402
    canonical_block,
    canonical_node_file,
    normalize_node,
    parse_blocks,
    parse_node_file,
    parse_raw_blocks_with_offsets,
)
from app.cognition.store import _is_single_node_file, get_store  # noqa: E402
from app.config import get_settings  # noqa: E402

_FRONT_KEY_RE = re.compile(r"^([a-z][a-z0-9_]*): ")
_BLOCK_META_RE = re.compile(r"^- ([a-z][a-z0-9_]*): ")
_BLOCK_HEADER_RE = re.compile(r"^##\s+")


def _frontmatter_keys(text: str) -> list[str]:
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    keys: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = _FRONT_KEY_RE.match(line)
        if match:
            keys.append(match.group(1))
    return keys


def _block_key_groups(text: str) -> list[list[str]]:
    """主题页逐块的元数据键列表（块内重复才算重复，不同块同名键正常）。"""
    groups: list[list[str]] = []
    current: list[str] | None = None
    in_meta = False
    for line in str(text or "").splitlines():
        if _BLOCK_HEADER_RE.match(line):
            current = []
            groups.append(current)
            in_meta = True
            continue
        if not in_meta or current is None:
            continue
        if not line.strip():
            in_meta = False
            continue
        match = _BLOCK_META_RE.match(line)
        if match:
            current.append(match.group(1))
        else:
            in_meta = False
    return groups


def _duplicate_info(keys: list[str]) -> tuple[list[str], int]:
    counts = Counter(keys)
    dup_keys = sorted(k for k, c in counts.items() if c > 1)
    extra_lines = sum(c - 1 for c in counts.values() if c > 1)
    return dup_keys, extra_lines


def _duplicate_info_groups(groups: list[list[str]]) -> tuple[list[str], int]:
    dup_keys: set[str] = set()
    extra = 0
    for group in groups:
        keys, lines = _duplicate_info(group)
        dup_keys.update(keys)
        extra += lines
    return sorted(dup_keys), extra


def _rebuild_page(text: str, nodes: list[dict]) -> str:
    """保留页首注释/页尾，把条目块替换为 canonical 文本。"""
    clean = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw_blocks = parse_raw_blocks_with_offsets(clean)
    if not raw_blocks:
        return clean
    head = clean[: raw_blocks[0][1]].strip("\n")
    tail = clean[raw_blocks[-1][2] :].strip("\n")
    parts = [head] if head else []
    parts.extend(canonical_block(node) for node in nodes)
    if tail:
        parts.append(tail)
    return "\n\n".join(parts) + "\n"


def plan_file(rel: str, text: str) -> dict:
    """解析单个认知文件并生成规范化文本（不写盘）。"""
    before_bytes = len(text.encode("utf-8"))
    if _is_single_node_file(rel):
        keys = _frontmatter_keys(text)
        dup_keys, dup_extra = _duplicate_info(keys)
        node, err = parse_node_file(text)
        if node is None or err:
            return {
                "path": rel,
                "kind": "node",
                "status": "parse_error",
                "error": str(err or "解析失败"),
                "before_bytes": before_bytes,
                "after_bytes": before_bytes,
                "delta_bytes": 0,
                "duplicate_keys": dup_keys,
                "duplicate_extra_lines": dup_extra,
                "changed": False,
                "node_ids": [],
                "_new_text": "",
            }
        new_text = canonical_node_file(node)
        reparsed, err2 = parse_node_file(new_text)
        equivalent = bool(
            reparsed is not None and err2 is None and reparsed == normalize_node(node)
        )
        after_bytes = len(new_text.encode("utf-8"))
        return {
            "path": rel,
            "kind": "node",
            "status": "ok" if equivalent else "mismatch",
            "error": "" if equivalent else f"规范化前后字段不等价：{err2 or '字段差异'}",
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
            "delta_bytes": after_bytes - before_bytes,
            "duplicate_keys": dup_keys,
            "duplicate_extra_lines": dup_extra,
            "changed": bool(equivalent and new_text != text),
            "node_ids": [str(node.get("id") or "")],
            "_new_text": new_text if equivalent else "",
        }
    # 主题页条目块文件
    dup_keys, dup_extra = _duplicate_info_groups(_block_key_groups(text))
    nodes, errors = parse_blocks(text)
    if errors:
        return {
            "path": rel,
            "kind": "page",
            "status": "parse_error",
            "error": "；".join(errors),
            "before_bytes": before_bytes,
            "after_bytes": before_bytes,
            "delta_bytes": 0,
            "duplicate_keys": dup_keys,
            "duplicate_extra_lines": dup_extra,
            "changed": False,
            "node_ids": [str(n.get("id") or "") for n in nodes],
            "_new_text": "",
        }
    new_text = _rebuild_page(text, nodes)
    reparsed_nodes, errors2 = parse_blocks(new_text)
    equivalent = bool(
        not errors2
        and [normalize_node(n) for n in reparsed_nodes]
        == [normalize_node(n) for n in nodes]
    )
    after_bytes = len(new_text.encode("utf-8"))
    return {
        "path": rel,
        "kind": "page",
        "status": "ok" if equivalent else "mismatch",
        "error": "" if equivalent else "规范化前后字段不等价",
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "delta_bytes": after_bytes - before_bytes,
        "duplicate_keys": dup_keys,
        "duplicate_extra_lines": dup_extra,
        "changed": bool(equivalent and new_text != text),
        "node_ids": [str(n.get("id") or "") for n in nodes],
        "_new_text": new_text if equivalent else "",
    }


def _iter_expected_hashes(value) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "_expected_block_hash" and item:
                found.append(str(item))
            else:
                found.extend(_iter_expected_hashes(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_iter_expected_hashes(item))
    return found


def scan_action_references(db, target_paths: set[str], target_ids: set[str]) -> dict:
    """扫描 learning_actions 对目标文件/节点 id 的引用（只读）。"""
    result = {
        "applied_before_snapshot_actions": [],
        "before_snapshot_actions_other_status": [],
        "expected_block_hash_actions": [],
        "node_reference_actions": [],
        "applied_revertibility_lost_actions": [],
    }
    if db is None:
        return result
    from sqlalchemy import select

    from app.db.models import LearningAction

    rows = db.execute(
        select(
            LearningAction.id,
            LearningAction.trigger,
            LearningAction.action_type,
            LearningAction.status,
            LearningAction.target_id,
            LearningAction.payload_after,
            LearningAction.before_snapshot,
        ).order_by(LearningAction.id)
    ).all()
    for row in rows:
        aid, trigger, action_type, status, target_id, payload_raw, snapshot_raw = row
        snapshot = None
        if snapshot_raw:
            try:
                snapshot = json.loads(snapshot_raw)
            except (TypeError, ValueError):
                snapshot = None
        payload = None
        if payload_raw:
            try:
                payload = json.loads(payload_raw)
            except (TypeError, ValueError):
                payload = None
        hit_paths: list[str] = []
        if isinstance(snapshot, dict):
            for entry in snapshot.get("files") or []:
                if isinstance(entry, dict) and str(entry.get("path") or "") in target_paths:
                    hit_paths.append(str(entry.get("path")))
        if hit_paths:
            item = {
                "id": int(aid),
                "trigger": trigger,
                "action_type": action_type,
                "status": status,
                "target_id": target_id,
                "paths": sorted(set(hit_paths)),
            }
            if status == "applied":
                result["applied_before_snapshot_actions"].append(item)
                result["applied_revertibility_lost_actions"].append(
                    {
                        "id": int(aid),
                        "target_id": target_id,
                        "reason": "before=None 的首写快照；规范化改写后 after_hash 不再匹配（revert 409）",
                    }
                )
            else:
                result["before_snapshot_actions_other_status"].append(item)
        expected_hashes = _iter_expected_hashes(payload)
        if expected_hashes:
            result["expected_block_hash_actions"].append(
                {
                    "id": int(aid),
                    "trigger": trigger,
                    "action_type": action_type,
                    "status": status,
                    "target_id": target_id,
                    "expected_block_hashes": sorted(set(expected_hashes)),
                    "matches_migrated_target": bool(
                        str(target_id or "") in target_ids
                        or any(tid in json.dumps(payload, ensure_ascii=False) for tid in target_ids)
                    ),
                }
            )
        if status != "applied":
            blob = json.dumps(payload, ensure_ascii=False) + json.dumps(
                snapshot, ensure_ascii=False
            )
            referenced = sorted(tid for tid in target_ids if tid and tid in blob)
            if referenced:
                result["node_reference_actions"].append(
                    {
                        "id": int(aid),
                        "trigger": trigger,
                        "action_type": action_type,
                        "status": status,
                        "target_id": target_id,
                        "referenced_ids": referenced,
                    }
                )
    return result


def build_plan(store, db=None) -> dict:
    """扫描认知库 + 动作引用，生成 dry-run/apply 计划（不写盘）。"""
    files: list[dict] = []
    parse_failures: list[dict] = []
    mismatches: list[dict] = []
    for path in store._iter_md_files():
        try:
            rel = store._rel(path)
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            parse_failures.append({"path": str(path), "error": str(exc)})
            continue
        item = plan_file(rel, text)
        files.append(item)
        if item["status"] == "parse_error":
            parse_failures.append({"path": rel, "error": item.get("error") or ""})
        elif item["status"] == "mismatch":
            mismatches.append({"path": rel, "error": item.get("error") or ""})
    changed_files = [f for f in files if f["changed"]]
    dup_files = [f for f in files if f["duplicate_keys"]]
    target_paths = {f["path"] for f in changed_files}
    target_ids = {nid for f in changed_files for nid in f["node_ids"] if nid}
    actions = scan_action_references(db, target_paths, target_ids)
    report_files = [
        {k: v for k, v in f.items() if not k.startswith("_")} for f in files
    ]
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "root": str(store.root),
        "files_total": len(files),
        "files_with_duplicate_keys": len(dup_files),
        "files_changed": len(changed_files),
        "duplicate_keys_total": sum(len(f["duplicate_keys"]) for f in dup_files),
        "duplicate_extra_lines_total": sum(
            int(f.get("duplicate_extra_lines") or 0) for f in dup_files
        ),
        "bytes_before_total": sum(int(f["before_bytes"]) for f in files),
        "bytes_after_total": sum(int(f["after_bytes"]) for f in files),
        "delta_bytes_total": sum(int(f["delta_bytes"]) for f in files),
        "parse_failures": parse_failures,
        "mismatches": mismatches,
        "actions": actions,
        "actions_summary": {
            "applied_before_snapshot_refs": len(actions["applied_before_snapshot_actions"]),
            "applied_revertibility_lost": len(actions["applied_revertibility_lost_actions"]),
            "expected_block_hash_refs": len(actions["expected_block_hash_actions"]),
            "non_applied_node_reference_refs": len(actions["node_reference_actions"]),
        },
        "files": report_files,
        "_plans": {f["path"]: f for f in files},
    }


def _public_plan(plan: dict) -> dict:
    return {k: v for k, v in plan.items() if not k.startswith("_")}


def _backend_lock_held(meta_dir) -> tuple[bool, str]:
    """只读探测单实例锁是否被后端进程持有（避免与运行中后端并发写文件）。"""
    lock_path = Path(meta_dir) / "backend.lock"
    if not lock_path.exists():
        return False, ""
    holder = ""
    try:
        holder = (
            (Path(meta_dir) / "backend.lock.holder")
            .read_text(encoding="utf-8", errors="replace")
            .strip()
            .replace("\n", " ")
        )
    except OSError:
        pass
    try:
        handle = open(lock_path, "r+b")
    except OSError:
        return False, holder
    try:
        if lock_path.stat().st_size == 0:
            return False, holder
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True, holder
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True, holder
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False, holder
    finally:
        handle.close()


def _backup_tree(store, day: str) -> tuple[Path, list[str]]:
    """整目录备份（排除 _meta 与隐藏文件；已有同名不同内容文件加时间戳后缀）。"""
    root = store.root
    backup_dir = root / "_meta" / "backups" / day
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S")
    copied: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix() if Path(dirpath) != root else ""
        if rel_dir == "_meta" or rel_dir.startswith("_meta/"):
            dirnames[:] = []
            continue
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and not (rel_dir == "" and d == "_meta")
        )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            src = Path(dirpath) / name
            rel = src.relative_to(root)
            target = backup_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if target.read_bytes() == src.read_bytes():
                    copied.append(rel.as_posix())
                    continue
                target = target.with_name(f"{target.stem}.{stamp}{target.suffix}")
            shutil.copy2(src, target)
            copied.append(rel.as_posix())
    return backup_dir, copied


def apply_plan(store, plan: dict, *, db=None) -> dict:
    """备份整目录后逐文件原子重写；解析失败/不等价文件跳过并记录。"""
    day = datetime.now().strftime("%Y-%m-%d")
    backup_dir, copied = _backup_tree(store, day)
    results: list[dict] = []
    written = 0
    skipped = 0
    errors: list[dict] = []
    plans = plan.get("_plans") or {}
    for rel, item in plans.items():
        if item["status"] in ("parse_error", "mismatch"):
            skipped += 1
            errors.append({"path": rel, "error": item.get("error") or item["status"]})
            results.append({"path": rel, "action": "skipped", "reason": item["status"]})
            continue
        if not item.get("changed"):
            results.append({"path": rel, "action": "unchanged"})
            continue
        new_text = item.get("_new_text") or ""
        path = store._resolve(rel)
        store._atomic_write(path, new_text)
        store._invalidate(rel)
        written += 1
        results.append(
            {
                "path": rel,
                "action": "written",
                "before_bytes": item["before_bytes"],
                "after_bytes": item["after_bytes"],
                "delta_bytes": item["delta_bytes"],
                "node_ids": item["node_ids"],
            }
        )
    snapshot_errors: list = []
    nodes_after = 0
    try:
        store._invalidate()
        snap = store.scan(force=True)
        snapshot_errors = list(snap.errors)
        nodes_after = len(snap.nodes)
    except Exception as exc:  # noqa: BLE001
        snapshot_errors = [{"error": str(exc)}]
    report = {
        **_public_plan(plan),
        "mode": "apply",
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "backup_dir": str(backup_dir),
        "backup_files": len(copied),
        "written_files": written,
        "skipped_files": skipped,
        "errors": errors,
        "results": results,
        "scan_errors_after": snapshot_errors,
        "nodes_after": nodes_after,
    }
    report_path = backup_dir / "normalize_report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report["report_path"] = str(report_path)
    return report


def _open_db():
    from app.db import database as dbm

    if not dbm.db_ready:
        try:
            dbm.init_db()
        except Exception as exc:  # noqa: BLE001
            print(f"数据库不可用（跳过动作引用扫描）：{exc}", file=sys.stderr)
            return None
    if not dbm.db_ready or dbm.SessionLocal is None:
        return None
    return dbm.SessionLocal()


def main() -> int:
    parser = argparse.ArgumentParser(description="认知库节点文件规范化（B1）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="只报告不写盘（默认）")
    group.add_argument("--apply", action="store_true", help="备份后实际重写")
    parser.add_argument("--force", action="store_true", help="忽略后端单实例锁检查")
    parser.add_argument("--root", default="", help="显式认知库目录（默认按设置/环境变量）")
    args = parser.parse_args()

    settings = get_settings()
    store = get_store(settings, root=args.root or None)
    if not store.root.is_dir():
        print(f"认知库目录不存在：{store.root}", file=sys.stderr)
        return 1
    db = _open_db()
    try:
        plan = build_plan(store, db)
        if not args.apply:
            print(json.dumps(_public_plan(plan), ensure_ascii=False, indent=2))
            return 0
        running, holder = _backend_lock_held(settings.meta_dir)
        if running and not args.force:
            print(
                f"检测到后端进程仍持有单实例锁（{holder or '未知持有者'}），拒绝并发写文件；"
                "请先停止后端或使用 --force。",
                file=sys.stderr,
            )
            return 1
        report = apply_plan(store, plan, db=db)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    raise SystemExit(main())

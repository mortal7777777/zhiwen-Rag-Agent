"""旧 ``memories`` 表 → 认知库一次性迁移（设计稿 §3.7 / §4.5 / D12）。

确定性映射（不调用模型、不修改旧表）：
- ``preference`` → preference（命中已知项目→project:<slug>，否则 global），active 保 active；
- ``profile`` → fact（global）；
- ``project`` / ``decision`` → fact：命中已知项目→``project:<slug>``（状态沿用）；
  未命中→不直接写文件，生成 ``learning_actions(status='proposed')`` 动作
  （payload_after 为 ``project:unspecified`` + scope_note），符合 N2/P0-2；
- ``lesson`` → experience（level=case，confidence=0.5，列入待审阅）；
- ``other`` → fact（global，scope_note 待人工审阅，confidence=0.5，列入待审阅）；
- ``archived`` → archived（保留可恢复）。
所有节点带 ``origin=legacy``、``source_refs``（``legacy:#<id>`` / ``conv#<id>``），
映射写入 ``_meta/legacy_memories.json``；旧表只读并导出原始 JSON 备份，不 drop。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from .schema import make_node_id, make_node_id as _mk, normalize_date
from ..runtime_config import effective_or

logger = logging.getLogger(__name__)


def _atomic_write_text(path: Path, text: str) -> None:
    """P2-15：临时文件 + fsync + os.replace，避免迁移映射/导出写一半损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _title_of(content: str, memory_id: int) -> str:
    one = " ".join(str(content or "").split())
    if not one:
        return f"旧记忆#{memory_id}"
    return one[:40]


def _add_days(created: str, days: int) -> str:
    try:
        base = datetime.strptime(created, "%Y-%m-%d")
    except ValueError:
        base = datetime.now()
    return (base + timedelta(days=max(0, int(days)))).strftime("%Y-%m-%d")


def _known_projects(db, store) -> list[tuple[str, str, str]]:
    """已知项目列表 [(norm_path, slug, name)]：来自 conversations.project_dir。"""
    mapping = store.load_projects()
    paths = set(mapping.keys())
    if db is not None:
        try:
            from sqlalchemy import select

            from ..db.models import Conversation

            for value in db.execute(select(Conversation.project_dir).distinct()).scalars():
                raw = str(value or "").strip()
                if raw:
                    from .store import normalize_project_dir

                    norm = normalize_project_dir(raw)
                    if norm and norm not in mapping:
                        mapping[norm] = store.register_project(raw)
                    if norm:
                        paths.add(norm)
        except Exception as exc:  # noqa: BLE001 - 迁移允许无项目表
            logger.debug("读取会话项目目录失败：%s", exc)
    out: list[tuple[str, str, str]] = []
    for norm in sorted(paths):
        slug = mapping.get(norm) or ""
        if not slug:
            continue
        name = Path(norm).name or norm
        out.append((norm, slug, name))
    return out


def match_project(content: str, projects: list[tuple[str, str, str]]) -> str:
    """按已知项目目录名/规范化路径子串匹配；返回 ``project:<slug>`` 或空串。"""
    text = str(content or "").lower()
    if not text or not projects:
        return ""
    for norm, slug, name in projects:
        if not name:
            continue
        if name.lower().strip() and name.lower().strip() in text:
            return f"project:{slug}"
    for norm, slug, name in projects:
        if norm and norm.lower() in text.replace("\\", "/"):
            return f"project:{slug}"
    return ""


def plan_node(
    row: dict,
    projects: list[tuple[str, str, str]],
    settings,
) -> dict:
    """把一条 memories 行映射为 ``{memory_id, node, proposed, review}``。"""
    memory_id = int(row.get("id") or 0)
    category = str(row.get("category") or "other").strip().lower()
    old_status = str(row.get("status") or "active").strip().lower()
    archived = old_status == "archived"
    content = str(row.get("content") or "").strip()
    created = normalize_date(row.get("created_at")) or datetime.now().strftime("%Y-%m-%d")
    try:
        review_days = int(effective_or(settings, "learning_review_days", 180) or 180)
    except (TypeError, ValueError):
        review_days = 180
    try:
        pref_days = int(
            effective_or(settings, "learning_preference_review_days", 365) or 365
        )
    except (TypeError, ValueError):
        pref_days = 365
    matched_scope = match_project(content, projects)
    conv_id = row.get("source_conversation_id")
    source_refs = [f"legacy:#{memory_id}"]
    if conv_id not in (None, ""):
        source_refs.append(f"conv#{conv_id}")
    base = {
        "title": _title_of(content, memory_id),
        "content": content,
        "scope_note": "",
        "status": "archived" if archived else "active",
        "provenance": "self",
        "origin": "legacy",
        "source_refs": source_refs,
        "created": created,
        "verified": created,
        "confidence": 0.7,
    }
    proposed = False
    review = False
    if category == "preference":
        node_type = "preference"
        base.update(
            {
                "type": node_type,
                "scope": matched_scope or "global",
                "context": "迁移自旧记忆，语境待补",
                "review_after": _add_days(created, pref_days),
            }
        )
    elif category == "profile":
        node_type = "fact"
        base.update(
            {
                "type": node_type,
                "scope": "global",
                "context": "迁移自旧记忆，语境待补",
                "review_after": _add_days(created, review_days),
            }
        )
    elif category in ("project", "decision"):
        node_type = "fact"
        if matched_scope:
            base.update(
                {
                    "type": node_type,
                    "scope": matched_scope,
                    "context": "迁移自旧记忆，语境待补",
                    "review_after": _add_days(created, review_days),
                }
            )
        else:
            proposed = True
            review = True
            base.update(
                {
                    "type": node_type,
                    "scope": "project:unspecified",
                    "scope_note": "迁移自旧记忆，项目待确认（未匹配已知项目）",
                    "context": "迁移自旧记忆，语境待补",
                    "review_after": _add_days(created, review_days),
                }
            )
    elif category == "lesson":
        node_type = "experience"
        base.update(
            {
                "type": node_type,
                "level": "case",
                "scope": matched_scope or "global",
                "context": "迁移自旧记忆，条件待补",
                "confidence": 0.5,
                "review_after": _add_days(created, review_days),
            }
        )
        review = True
    else:
        node_type = "fact"
        base.update(
            {
                "type": node_type,
                "scope": "global",
                "scope_note": "迁移自旧记忆，待人工审阅",
                "context": "迁移自旧记忆，语境待补",
                "confidence": 0.5,
                "review_after": _add_days(created, review_days),
            }
        )
        review = True
    node = dict(base)
    node["id"] = make_node_id(node_type, seed=f"legacy|{memory_id}")
    if archived:
        node["status"] = "archived"
    if proposed and not archived:
        # N2/P0-2：proposed 不写文件，只存在于 learning_actions.payload_after
        node["status"] = "active"
    return {
        "memory_id": memory_id,
        "node": node,
        "proposed": bool(proposed and not archived),
        "review": bool(review),
        "category": category,
    }


def _load_rows(db) -> list[dict]:
    if db is None:
        return []
    try:
        from sqlalchemy import select

        from ..db.models import Memory

        rows = db.execute(select(Memory).order_by(Memory.id.asc())).scalars().all()
        out = []
        for row in rows:
            out.append(
                {
                    "id": int(row.id),
                    "content": row.content or "",
                    "category": row.category or "other",
                    "status": row.status or "active",
                    "source_conversation_id": row.source_conversation_id,
                    "created_at": row.created_at,
                }
            )
        return out
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取旧 memories 失败：%s", exc)
        return []


def _backup_meta_files(store, settings) -> dict:
    """备份 memory_summary 与 AGENTS.md 相关文件（只读副本，不改源文件）。"""
    backup_dir = store.meta_dir / "migration_backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    saved: dict = {"memory_summary": None, "agents": []}
    try:
        raw_summary = None
        from sqlalchemy import text

        from ..db.database import SessionLocal, db_ready

        if db_ready and SessionLocal is not None:
            with SessionLocal() as s:
                value = s.execute(
                    text("SELECT value FROM app_meta WHERE key = 'memory_summary'")
                ).scalar()
                raw_summary = value
        if raw_summary:
            target = backup_dir / "memory_summary.json"
            target.write_text(json.dumps({"memory_summary": raw_summary}, ensure_ascii=False, indent=2), encoding="utf-8")
            saved["memory_summary"] = str(target)
    except Exception as exc:  # noqa: BLE001
        logger.debug("备份 memory_summary 失败：%s", exc)
    candidates: list[Path] = []
    try:
        from ..project_memory import project_memory_path

        custom = str(effective_or(settings, "project_memory_file", "") or "").strip()
        if custom:
            candidates.append(Path(custom).expanduser())
        candidates.append(project_memory_path(settings))
        candidates.append(Path.home() / ".zhiwen" / "AGENTS.md")
    except Exception:
        pass
    for path in candidates:
        try:
            if path.is_file():
                target = backup_dir / ("AGENTS-" + path.name)
                suffix = 2
                while target.exists():
                    target = backup_dir / f"AGENTS-{suffix}-{path.name}"
                    suffix += 1
                shutil.copy2(path, target)
                saved["agents"].append({"source": str(path), "backup": str(target)})
        except OSError:
            continue
    return saved


def apply_migration(
    store,
    db,
    settings,
    *,
    rows: list[dict] | None = None,
    dry_run: bool = True,
    force: bool = False,
) -> dict:
    """执行/预览迁移；返回报告。幂等：已映射的 memory_id 跳过（除非 force）。"""
    rows = list(rows) if rows is not None else _load_rows(db)
    mapping_path = store.meta_dir / "legacy_memories.json"
    existing: dict[str, dict] = {}
    if mapping_path.is_file():
        try:
            parsed = json.loads(mapping_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = {str(k): v for k, v in parsed.items()}
        except (OSError, ValueError):
            existing = {}
    projects = _known_projects(db, store) if not dry_run else []
    if dry_run:
        # dry-run 也尽量确定性地解析已知项目（不落盘注册新 slug）
        try:
            from sqlalchemy import select

            from ..db.models import Conversation

            seen = set(store.load_projects().keys())
            if db is not None:
                for value in db.execute(select(Conversation.project_dir).distinct()).scalars():
                    raw = str(value or "").strip()
                    if raw:
                        from .store import normalize_project_dir, project_slug_for_path

                        norm = normalize_project_dir(raw)
                        if norm and norm not in seen:
                            mapping = store.load_projects()
                            slug = mapping.get(norm) or project_slug_for_path(norm)
                            projects.append((norm, slug, Path(norm).name or norm))
                            seen.add(norm)
        except Exception:
            pass

    plans = []
    skipped = 0
    for row in rows:
        memory_id = str(int(row.get("id") or 0))
        if memory_id in existing and not force:
            skipped += 1
            continue
        plans.append(plan_node(row, projects, settings))

    report = {
        "dry_run": bool(dry_run),
        "total_rows": len(rows),
        "planned": len(plans),
        "skipped_existing": skipped,
        "by_category": {},
        "active": 0,
        "archived": 0,
        "proposed": 0,
        "review": [],
        "errors": [],
        "written": 0,
        "mapping_path": str(mapping_path),
        "backups": {},
    }
    for plan in plans:
        cat = plan["category"]
        report["by_category"][cat] = report["by_category"].get(cat, 0) + 1
        node = plan["node"]
        if node.get("status") == "archived":
            report["archived"] += 1
        else:
            report["active"] += 1
        if plan["proposed"]:
            report["proposed"] += 1
        if plan["review"]:
            report["review"].append(
                {
                    "memory_id": plan["memory_id"],
                    "category": cat,
                    "node_id": node["id"],
                    "scope": node.get("scope"),
                    "proposed": plan["proposed"],
                    "title": node.get("title"),
                }
            )

    if dry_run:
        report["nodes"] = [p["node"] for p in plans]
        return report

    # 备份（应用前）
    try:
        report["backups"] = _backup_meta_files(store, settings)
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"backup: {exc}")
    try:
        raw_export = mapping_path.parent / "legacy_memories_export.json"
        _atomic_write_text(
            raw_export,
            json.dumps(
                {"exported_at": datetime.now().isoformat(timespec="seconds"), "rows": rows},
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
        )
        report["raw_export"] = str(raw_export)
    except OSError as exc:
        report["errors"].append(f"export: {exc}")

    mapping = dict(existing)
    for plan in plans:
        node = plan["node"]
        memory_id = str(plan["memory_id"])
        entry = {
            "memory_id": plan["memory_id"],
            "node_id": node["id"],
            "type": node.get("type"),
            "scope": node.get("scope"),
            "status": node.get("status"),
            "proposed": plan["proposed"],
            "file": store.file_for_node(node),
        }
        try:
            if plan["proposed"]:
                action_id = _record_proposed_migration_action(db, store, node, plan)
                entry["action_id"] = action_id
                entry["status"] = "proposed"
            else:
                store.add_node(node)
                report["written"] += 1
            mapping[memory_id] = entry
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"#{memory_id}: {exc}")
            entry["error"] = str(exc)
            mapping[memory_id] = entry
    try:
        _atomic_write_text(
            mapping_path,
            json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
    except OSError as exc:
        report["errors"].append(f"mapping: {exc}")
    return report


def _record_proposed_migration_action(db, store, node: dict, plan: dict) -> int | None:
    """未匹配项目的 project/decision 行：只写 learning_actions(status=proposed)。"""
    if db is None:
        return None
    try:
        from ..db.models import LearningAction
        from ..learning.repository import insert_action

        return insert_action(
            db,
            record_id=None,
            trigger="migration",
            action_type="node_add",
            status="proposed",
            target_id=node["id"],
            payload_after=node,
            before_snapshot=None,
            reason=f"legacy memory #{plan['memory_id']} 未匹配已知项目，待人工确认",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("记录迁移 proposed 动作失败（#%s）：%s", plan.get("memory_id"), exc)
        return None


def load_rows(db) -> list[dict]:
    return _load_rows(db)

"""旧 memories 表 → 认知库文件节点一次性迁移（C1/C4，§3.7）。

用法（在 backend/ 下执行）：
    python scripts/dev/migrate_memories_to_cognition.py --dry-run   # 预览（默认）
    python scripts/dev/migrate_memories_to_cognition.py --apply     # 应用（备份 + 写文件）
    python scripts/dev/migrate_memories_to_cognition.py --apply --force

- 分批：--limit / --offset（默认全部；可重复 --apply 续跑，映射表 _meta/legacy_memories.json 幂等）；
- 确定性映射（不调用模型）：preference/profile/project/decision/lesson/other 按 §3.7 表；
  项目/决策未匹配到已知项目 → 只写 proposed learning_actions（trigger='migration'）；
- 备份：_meta/backups/<date>/ 下保存 memory_summary / AGENTS.md 旧文件；
- 旧 memories 表不修改、不删除（N8：本轮冻结只读）；
- 导出原始行 JSON 到 _meta/legacy_memories_export.json（只做迁移快照）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.cognition.migration import apply_migration, load_rows  # noqa: E402
from app.cognition.store import get_store  # noqa: E402
from app.config import get_settings  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="旧长期记忆迁移到文件认知库")
    parser.add_argument("--dry-run", action="store_true", help="只预览不落盘（默认）")
    parser.add_argument("--apply", action="store_true", help="实际应用迁移")
    parser.add_argument("--force", action="store_true", help="忽略已迁移映射强制重跑")
    parser.add_argument("--limit", type=int, default=None, help="最多处理条数")
    parser.add_argument("--offset", type=int, default=0, help="起始偏移")
    args = parser.parse_args()
    dry_run = not args.apply

    settings = get_settings()
    store = get_store(settings)

    from app.db.database import SessionLocal, db_ready, init_db

    if not db_ready:
        try:
            init_db()
        except Exception as exc:  # noqa: BLE001
            print(f"数据库不可用：{exc}", file=sys.stderr)
            return 1
    from app.db.database import SessionLocal as _SessionLocal, db_ready as _ready

    if not _ready or _SessionLocal is None:
        print("数据库不可用：无法读取旧 memories", file=sys.stderr)
        return 1
    db = _SessionLocal()
    try:
        rows = load_rows(db)
        if args.offset:
            rows = rows[args.offset :]
        if args.limit is not None and args.limit > 0:
            rows = rows[: args.limit]
        report = apply_migration(
            store, db, settings, rows=rows, dry_run=dry_run, force=args.force
        )
        if not dry_run:
            db.commit()
        print(json.dumps(report, ensure_ascii=False, indent=2)[:20000])
        print(f"模式：{'dry-run（未写盘）' if dry_run else 'apply（已应用）'}；rows={len(rows)}")
        return 0
    except Exception as exc:  # noqa: BLE001
        if not dry_run:
            db.rollback()
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())

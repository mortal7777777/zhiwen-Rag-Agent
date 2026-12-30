"""技能消化批处理 CLI（C3，N4/N5）。

用法（在 backend/ 下执行）：
    python scripts/dev/digest_skills.py --all            # 全量显式（非 system 可见技能）
    python scripts/dev/digest_skills.py --changed        # 仅启用且变更/缺失的技能
    python scripts/dev/digest_skills.py --one --name x   # 单个技能
    python scripts/dev/digest_skills.py --names a,b,c --force  # 定向批量重消化指定技能
    python scripts/dev/digest_skills.py --all --limit 50 --offset 100
    python scripts/dev/digest_skills.py --all --dry-run
    python scripts/dev/digest_skills.py --changed --force # 忽略哈希重跑

- 使用当前对话主模型（温度 0、关思考、60s），同一时刻只跑一个消化任务；
- 启动前从数据库加载 runtime_overrides（与后端使用同一活跃供应商/密钥）；
- 所有写入记 learning_actions(trigger='digest')（可经 /api/learning/actions/{id}/revert 撤销）；
- 进度/失败写 _meta/digest_report.json；中断后按哈希跳过已完成（续跑）；
- --dry-run 额外输出生命周期统计（active/outdated/skill_disabled/archived/
  proposed_principles 及 outdated/disabled/missing 明细名单）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.cognition.digest import SkillDigestService  # noqa: E402
from app.cognition.store import get_store  # noqa: E402
from app.config import get_settings  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="技能消化（主模型 → digest → 原则网）")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--all", action="store_true", help="全量可见非 system 技能")
    mode_group.add_argument("--changed", action="store_true", help="仅启用技能增量")
    mode_group.add_argument("--one", action="store_true", help="单个技能（配合 --name）")
    parser.add_argument("--name", default="", help="技能名（--one 必填）")
    parser.add_argument(
        "--names", default="", help="逗号分隔技能名（定向批量消化/重消化）"
    )
    parser.add_argument("--limit", type=int, default=None, help="本批最多处理数（分批限速）")
    parser.add_argument("--offset", type=int, default=0, help="本批起始偏移")
    parser.add_argument("--force", action="store_true", help="忽略内容哈希强制重跑")
    parser.add_argument("--include-disabled", action="store_true", help="changed 也覆盖未启用技能")
    parser.add_argument("--dry-run", action="store_true", help="只列出待消化不调用模型")
    args = parser.parse_args()

    names = [x.strip() for x in str(args.names or "").split(",") if x.strip()]
    mode = "one" if args.one else "all" if args.all else "changed"
    if names and not args.one and not args.all and not args.changed:
        mode = "all"
    if mode == "one" and not args.name.strip():
        print("--one 需要 --name", file=sys.stderr)
        return 2
    if args.one and names:
        print("--one 与 --names 不能同时使用", file=sys.stderr)
        return 2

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
        print("数据库不可用：无法写入消化审计", file=sys.stderr)
        return 1
    db = _SessionLocal()
    try:
        from app.runtime_config import load_overrides

        try:
            load_overrides(db)
        except Exception as exc:  # noqa: BLE001
            print(f"加载运行时设置失败（将回退环境变量配置）：{exc}", file=sys.stderr)
        service = SkillDigestService(settings, store=store)
        report = service.run(
            mode=mode,
            name=args.name or None,
            names=names or None,
            limit=args.limit,
            offset=args.offset,
            force=args.force,
            include_disabled=args.include_disabled,
            dry_run=args.dry_run,
            db=db,
        )
        db.commit()
        summary = {
            k: v
            for k, v in report.items()
            if k not in ("items",)
        }
        if args.dry_run:
            summary["lifecycle"] = service.lifecycle_summary(db=db)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print(f"技能条目 {len(report.get('items') or [])} 条；报告：{store.meta_dir / 'digest_report.json'}")
        return 0
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        print(f"消化失败：{exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())

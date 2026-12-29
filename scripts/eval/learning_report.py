"""认识能力元评价报告 CLI（N13）：只读确定性聚合，不自动改 prompt/配置。

用法（在 rag_knowledge_base/ 任意目录可跑）：
    python scripts/eval/learning_report.py --days 7
    python scripts/eval/learning_report.py --days 30 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))

from app.cognition.store import get_store  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.learning.report import build_learning_report, report_to_text  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="学习闭环认识能力周/月报告（只读）")
    parser.add_argument("--days", type=int, default=7, help="统计窗口天数（默认 7；月度用 30）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    settings = get_settings()
    from app.db.database import SessionLocal, db_ready, init_db

    if not db_ready:
        try:
            init_db()
        except Exception as exc:  # noqa: BLE001
            print(f"数据库不可用：{exc}", file=sys.stderr)
            return 1
    from app.db.database import SessionLocal as _SessionLocal, db_ready as _ready

    if not _ready or _SessionLocal is None:
        print("数据库不可用", file=sys.stderr)
        return 1
    db = _SessionLocal()
    try:
        report = build_learning_report(
            settings, db, days=args.days, store=get_store(settings)
        )
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(report_to_text(report))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())

"""一次性数据迁移：MySQL（或任意 SQLAlchemy 源库）→ 本地 SQLite（``zhiwen.db``）。

背景（2026-12-16 阶段 2A）：桌面基础版默认使用本地 SQLite（``<data_dir>/zhiwen.db``），
显式配置 ``MYSQL_URL`` 时仍走 MySQL。已有 MySQL 数据需要导入本地 SQLite 时运行本脚本：

用法（在 backend/ 下执行）：
    python scripts/dev/mysql_to_sqlite.py                    # 源=本机 MYSQL_URL（.env.local），目标=data_dir/zhiwen.db
    python scripts/dev/mysql_to_sqlite.py --dry-run          # 只统计各表行数，不写目标库
    python scripts/dev/mysql_to_sqlite.py --source "mysql+pymysql://user:pw@127.0.0.1:3306/rag_assistant?charset=utf8mb4" --target D:/zhiwen/data/zhiwen.db
    python scripts/dev/mysql_to_sqlite.py --overwrite        # 覆盖已存在的目标库（先写临时文件，成功后原子替换）

实现要点：
- 表顺序取 ``Base.metadata.sorted_tables``（父表先于子表，满足外键）；
- 目标库用当前模型 ``create_all`` 建表并写入 Alembic head 标记（与后端全新初始化一致）；
- 按列名取交集（源库缺列时跳过并告警），批量插入（每批 500 行）；
- 默认只写同目录临时文件，全部成功后才替换目标文件，失败不留下半成品库。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import create_engine, func, inspect as sa_inspect, select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import database  # noqa: E402
from app.db.database import Base  # noqa: E402
import app.db.models  # noqa: F401,E402 - 注册全部模型


def load_local_env() -> None:
    """与 run.py 同语义：从 backend/.env.local 补缺失环境变量（不覆盖已有）。"""
    env_file = BACKEND_ROOT / ".env.local"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _sqlite_file_path(url: str) -> Path | None:
    """SQLite 文件库的路径；内存库/非 SQLite 返回 None。"""
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return None
    database_name = parsed.database or ""
    if not database_name or database_name == ":memory:" or str(
        parsed.query.get("mode", "")
    ) == "memory":
        return None
    return Path(database_name)


def _remove_sqlite_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(str(path) + suffix)
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass


def _normalize_value(value: Any):
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str) and value.startswith("0000-00-00"):
        # MySQL 零日期（DATETIME 不支持 0000-00-00，按空值处理）
        return None
    return value


def _target_has_data(url: str) -> bool:
    """目标库是否已有数据（SQLite 文件非空即视为已存在；其它方言查表）。"""
    path = _sqlite_file_path(url)
    if path is not None:
        return path.exists() and path.stat().st_size > 0
    try:
        engine = create_engine(url)
        try:
            inspector = sa_inspect(engine)
            names = inspector.get_table_names()
            if not names:
                return False
            with engine.connect() as conn:
                return any(
                    conn.execute(text(f"SELECT 1 FROM {name} LIMIT 1")).first()
                    is not None
                    for name in names
                )
        finally:
            engine.dispose()
    except Exception:
        return False


def _source_tables(source_engine) -> list[tuple[Any, list[str]]]:
    """返回 [(table, 可拷贝列名列表)]，保持 metadata.sorted_tables 顺序。"""
    inspector = sa_inspect(source_engine)
    existing = set(inspector.get_table_names())
    plan: list[tuple[Any, list[str]]] = []
    for table in Base.metadata.sorted_tables:
        if table.name not in existing:
            continue
        source_cols = {col["name"] for col in inspector.get_columns(table.name)}
        cols = [col.name for col in table.columns if col.name in source_cols]
        if not cols:
            continue
        plan.append((table, cols))
    return plan


def _iter_rows(source_conn, table, cols: list[str], batch_size: int):
    result = source_conn.execute(select(*[table.c[name] for name in cols]))
    try:
        while True:
            batch = result.fetchmany(batch_size)
            if not batch:
                break
            yield [
                {name: _normalize_value(value) for name, value in zip(cols, row)}
                for row in batch
            ]
    finally:
        result.close()


def copy_database(
    source_url: str,
    target_url: str,
    *,
    dry_run: bool = False,
    overwrite: bool = False,
    batch_size: int = 500,
) -> dict:
    """把 source_url 的全部模型表复制到 target_url（新建/覆盖 SQLite）。

    返回 ``{"dry_run", "source", "target", "tables": {name: count}, "total",
    "skipped": [names]}``。``source`` 输出时会去掉密码。
    """
    source_parsed = make_url(source_url)
    target_parsed = make_url(target_url)
    source_display = source_parsed.render_as_string(hide_password=True)
    target_display = target_parsed.render_as_string(hide_password=True)

    source_engine = database.create_db_engine(source_url)
    try:
        plan = _source_tables(source_engine)
        skipped = [
            table.name
            for table in Base.metadata.sorted_tables
            if table.name not in {item[0].name for item in plan}
        ]
        if dry_run:
            counts: dict[str, int] = {}
            with source_engine.connect() as conn:
                for table, _cols in plan:
                    counts[table.name] = int(
                        conn.execute(
                            select(func.count()).select_from(table)
                        ).scalar()
                        or 0
                    )
            return {
                "dry_run": True,
                "source": source_display,
                "target": target_display,
                "tables": counts,
                "total": sum(counts.values()),
                "skipped": skipped,
            }

        if _target_has_data(target_url) and not overwrite:
            raise FileExistsError(
                f"目标库已存在且非空：{target_display}（确认覆盖请加 --overwrite）"
            )

        # SQLite 文件库：写临时文件，全部成功后再原子替换
        target_path = _sqlite_file_path(target_url)
        work_url = target_url
        tmp_path: Path | None = None
        if target_path is not None:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = Path(str(target_path) + ".importing")
            _remove_sqlite_files(tmp_path)
            work_url = (
                target_parsed.set(database=tmp_path.as_posix()).render_as_string(
                    hide_password=False
                )
            )

        target_engine = database.create_db_engine(work_url)
        counts = {}
        try:
            if target_path is None and overwrite and _target_has_data(target_url):
                Base.metadata.drop_all(target_engine)
            Base.metadata.create_all(target_engine)
            database._stamp_alembic_head(target_engine)
            for table, cols in plan:
                inserted = 0
                with source_engine.connect() as sconn:
                    for batch in _iter_rows(sconn, table, cols, batch_size):
                        with target_engine.begin() as tconn:
                            tconn.execute(table.insert(), batch)
                        inserted += len(batch)
                counts[table.name] = inserted
            # 校验行数一致
            with target_engine.connect() as tconn:
                for table, _cols in plan:
                    actual = int(
                        tconn.execute(
                            select(func.count()).select_from(table)
                        ).scalar()
                        or 0
                    )
                    expected = counts[table.name]
                    if actual != expected:
                        raise RuntimeError(
                            f"表 {table.name} 行数校验失败：期望 {expected}，实际 {actual}"
                        )
        finally:
            target_engine.dispose()

        if tmp_path is not None and target_path is not None:
            if target_path.exists():
                _remove_sqlite_files(target_path)
            os.replace(tmp_path, target_path)
            for suffix in ("-wal", "-shm", "-journal"):
                leftover = Path(str(tmp_path) + suffix)
                try:
                    leftover.unlink()
                except FileNotFoundError:
                    pass

        return {
            "dry_run": False,
            "source": source_display,
            "target": target_display,
            "tables": counts,
            "total": sum(counts.values()),
            "skipped": skipped,
        }
    finally:
        source_engine.dispose()


def _default_source_url() -> str:
    load_local_env()
    settings = get_settings()
    url = str(getattr(settings, "mysql_url", "") or "").strip()
    if url:
        return url
    raise SystemExit(
        "未配置源 MySQL：请设置 MYSQL_URL（backend/.env.local）或用 --source 指定连接串"
    )


def _default_target_url() -> str:
    """默认目标始终是本地 SQLite（即使源库通过 MYSQL_URL 配置）。"""
    return database._sqlite_url_for(get_settings())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 MySQL 数据一次性导入本地 SQLite（zhiwen.db）"
    )
    parser.add_argument("--source", default="", help="源数据库连接串（默认 MYSQL_URL）")
    parser.add_argument(
        "--target",
        default="",
        help="目标（默认 <data_dir>/zhiwen.db；可传 sqlite 文件路径或 sqlite:/// URL）",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只统计各表行数，不写目标库"
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="覆盖已存在的非空目标库"
    )
    parser.add_argument("--batch-size", type=int, default=500, help="每批插入行数")
    parser.add_argument(
        "--json", action="store_true", help="机器可读输出（JSON）"
    )
    args = parser.parse_args(argv)

    source_url = args.source.strip() or _default_source_url()
    target_arg = args.target.strip()
    if target_arg:
        target_url = (
            target_arg
            if "://" in target_arg
            else f"sqlite:///{Path(target_arg).expanduser().resolve().as_posix()}"
        )
    else:
        target_url = _default_target_url()

    try:
        result = copy_database(
            source_url,
            target_url,
            dry_run=args.dry_run,
            overwrite=args.overwrite,
            batch_size=max(1, int(args.batch_size)),
        )
    except Exception as exc:  # noqa: BLE001 - CLI 统一错误输出
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1

    import json

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    mode = "DRY-RUN（未写入）" if result["dry_run"] else "已导入"
    print(f"{mode}：{result['source']} → {result['target']}")
    for name, count in result["tables"].items():
        print(f"  {name}: {count}")
    if result["skipped"]:
        print(f"  源库缺失（跳过）：{', '.join(result['skipped'])}")
    print(f"合计 {result['total']} 行 / {len(result['tables'])} 张表")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

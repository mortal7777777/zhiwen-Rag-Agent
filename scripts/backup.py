#!/usr/bin/env python3
"""备份知问个人服务器：MySQL + /data（文档）+ /meta（索引账本/解析缓存）
+ /data_versions（同名重传的历史版本归档）。

用法（在仓库根目录，stack 需已启动）：
    python scripts/backup.py
    python scripts/backup.py --out D:/zhiwen-backups
    python scripts/backup.py --exclude './traces' --exclude './ocr_cache'

产物：
    <out>/<timestamp>/mysql.sql
    <out>/<timestamp>/app-data.tar.gz
    <out>/<timestamp>/app-meta.tar.gz
    <out>/<timestamp>/app-versions.tar.gz
    <out>/<timestamp>/manifest.json

注意：
- .env 不在备份内（含密钥）；请单独离线保管。
- OpenSearch 物理索引不在备份内：它可以从 /data 重建，恢复后按需
  POST /api/index/rebuild。
- 恢复步骤见 docs/SERVER_OPS.md。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, check=True, **kwargs)


def _compose(*args: str, **kwargs) -> subprocess.CompletedProcess:
    return _run(["docker", "compose", *args], **kwargs)


def _service_running(service: str) -> bool:
    result = subprocess.run(
        ["docker", "compose", "ps", "-q", service],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    return bool(result.stdout.strip())


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except Exception:
        return ""


def _archive(service: str, container_path: str, target: Path, excludes: list[str]) -> None:
    cmd = ["docker", "compose", "exec", "-T", service, "tar", "czf", "-", "-C", container_path]
    for pattern in excludes:
        cmd.append(f"--exclude={pattern}")
    cmd.append(".")
    with target.open("wb") as fh:
        _run(cmd, stdout=fh)


def _container_dir_exists(service: str, container_path: str) -> bool:
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", service, "sh", "-c", f"test -d {container_path}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="备份知问：MySQL + data + meta + versions")
    parser.add_argument("--out", default="backups", help="备份根目录（默认 backups）")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="传给 tar 的排除模式，可重复，如 --exclude './traces'",
    )
    parser.add_argument("--skip-mysql", action="store_true", help="跳过 MySQL 导出")
    parser.add_argument("--skip-data", action="store_true", help="跳过 /data 文档卷")
    parser.add_argument("--skip-meta", action="store_true", help="跳过 /meta 元数据卷")
    parser.add_argument(
        "--skip-versions", action="store_true", help="跳过 /data_versions 历史版本卷"
    )
    args = parser.parse_args()

    if shutil.which("docker") is None:
        print("未找到 docker，请在宿主机安装 Docker Desktop/Engine 后重试。", file=sys.stderr)
        return 2

    if not _service_running("backend"):
        print("backend 容器未运行。请先 docker compose up -d，再执行备份。", file=sys.stderr)
        return 2

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = (ROOT / args.out).resolve()
    backup_dir = out_dir / stamp
    backup_dir.mkdir(parents=True, exist_ok=True)

    manifest: dict = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": _git_commit(),
        "host": str(ROOT),
        "excludes": args.exclude,
        "files": {},
        "notes": [
            ".env 未备份（含密钥），请单独离线保管",
            "OpenSearch 索引未备份，恢复后可从 /data 重建",
        ],
    }

    try:
        if not args.skip_mysql:
            print("[1/4] 导出 MySQL ...")
            dump = backup_dir / "mysql.sql"
            with dump.open("wb") as fh:
                _compose(
                    "exec",
                    "-T",
                    "mysql",
                    "sh",
                    "-c",
                    'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot '
                    "--single-transaction --routines --triggers "
                    "--default-character-set=utf8mb4 rag_assistant",
                    stdout=fh,
                )
            manifest["files"]["mysql.sql"] = dump.stat().st_size

        if not args.skip_data:
            print("[2/4] 打包 /data ...")
            data = backup_dir / "app-data.tar.gz"
            _archive("backend", "/data", data, args.exclude)
            manifest["files"]["app-data.tar.gz"] = data.stat().st_size

        if not args.skip_meta:
            print("[3/4] 打包 /meta ...")
            meta = backup_dir / "app-meta.tar.gz"
            _archive("backend", "/meta", meta, args.exclude)
            manifest["files"]["app-meta.tar.gz"] = meta.stat().st_size

        if not args.skip_versions:
            if _container_dir_exists("backend", "/data_versions"):
                print("[4/4] 打包 /data_versions ...")
                versions = backup_dir / "app-versions.tar.gz"
                _archive("backend", "/data_versions", versions, args.exclude)
                manifest["files"]["app-versions.tar.gz"] = versions.stat().st_size
            else:
                print("[4/4] 跳过 /data_versions（容器未挂载该目录，旧部署无历史版本卷）")
    except subprocess.CalledProcessError as exc:
        print(f"备份失败：命令退出码 {exc.returncode}；已生成的文件保留在 {backup_dir}", file=sys.stderr)
        return 1

    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    total = sum(manifest["files"].values())
    print(f"完成：{backup_dir}（{total / 1024 / 1024:.1f} MB）")
    print("恢复步骤见 docs/SERVER_OPS.md 「恢复」一节。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

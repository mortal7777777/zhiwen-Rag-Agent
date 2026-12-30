#!/usr/bin/env python3
"""OpenSearch 快照运维：注册仓库、创建/查看/恢复/删除快照。

为什么需要：`scripts/backup.py` 不备份 OpenSearch 物理索引，恢复靠从
`data/` 全量重建（62k 块，分钟到小时级）。原生快照是增量的，重建/换模型
前打一枪，出问题可快速回滚。

前提：OpenSearch 的 `config/opensearch.yml` 必须配置 `path.repo` 并重启；
本脚本不自动改配置，只给出可操作指引。

用法（仓库根目录）：
    python scripts/opensearch_snapshot.py check
    python scripts/opensearch_snapshot.py register --path D:/AI/opensearch-snapshots
    python scripts/opensearch_snapshot.py create --name snap_20261207
    python scripts/opensearch_snapshot.py list
    python scripts/opensearch_snapshot.py restore --name snap_20261207 --suffix _restored
    python scripts/opensearch_snapshot.py delete --name snap_20261207
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

import httpx

BASE = os.environ.get("OPENSEARCH_URL", "http://localhost:9200").rstrip("/")
REPO = "zhiwen_backups"

GUIDE = """未检测到可用的 fs 快照仓库。请先：
1) 编辑 <opensearch>/config/opensearch.yml，追加（Windows 路径用正斜杠）：
   path.repo: ["D:/AI/opensearch-snapshots"]
2) 重启 OpenSearch；
3) 重新执行：python scripts/opensearch_snapshot.py register --path D:/AI/opensearch-snapshots
"""


def _client() -> httpx.Client:
    # 本机 OpenSearch 必须绕过系统代理（与 store.py 同因：FlClash 接管后
    # 本地 9200 请求会经代理层超时）。
    return httpx.Client(base_url=BASE, timeout=30.0, trust_env=False)


def _request(client: httpx.Client, method: str, path: str, **kwargs):
    response = client.request(method, path, **kwargs)
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 - 非 JSON 错误页
        data = {}
    if response.status_code >= 400:
        detail = (
            json.dumps(data, ensure_ascii=False)[:800]
            if data
            else response.text[:800]
        )
        print(f"HTTP {response.status_code} {method} {path}", file=sys.stderr)
        if detail:
            print(detail, file=sys.stderr)
        return None
    return data


def cmd_check(args) -> int:
    with _client() as client:
        repos = _request(client, "GET", "/_snapshot/_all")
        if repos is None:
            return 1
        if not repos:
            print("没有已注册的快照仓库。\n" + GUIDE)
            return 1
        print(f"OpenSearch: {BASE}")
        print("已注册的快照仓库：")
        for name, item in repos.items():
            settings = (item or {}).get("settings") or {}
            print(f"  - {name}: type={item.get('type')} location={settings.get('location')}")
        if REPO not in repos:
            print(f"\n提示：ZhiWen 默认仓库名 {REPO} 尚未注册。")
            print(GUIDE)
        return 0


def cmd_register(args) -> int:
    location = args.path
    if not location:
        print("必须传 --path（快照目录，需与 opensearch.yml 的 path.repo 一致）", file=sys.stderr)
        return 2
    body = {"type": "fs", "settings": {"location": location, "compress": True}}
    with _client() as client:
        data = _request(client, "PUT", f"/_snapshot/{REPO}", json=body)
        if data is None:
            print(GUIDE)
            return 1
        print(f"快照仓库 {REPO} 已注册：{location}")
        print(f"创建快照：python scripts/opensearch_snapshot.py create --name snap_{datetime.now():%Y%m%d_%H%M%S}")
        return 0


def cmd_create(args) -> int:
    name = args.name or f"snap_{datetime.now():%Y%m%d_%H%M%S}"
    body = {
        "indices": args.indices,
        "include_global_state": False,
        "ignore_unavailable": True,
        "partial": False,
    }
    with _client() as client:
        data = _request(
            client,
            "PUT",
            f"/_snapshot/{REPO}/{name}?wait_for_completion=false",
            json=body,
        )
        if data is None:
            print("创建失败。若提示 repository_missing / path.repo，请先执行 register。\n" + GUIDE)
            return 1
        print(f"快照已提交：{REPO}/{name}（indices={args.indices}）")
        print("查看状态：python scripts/opensearch_snapshot.py list")
        return 0


def cmd_list(args) -> int:
    with _client() as client:
        data = _request(client, "GET", f"/_snapshot/{REPO}/_all")
        if data is None:
            print("仓库不存在或未注册。\n" + GUIDE)
            return 1
        snapshots = data.get("snapshots") or []
        if not snapshots:
            print(f"仓库 {REPO} 还没有快照。")
            return 0
        print(f"仓库 {REPO} 的快照（{len(snapshots)}）：")
        for item in snapshots:
            print(
                f"  - {item.get('snapshot')}: state={item.get('state')} "
                f"start={item.get('start_time')} end={item.get('end_time')} "
                f"indices={(item.get('indices') or [])[:4]}"
            )
        return 0


def cmd_restore(args) -> int:
    if not args.name:
        print("必须传 --name（先用 list 查看）", file=sys.stderr)
        return 2
    suffix = args.suffix or "_restored"
    body = {
        "indices": args.indices,
        "include_global_state": False,
        "ignore_unavailable": True,
        "rename_pattern": "(.+)",
        "rename_replacement": "$1" + suffix,
    }
    with _client() as client:
        data = _request(
            client,
            "POST",
            f"/_snapshot/{REPO}/{args.name}/_restore?wait_for_completion=false",
            json=body,
        )
        if data is None:
            return 1
        print(f"恢复已提交：{args.name} → 索引名追加后缀 {suffix}")
        print("恢复完成后，把别名的指向切到恢复出的物理索引（或停写后原地 restore）。")
        return 0


def cmd_delete(args) -> int:
    if not args.name:
        print("必须传 --name", file=sys.stderr)
        return 2
    with _client() as client:
        data = _request(client, "DELETE", f"/_snapshot/{REPO}/{args.name}")
        if data is None:
            return 1
        print(f"快照已删除：{args.name}")
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OpenSearch 快照运维（ZhiWen）")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="检查快照仓库与配置")
    check.set_defaults(func=cmd_check)

    register = sub.add_parser("register", help="注册 fs 快照仓库")
    register.add_argument("--path", required=True, help="快照目录（与 path.repo 一致）")
    register.set_defaults(func=cmd_register)

    create = sub.add_parser("create", help="创建快照")
    create.add_argument("--name", default="", help="快照名（默认按时间戳）")
    create.add_argument("--indices", default="zhiwen*", help="索引模式，默认 zhiwen*")
    create.set_defaults(func=cmd_create)

    listing = sub.add_parser("list", help="列出快照")
    listing.set_defaults(func=cmd_list)

    restore = sub.add_parser("restore", help="恢复快照（默认重命名，避免覆盖在线索引）")
    restore.add_argument("--name", required=True, help="快照名")
    restore.add_argument("--indices", default="zhiwen*", help="索引模式，默认 zhiwen*")
    restore.add_argument("--suffix", default="_restored", help="恢复索引名后缀")
    restore.set_defaults(func=cmd_restore)

    delete = sub.add_parser("delete", help="删除快照")
    delete.add_argument("--name", required=True, help="快照名")
    delete.set_defaults(func=cmd_delete)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except httpx.HTTPError as exc:
        print(f"连接 OpenSearch 失败（{BASE}）：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

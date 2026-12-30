#!/usr/bin/env python3
"""下载 full 模式所需的本地 BGE 模型（只需标准库）。

产物（默认根目录 = 仓库上一级的 local_models/）：
  bge-base-zh-v1.5/                         平铺目录（EMBEDDING_MODEL_DIR）
  models--BAAI--bge-reranker-v2-m3/         HF 缓存布局（RERANKER_CACHE_DIR）
    ├── refs/main                           revision
    └── snapshots/<revision>/...            模型文件

数据源：
  - huggingface：--hf-endpoint 或环境变量 HF_ENDPOINT（国内可用 https://hf-mirror.com）
  - modelscope：--modelscope-endpoint（默认 https://modelscope.cn）
  - auto（默认）：先试 HF，失败自动回退 ModelScope

校验：文件大小 + sha256（HF LFS / ModelScope）；HF 普通小文件按 git blob sha1 校验。

用法：
  python scripts/download_models.py                  # 缺什么下什么，自动选源
  HF_ENDPOINT=https://hf-mirror.com python scripts/download_models.py
  python scripts/download_models.py --source modelscope
  python scripts/download_models.py --check          # 只校验现有文件
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TARGET = ROOT.parent / "local_models"
USER_AGENT = "zhiwen-model-downloader/1.0"

# 非推理必需、且 HF/ModelScope 两边常不一致的元数据：缺失/大小不同只告警
OPTIONAL_FILES = {".gitattributes", "README.md", "configuration.json"}

REPOS: dict[str, dict] = {
    "embedding": {
        "repo": "BAAI/bge-base-zh-v1.5",
        "layout": "flat",
        "dir_name": "bge-base-zh-v1.5",
        "size_hint": "约 410MB",
    },
    "reranker": {
        "repo": "BAAI/bge-reranker-v2-m3",
        "layout": "hf_cache",
        "dir_name": "models--BAAI--bge-reranker-v2-m3",
        "size_hint": "约 2.2GB",
    },
}


@dataclass
class FileMeta:
    path: str
    size: int = 0
    sha256: str | None = None
    blob_sha1: str | None = None


@dataclass
class RepoMeta:
    revision: str
    source: str
    endpoint: str
    files: list[FileMeta] = field(default_factory=list)


def _http_json(url: str, timeout: float) -> object:
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def list_huggingface(endpoint: str, repo: str, timeout: float) -> RepoMeta:
    base = endpoint.rstrip("/")
    info = _http_json(f"{base}/api/models/{repo}", timeout)
    if not isinstance(info, dict):
        raise RuntimeError("HF 模型信息格式异常")
    revision = str(info.get("sha") or "main")
    tree = _http_json(f"{base}/api/models/{repo}/tree/main?recursive=true", timeout)
    if not isinstance(tree, list):
        raise RuntimeError("HF 文件列表格式异常")
    files: list[FileMeta] = []
    for entry in tree:
        if not isinstance(entry, dict) or entry.get("type") != "file":
            continue
        path = str(entry.get("path") or "")
        if not path:
            continue
        lfs = entry.get("lfs") or {}
        files.append(
            FileMeta(
                path=path,
                size=int(entry.get("size") or 0),
                sha256=str(lfs.get("oid") or "").lower() or None,
                blob_sha1=None if lfs else str(entry.get("oid") or "") or None,
            )
        )
    if not files:
        raise RuntimeError("HF 未返回任何文件")
    return RepoMeta(revision=revision, source="huggingface", endpoint=base, files=files)


def list_modelscope(endpoint: str, repo: str, timeout: float) -> RepoMeta:
    base = endpoint.rstrip("/")
    files: list[FileMeta] = []
    revision_holder: list[str] = []

    def walk(root: str, depth: int) -> None:
        if depth > 5:
            return
        quoted_root = urllib.parse.quote(root, safe="")
        url = (
            f"{base}/api/v1/models/{repo}/repo/files"
            f"?Revision=master&Root={quoted_root}"
        )
        payload = _http_json(url, timeout)
        if not isinstance(payload, dict):
            raise RuntimeError("ModelScope 返回格式异常")
        data = payload.get("Data") or payload.get("data") or {}
        if not isinstance(data, dict):
            raise RuntimeError("ModelScope 返回缺少 Data")
        if not revision_holder:
            revision_holder.append(
                str(
                    data.get("Revision")
                    or data.get("CommitID")
                    or data.get("RevisionId")
                    or "master"
                )
            )
        entries = data.get("Files") or data.get("files") or []
        if not isinstance(entries, list):
            raise RuntimeError("ModelScope 文件列表格式异常")
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("Type") or entry.get("type") or "").lower()
            path = str(
                entry.get("Path") or entry.get("path") or entry.get("Name") or ""
            ).lstrip("/")
            if not path:
                continue
            if kind in ("tree", "dir", "directory"):
                walk(path, depth + 1)
                continue
            sha = entry.get("Sha256") or entry.get("sha256") or entry.get("SHA256")
            files.append(
                FileMeta(
                    path=path,
                    size=int(entry.get("Size") or entry.get("size") or 0),
                    sha256=str(sha).lower() if sha else None,
                )
            )

    walk("", 0)
    if not files:
        raise RuntimeError("ModelScope 未返回任何文件（repo 或分支不存在？）")
    # 去重（递归响应偶发重复父目录条目）
    unique: dict[str, FileMeta] = {}
    for item in files:
        unique.setdefault(item.path, item)
    return RepoMeta(
        revision=revision_holder[0] if revision_holder else "master",
        source="modelscope",
        endpoint=base,
        files=list(unique.values()),
    )


def file_url(meta: RepoMeta, repo: str, path: str) -> str:
    quoted = urllib.parse.quote(path, safe="/")
    if meta.source == "modelscope":
        return f"{meta.endpoint}/models/{repo}/resolve/{meta.revision}/{quoted}"
    return f"{meta.endpoint}/{repo}/resolve/main/{quoted}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(4 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_blob_sha1(path: Path) -> str:
    size = path.stat().st_size
    h = hashlib.sha1()
    h.update(f"blob {size}\0".encode())
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(4 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_file(path: Path, meta: FileMeta, deep: bool) -> tuple[bool, str]:
    if not path.exists():
        return False, "缺失"
    size = path.stat().st_size
    if meta.size and size != meta.size:
        return False, f"大小不符 {size} != {meta.size}"
    if not deep:
        return True, "ok"
    if meta.sha256:
        actual = _sha256(path)
        if actual != meta.sha256:
            return False, f"sha256 不符 {actual[:12]}… != {meta.sha256[:12]}…"
    elif meta.blob_sha1:
        actual = _git_blob_sha1(path)
        if actual != meta.blob_sha1:
            return False, f"git blob sha1 不符 {actual[:12]}… != {meta.blob_sha1[:12]}…"
    return True, "ok"


def _is_local_url(url: str) -> bool:
    import re

    return bool(
        re.match(
            r"^https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:/|$)",
            str(url or "").strip(),
            re.I,
        )
    )


def _make_http_client(timeout: float, *, local: bool):
    """出站客户端：本机直连，远端走系统代理回退直连（与后端 network 一致）。"""
    import httpx

    root = Path(__file__).resolve().parents[1]
    backend_root = root / "backend"
    if str(backend_root) not in sys.path and (backend_root / "app" / "network.py").exists():
        sys.path.insert(0, str(backend_root))
    try:
        from app.network import make_httpx_client, make_local_client

        factory = make_local_client if local else make_httpx_client
        client = factory(timeout=timeout, follow_redirects=True)
    except Exception:  # noqa: BLE001 - 脱离后端单独运行脚本时回退原生 httpx
        client = httpx.Client(timeout=timeout, follow_redirects=True)
    return client


def download_file(
    url: str,
    dest: Path,
    meta: FileMeta,
    timeout: float,
    progress_cb=None,
) -> None:
    """下载单个文件到 .part 后原子替换；支持 Range 续传与进度回调。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    offset = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": USER_AGENT}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    import httpx

    with _make_http_client(timeout, local=_is_local_url(url)) as client:
        try:
            with client.stream("GET", url, headers=headers) as resp:
                status = resp.status_code
                if status == 416 and part.exists() and meta.size and part.stat().st_size == meta.size:
                    os.replace(part, dest)
                    return
                if status >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {status}", request=resp.request, response=resp
                    )
                if offset and status != 206:
                    offset = 0  # 服务端不支持 Range：从头重下
                mode = "ab" if offset else "wb"
                content_length = resp.headers.get("content-length")
                total = meta.size or 0
                if not total and content_length and str(content_length).isdigit():
                    total = int(str(content_length)) + offset
                done = offset
                with open(part, mode) as fh:
                    for chunk in resp.iter_bytes(chunk_size=1 << 20):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        done += len(chunk)
                        if progress_cb is not None:
                            try:
                                progress_cb(done, total)
                            except Exception:  # noqa: BLE001 - 进度回调失败不影响下载
                                pass
        except Exception:
            raise
    os.replace(part, dest)


def _write_manifest(
    target_dir: Path, repo: str, meta: RepoMeta, results: dict[str, str]
) -> None:
    payload = {
        "repo": repo,
        "source": meta.source,
        "endpoint": meta.endpoint,
        "revision": meta.revision,
        "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": {
            f.path: {
                "size": f.size,
                "sha256": f.sha256,
                "blob_sha1": f.blob_sha1,
                "status": results.get(f.path, ""),
            }
            for f in meta.files
        },
    }
    (target_dir / "download_manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _write_cache_refs(target_dir: Path, meta: RepoMeta) -> None:
    refs = target_dir / "refs"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "main").write_text(meta.revision + "\n", encoding="utf-8")
    trees = target_dir / "trees"
    trees.mkdir(parents=True, exist_ok=True)
    tree_payload = {
        "format_version": 1,
        "files": {
            f.path: {
                "size": f.size,
                **({"blob_id": f.blob_sha1} if f.blob_sha1 else {}),
            }
            for f in meta.files
        },
    }
    (trees / f"{meta.revision}.json").write_text(
        json.dumps(tree_payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )


def sync_repo(
    key: str,
    spec: dict,
    target_root: Path,
    source: str,
    hf_endpoint: str,
    ms_endpoint: str,
    timeout: float,
    check_only: bool,
    force: bool,
    deep: bool,
    *,
    progress_cb=None,
    verbose: bool = True,
) -> int:
    repo = spec["repo"]
    target_dir = target_root / spec["dir_name"]

    def emit(event: dict) -> None:
        if progress_cb is not None:
            try:
                progress_cb(event)
            except Exception:  # noqa: BLE001
                pass

    if verbose:
        print(f"\n== {key}: {repo} -> {target_dir}")
    emit({"phase": "start", "key": key, "repo": repo, "dir": spec["dir_name"]})

    sources: list[str]
    if source == "auto":
        sources = ["huggingface", "modelscope"]
    elif source == "auto_cn":
        sources = ["modelscope", "huggingface"]
    else:
        sources = [source]
    meta: RepoMeta | None = None
    errors: list[str] = []
    for src in sources:
        try:
            probe_timeout = (
                min(timeout, 10.0) if src == "huggingface" and source.startswith("auto") else timeout
            )
            emit({"phase": "listing", "key": key, "source": src})
            if src == "huggingface":
                meta = list_huggingface(hf_endpoint, repo, probe_timeout)
            else:
                meta = list_modelscope(ms_endpoint, repo, probe_timeout)
            if verbose:
                print(
                    f"   源：{src}（{meta.endpoint}），revision={meta.revision}，文件 {len(meta.files)} 个"
                )
            emit(
                {
                    "phase": "listed",
                    "key": key,
                    "source": src,
                    "revision": meta.revision,
                    "files": len(meta.files),
                }
            )
            break
        except Exception as exc:  # noqa: BLE001 - 自动选源需要尝试下一个
            errors.append(f"{src}: {type(exc).__name__}: {exc}")
            if verbose:
                print(f"   {src} 不可用：{exc}")
            emit({"phase": "source_failed", "key": key, "source": src, "error": str(exc)[:200]})
    if meta is None:
        if verbose:
            print("   所有数据源都不可用：", file=sys.stderr)
            for err in errors:
                print("    - " + err, file=sys.stderr)
        emit({"phase": "failed", "key": key, "error": "所有数据源都不可用：" + "; ".join(errors)[:500]})
        return 1

    if spec["layout"] == "hf_cache":
        files_dir = target_dir / "snapshots" / meta.revision
    else:
        files_dir = target_dir
    files_dir.mkdir(parents=True, exist_ok=True)

    failures = 0
    results: dict[str, str] = {}
    total_files = len(meta.files)
    for index, item in enumerate(meta.files):
        dest = files_dir / item.path
        ok, reason = verify_file(dest, item, deep=deep)
        if ok and not force:
            results[item.path] = "skip"
            emit(
                {
                    "phase": "file",
                    "key": key,
                    "path": item.path,
                    "index": index,
                    "total": total_files,
                    "skipped": True,
                }
            )
            continue
        if check_only:
            if item.path in OPTIONAL_FILES:
                if verbose:
                    print(f"   [WARN] {item.path}: {reason}（可选文件，不影响推理）")
                results[item.path] = "optional"
                continue
            if verbose:
                print(f"   [FAIL] {item.path}: {reason}")
            failures += 1
            continue
        part = dest.with_name(dest.name + ".part")
        if force and part.exists():
            part.unlink()
        if verbose:
            print(f"   下载 {item.path}（{item.size / 1e6:.1f} MB）")
        emit(
            {
                "phase": "file",
                "key": key,
                "path": item.path,
                "index": index,
                "total": total_files,
                "bytes_total": item.size or 0,
            }
        )
        last_pct = [-1]

        def _on_bytes(done: int, total: int, _index=index, _path=item.path) -> None:
            emit(
                {
                    "phase": "bytes",
                    "key": key,
                    "path": _path,
                    "index": _index,
                    "total": total_files,
                    "bytes_done": done,
                    "bytes_total": total or (item.size or 0),
                }
            )
            if verbose and total and total > 50 << 20:
                pct = int(done * 100 / total)
                if pct >= last_pct[0] + 10:
                    last_pct[0] = pct
                    print(f"    {pct:3d}%  {done / 1e6:.0f}/{total / 1e6:.0f} MB", flush=True)

        try:
            download_file(file_url(meta, repo, item.path), dest, item, timeout, progress_cb=_on_bytes)
        except Exception as exc:  # noqa: BLE001 - 单文件失败继续下一个
            if verbose:
                print(f"   [FAIL] {item.path}: {type(exc).__name__}: {exc}", file=sys.stderr)
            emit({"phase": "file_failed", "key": key, "path": item.path, "error": str(exc)[:200]})
            failures += 1
            continue
        ok, reason = verify_file(dest, item, deep=True)
        if not ok:
            if item.path in OPTIONAL_FILES:
                if verbose:
                    print(f"   [WARN] {item.path}: 校验失败（{reason}；可选文件）", file=sys.stderr)
                results[item.path] = "optional"
                continue
            if verbose:
                print(f"   [FAIL] {item.path}: 校验失败（{reason}）", file=sys.stderr)
            emit({"phase": "file_failed", "key": key, "path": item.path, "error": reason})
            failures += 1
        else:
            results[item.path] = "ok"
            emit({"phase": "file_done", "key": key, "path": item.path, "index": index, "total": total_files})

    if check_only:
        passed = total_files - failures
        if verbose:
            print(f"   校验：{passed} 个通过，{failures} 个异常")
        return 0 if failures == 0 else 2

    _write_manifest(target_dir, repo, meta, results)
    if spec["layout"] == "hf_cache":
        _write_cache_refs(target_dir, meta)
    if verbose:
        print(f"   完成：{total_files - failures}/{total_files} 个文件就绪")
    emit({"phase": "done", "key": key, "failures": failures, "total": total_files})
    return 0 if failures == 0 else 1


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 老 Python/重定向流可能不支持
            pass
    parser = argparse.ArgumentParser(description="下载 full 模式所需的本地 BGE 模型")
    parser.add_argument("--target", default=str(DEFAULT_TARGET), help="模型根目录")
    parser.add_argument(
        "--source",
        choices=("auto", "huggingface", "modelscope"),
        default="auto",
        help="模型源（默认 auto：HF 失败回退 ModelScope）",
    )
    parser.add_argument(
        "--hf-endpoint",
        default=os.environ.get("HF_ENDPOINT", "https://huggingface.co"),
        help="HF 端点（国内可用 https://hf-mirror.com）",
    )
    parser.add_argument(
        "--modelscope-endpoint",
        default=os.environ.get("MODELSCOPE_ENDPOINT", "https://modelscope.cn"),
        help="ModelScope 端点",
    )
    parser.add_argument(
        "--repos",
        default="all",
        help="all 或逗号分隔：embedding,reranker",
    )
    parser.add_argument("--check", action="store_true", help="只校验现有文件，不下载")
    parser.add_argument("--force", action="store_true", help="强制重新下载")
    parser.add_argument(
        "--deep", action="store_true", help="校验时计算完整哈希（较慢）"
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="HTTP 超时（秒）")
    args = parser.parse_args()

    keys = list(REPOS) if args.repos == "all" else [k.strip() for k in args.repos.split(",") if k.strip()]
    unknown = [k for k in keys if k not in REPOS]
    if unknown:
        print(f"未知模型：{unknown}（可选：{', '.join(REPOS)}）", file=sys.stderr)
        return 2

    target_root = Path(args.target).expanduser().resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    print(f"模型根目录：{target_root}")
    print(f"模式：{'校验' if args.check else '下载/补齐'}；源：{args.source}")

    rc = 0
    for key in keys:
        rc |= sync_repo(
            key,
            REPOS[key],
            target_root,
            args.source,
            args.hf_endpoint,
            args.modelscope_endpoint,
            args.timeout,
            args.check,
            args.force,
            args.deep or args.check,
        )
    print("\n完成。")
    return rc


if __name__ == "__main__":
    sys.exit(main())

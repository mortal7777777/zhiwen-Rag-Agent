"""外置扩展包安装 / 升级 / 卸载（阶段 3B）。

安全与一致性约束：
- 安装包 sha256 校验：URL 下载与本地归档必须提供期望 sha256（或由扩展目录
  catalog 提供），不匹配即失败；本地目录安装计算目录摘要并记录（如提供期望值也校验）；
- 安全解压：拒绝绝对路径、``..``、盘符/冒号、符号链接/硬链接/设备文件，
  限制条目数与解压后总字节数（防 zip bomb）；
- staging 原子替换：先解压到 ``<extensions_dir>/.staging-<id>-<rand>/``，校验
  清单与入口产物后再替换 ``<extensions_dir>/<id>/``；替换前旧目录改名为
  ``.backup-<id>-<rand>``，替换失败回滚旧版本，成功后清理备份；
- 任何失败路径都清理 staging 且不改动现有安装；
- 同一扩展同时只允许一个安装/升级/卸载任务（并发请求返回 409）；任务状态在
  内存中保留，可通过 ``GET /api/extensions/{id}/status`` 查看进度；
- 卸载前先通知 supervisor 停止本进程拉起的自有服务（外部/共享服务不强杀），
  只删除扩展目录本身，绝不触碰 data_dir / meta_dir。
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from .extensions import (
    INSTALL_META_FILENAME,
    MANIFEST_FILENAME,
    SUPPORTED_EXTENSION_IDS,
    ManifestError,
    catalog_entry_for,
    compare_versions,
    extensions_dir,
    manifest_entry_detail,
    read_manifest_state,
    validate_manifest,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_DOWNLOAD_BYTES = 8 * 1024**3
DEFAULT_MAX_UNCOMPRESSED_BYTES = 16 * 1024**3
DEFAULT_MAX_ARCHIVE_ENTRIES = 200_000
_CHUNK_SIZE = 1024 * 1024

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar",
    ".zip",
)


class ExtensionInstallError(Exception):
    """扩展安装/升级/卸载失败（可直接作为 HTTP detail 返回）。"""

    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = str(detail)
        self.status_code = int(status_code)


class ExtensionInstallCancelled(ExtensionInstallError):
    """任务被用户取消（可重试；已下载的组件/断点保留）。"""

    def __init__(self, detail: str = "任务已取消") -> None:
        super().__init__(str(detail), 409)


def _is_cancelled_error(exc: BaseException) -> bool:
    return isinstance(exc, ExtensionInstallCancelled)


# ---------------------------------------------------------------------- 任务状态与并发


_jobs_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_cancel_events: dict[str, threading.Event] = {}
_locks_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {
    ext_id: threading.Lock() for ext_id in SUPPORTED_EXTENSION_IDS
}


def _lock_for(ext_id: str) -> threading.Lock:
    with _locks_lock:
        lock = _locks.get(ext_id)
        if lock is None:
            lock = threading.Lock()
            _locks[ext_id] = lock
        return lock


def current_job(ext_id: str) -> dict | None:
    with _jobs_lock:
        job = _jobs.get(ext_id)
        return copy.deepcopy(job) if job is not None else None


def list_jobs() -> dict[str, dict]:
    with _jobs_lock:
        return {key: copy.deepcopy(value) for key, value in _jobs.items()}


def cancel_job(ext_id: str) -> dict:
    """请求取消正在运行的扩展任务（下载/解压/pip/模型下载在检查点退出）。"""
    with _jobs_lock:
        event = _cancel_events.get(ext_id)
        job = _jobs.get(ext_id)
        requested = event is not None
        if event is not None:
            event.set()
        if requested and job is not None and job.get("state") == "running":
            job["cancel_requested"] = True
            job["message"] = "正在取消…"
        snapshot = copy.deepcopy(job) if job is not None else None
    return {"ok": True, "extension_id": ext_id, "requested": requested, "job": snapshot}


class _JobContext:
    """单个扩展操作的任务上下文：非阻塞锁（并发 409）+ 任务状态/取消维护。"""

    def __init__(self, ext_id: str, action: str) -> None:
        self.ext_id = ext_id
        self.action = action
        self._lock = _lock_for(ext_id)
        self._acquired = False
        self._job_ref: dict | None = None
        self._cancel_event = threading.Event()

    def __enter__(self) -> "_JobContext":
        if not self._lock.acquire(blocking=False):
            raise ExtensionInstallError(
                f"扩展 {self.ext_id} 正在执行其他安装/升级/卸载任务，请稍后再试",
                409,
            )
        self._acquired = True
        self._cancel_event = threading.Event()
        job = {
            "extension_id": self.ext_id,
            "action": self.action,
            "state": "running",
            "phase": "prepare",
            "progress": 0.0,
            "message": "准备中…",
            "bytes_done": 0,
            "bytes_total": None,
            "started_at": time.time(),
            "finished_at": None,
            "error": "",
            "cancel_requested": False,
        }
        with _jobs_lock:
            _jobs[self.ext_id] = job
            _cancel_events[self.ext_id] = self._cancel_event
        self._job_ref = job
        return self

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    def raise_if_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise ExtensionInstallCancelled()

    def update(self, **fields) -> None:
        with _jobs_lock:
            if self._job_ref is not None and _jobs.get(self.ext_id) is self._job_ref:
                self._job_ref.update(fields)

    def succeed(self, message: str = "完成") -> None:
        self.update(
            state="succeeded",
            phase="done",
            progress=1.0,
            message=message,
            finished_at=time.time(),
            error="",
            cancel_requested=False,
        )

    def fail(self, detail: str) -> None:
        self.update(
            state="failed",
            phase="failed",
            message="操作失败",
            error=str(detail),
            finished_at=time.time(),
        )

    def mark_cancelled(self, detail: str = "任务已取消") -> None:
        self.update(
            state="cancelled",
            phase="cancelled",
            message="任务已取消",
            error=str(detail),
            finished_at=time.time(),
        )

    def snapshot(self) -> dict:
        with _jobs_lock:
            return copy.deepcopy(self._job_ref or {})

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc is not None and self._job_ref is not None:
                if self._job_ref.get("state") == "running":
                    if self._cancel_event.is_set() or isinstance(
                        exc, ExtensionInstallCancelled
                    ):
                        self.mark_cancelled()
                    else:
                        detail = getattr(exc, "detail", None) or str(exc) or "操作失败"
                        self.fail(detail)
        finally:
            if self._acquired:
                self._acquired = False
                with _jobs_lock:
                    if _cancel_events.get(self.ext_id) is self._cancel_event:
                        _cancel_events.pop(self.ext_id, None)
                self._lock.release()


# ---------------------------------------------------------------------- 小工具


def _validate_ext_id(ext_id: str) -> str:
    if ext_id not in SUPPORTED_EXTENSION_IDS:
        raise ExtensionInstallError(f"未知扩展 id：{ext_id}", 404)
    return ext_id


def _limits(env: dict | None = None) -> tuple[int, int, int]:
    source = os.environ if env is None else env

    def _read(name: str, default: int) -> int:
        raw = str(source.get(name, "") or "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            return default
        return value if value > 0 else default

    return (
        _read("ZHIWEN_EXTENSION_MAX_DOWNLOAD_BYTES", DEFAULT_MAX_DOWNLOAD_BYTES),
        _read("ZHIWEN_EXTENSION_MAX_UNCOMPRESSED_BYTES", DEFAULT_MAX_UNCOMPRESSED_BYTES),
        _read("ZHIWEN_EXTENSION_MAX_ENTRIES", DEFAULT_MAX_ARCHIVE_ENTRIES),
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path, *, progress_cb=None) -> str:
    hasher = hashlib.sha256()
    done = 0
    size = 0
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
            done += len(chunk)
            if progress_cb is not None:
                progress_cb(done, size)
    return hasher.hexdigest()


def sha256_directory(root: Path) -> str:
    """目录确定性摘要（与 catalog 目录安装校验同一算法）。"""
    return _sha256_tree(Path(root))


def _sha256_tree(root: Path) -> str:
    """目录确定性摘要：按相对 posix 路径排序，哈希 路径\\0大小\\0内容。"""
    root = Path(root)
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if path.is_symlink():
            raise ExtensionInstallError("本地扩展目录包含符号链接，已拒绝", 400)
        if path.is_dir():
            continue
        if not path.is_file():
            raise ExtensionInstallError(f"本地扩展目录包含不支持的条目：{path.name}", 400)
        rel = path.relative_to(root).as_posix()
        hasher.update(rel.encode("utf-8") + b"\0")
        size = path.stat().st_size
        hasher.update(str(size).encode("ascii") + b"\0")
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
    return hasher.hexdigest()


def _normalize_expected_sha(raw) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if not _SHA256_RE.match(text):
        raise ExtensionInstallError("sha256 格式不正确（需 64 位十六进制）", 400)
    return text.lower()


def _verify_sha(actual: str, expected: str | None) -> None:
    if expected is None:
        raise ExtensionInstallError(
            "缺少 sha256，无法校验安装包完整性（请提供 sha256 或使用带 sha256 的扩展目录）",
            400,
        )
    if not hmac.compare_digest(actual.lower(), expected.lower()):
        raise ExtensionInstallError(
            f"sha256 校验失败：期望 {expected.lower()}，实际 {actual.lower()}", 400
        )


def _move_dir(src: Path, dst: Path) -> None:
    """原子移动目录（模块级便于测试注入失败触发回滚）。"""
    os.replace(str(src), str(dst))


def _rmtree_under(path: Path, root: Path) -> None:
    """只在 root 之内删除目录（绝不动 root 本身）。"""
    try:
        resolved = Path(path).resolve()
        base = Path(root).resolve()
        if resolved == base or not resolved.is_relative_to(base):
            return
        shutil.rmtree(resolved, ignore_errors=True)
    except OSError:
        pass


def _is_within(child: Path, parent: Path) -> bool:
    try:
        return child.resolve().is_relative_to(parent.resolve())
    except OSError:
        return False


def _remove_component_cache(root: Path, ext_id: str) -> None:
    """清理官方源安装的失败重试组件缓存（.cache-<id>，仅限扩展根目录内）。"""
    cache_dir = root / f".cache-{ext_id}"
    try:
        if cache_dir.is_dir() and not cache_dir.is_symlink() and _is_within(cache_dir, root):
            _rmtree_under(cache_dir, root)
    except OSError:
        pass


# ---------------------------------------------------------------------- 归档格式与安全解压


def _detect_archive_format(path: Path, original_name: str | None = None) -> str:
    names = [str(original_name or ""), path.name]
    for name in names:
        lower = name.lower()
        for suffix in _ARCHIVE_SUFFIXES:
            if lower.endswith(suffix):
                return "zip" if suffix == ".zip" else "tar"
    try:
        with open(path, "rb") as handle:
            head = handle.read(512)
    except OSError:
        head = b""
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return "zip"
    if head.startswith(b"\x1f\x8b") or head.startswith(b"BZh") or head.startswith(b"\xfd7zXZ\x00"):
        return "tar"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    raise ExtensionInstallError(
        "不支持的安装包格式（支持 .zip / .tar / .tar.gz / .tgz / .tar.xz / .tar.bz2）", 400
    )


def _safe_relative_parts(name: str) -> tuple[str, ...]:
    if not isinstance(name, str) or not name.strip():
        raise ExtensionInstallError("安装包包含空路径条目", 400)
    if "\x00" in name:
        raise ExtensionInstallError("安装包包含非法路径（NUL）", 400)
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ExtensionInstallError(f"安装包包含绝对路径，已拒绝：{name}", 400)
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ExtensionInstallError(f"安装包包含越界路径（..），已拒绝：{name}", 400)
    if any(":" in part for part in parts):
        raise ExtensionInstallError(f"安装包包含非法路径字符（:），已拒绝：{name}", 400)
    if not parts:
        raise ExtensionInstallError(f"安装包包含空路径条目：{name!r}", 400)
    return tuple(parts)


def _extract_target(dest: Path, parts: tuple[str, ...]) -> Path:
    target = dest.joinpath(*parts)
    if not _is_within(target, dest):
        raise ExtensionInstallError(f"安装包路径越界，已拒绝：{'/'.join(parts)}", 400)
    return target


def _write_limited_chunks(src, target: Path, counters: dict, max_bytes: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as out:
        while True:
            chunk = src.read(_CHUNK_SIZE)
            if not chunk:
                break
            counters["total"] += len(chunk)
            if counters["total"] > max_bytes:
                raise ExtensionInstallError("解压后体积超过上限，已中止（疑似 zip bomb）", 400)
            out.write(chunk)


def _safe_extract_zip(
    archive: Path,
    dest: Path,
    *,
    max_bytes: int,
    max_entries: int,
    progress_cb=None,
) -> None:
    try:
        zf = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ExtensionInstallError(f"无法打开 zip 安装包：{exc}", 400)
    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ExtensionInstallError(f"安装包条目数超过上限（{max_entries}）", 400)
        declared_total = 0
        counters = {"total": 0}
        processed = 0
        for info in infos:
            parts = _safe_relative_parts(info.filename)
            target = _extract_target(dest, parts)
            mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(mode)
            if file_type == stat.S_IFLNK:
                raise ExtensionInstallError(
                    f"安装包包含符号链接，已拒绝：{info.filename}", 400
                )
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ExtensionInstallError(
                    f"安装包包含不支持的条目类型，已拒绝：{info.filename}", 400
                )
            if info.is_dir() or (info.filename.endswith("/") and info.file_size == 0):
                target.mkdir(parents=True, exist_ok=True)
                continue
            declared_total += max(0, int(info.file_size or 0))
            if declared_total > max_bytes:
                raise ExtensionInstallError(
                    "解压后体积超过上限，已中止（疑似 zip bomb）", 400
                )
            try:
                with zf.open(info, "r") as src:
                    _write_limited_chunks(src, target, counters, max_bytes)
            except ExtensionInstallError:
                raise
            except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                raise ExtensionInstallError(f"解压失败：{info.filename}（{exc}）", 400)
            if mode:
                try:
                    os.chmod(target, (mode & 0o755) | 0o600)
                except OSError:
                    pass
            processed += 1
            if progress_cb is not None and len(infos):
                progress_cb(processed, len(infos))


def _safe_extract_tar(
    archive: Path,
    dest: Path,
    *,
    max_bytes: int,
    max_entries: int,
    progress_cb=None,
) -> None:
    try:
        tf = tarfile.open(archive, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise ExtensionInstallError(f"无法打开 tar 安装包：{exc}", 400)
    with tf:
        try:
            members = tf.getmembers()
        except (tarfile.TarError, OSError) as exc:
            raise ExtensionInstallError(f"读取 tar 安装包失败：{exc}", 400)
        if len(members) > max_entries:
            raise ExtensionInstallError(f"安装包条目数超过上限（{max_entries}）", 400)
        counters = {"total": 0}
        for index, member in enumerate(members):
            parts = _safe_relative_parts(member.name)
            target = _extract_target(dest, parts)
            if member.issym() or member.islnk():
                raise ExtensionInstallError(
                    f"安装包包含符号链接/硬链接，已拒绝：{member.name}", 400
                )
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ExtensionInstallError(
                    f"安装包包含不支持的条目类型，已拒绝：{member.name}", 400
                )
            if member.size > max_bytes or counters["total"] + member.size > max_bytes:
                raise ExtensionInstallError(
                    "解压后体积超过上限，已中止（疑似 zip bomb）", 400
                )
            try:
                extracted = tf.extractfile(member)
            except (tarfile.TarError, OSError) as exc:
                raise ExtensionInstallError(f"解压失败：{member.name}（{exc}）", 400)
            if extracted is None:
                raise ExtensionInstallError(f"无法读取条目：{member.name}", 400)
            with extracted:
                _write_limited_chunks(extracted, target, counters, max_bytes)
            try:
                os.chmod(target, (member.mode & 0o755) | 0o600)
            except OSError:
                pass
            if progress_cb is not None and members:
                progress_cb(index + 1, len(members))


def _safe_extract(archive: Path, dest: Path, *, env: dict | None = None, format_hint: str | None = None, progress_cb=None) -> None:
    _, max_bytes, max_entries = _limits(env)
    fmt = format_hint or _detect_archive_format(archive)
    dest.mkdir(parents=True, exist_ok=False)
    if fmt == "zip":
        _safe_extract_zip(
            archive,
            dest,
            max_bytes=max_bytes,
            max_entries=max_entries,
            progress_cb=progress_cb,
        )
    else:
        _safe_extract_tar(
            archive,
            dest,
            max_bytes=max_bytes,
            max_entries=max_entries,
            progress_cb=progress_cb,
        )


def _copy_directory_tree(src: Path, dest: Path, *, env: dict | None = None) -> None:
    _, max_bytes, max_entries = _limits(env)
    src = Path(src)
    dest.mkdir(parents=True, exist_ok=False)
    total = 0
    count = 0
    for current, dirs, files in os.walk(src, followlinks=False):
        current_path = Path(current)
        # 拒绝符号链接目录（os.walk 不跟随，但会出现在 dirs 列表里）
        for name in list(dirs):
            full = current_path / name
            if full.is_symlink():
                raise ExtensionInstallError(
                    f"本地扩展目录包含符号链接，已拒绝：{full}", 400
                )
            rel = full.relative_to(src)
            (dest / rel).mkdir(parents=True, exist_ok=True)
        for name in files:
            full = current_path / name
            if full.is_symlink():
                raise ExtensionInstallError(
                    f"本地扩展目录包含符号链接，已拒绝：{full}", 400
                )
            count += 1
            if count > max_entries:
                raise ExtensionInstallError(f"扩展目录条目数超过上限（{max_entries}）", 400)
            rel = full.relative_to(src)
            target = dest / rel
            if not _is_within(target, dest):
                raise ExtensionInstallError(f"扩展目录路径越界：{rel}", 400)
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(full, "rb") as reader, open(target, "wb") as writer:
                while True:
                    chunk = reader.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ExtensionInstallError(
                            "扩展目录体积超过上限，已中止", 400
                        )
                    writer.write(chunk)


def _locate_package_root(extract_dir: Path) -> Path:
    if (extract_dir / MANIFEST_FILENAME).is_file():
        return extract_dir
    ignored = {"__MACOSX", ".DS_Store", "Thumbs.db"}
    entries = [p for p in extract_dir.iterdir() if p.name not in ignored]
    dirs = [p for p in entries if p.is_dir()]
    files = [p for p in entries if not p.is_dir()]
    if len(dirs) == 1 and not files and (dirs[0] / MANIFEST_FILENAME).is_file():
        return dirs[0]
    raise ExtensionInstallError("安装包根目录缺少 manifest.json", 400)


# ---------------------------------------------------------------------- 来源准备


@dataclass
class _PreparedSource:
    kind: str  # "archive" | "directory"
    path: Path
    expected_sha: str | None
    actual_sha: str
    source_label: str
    format_hint: str | None = None


def _parse_content_range(value: str) -> tuple[int, int | None]:
    """解析 Content-Range: bytes start-end/total -> (start, total|None)。"""
    match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", str(value or "").strip())
    if not match:
        return 0, None
    start = int(match.group(1))
    total = None if match.group(3) == "*" else int(match.group(3))
    return start, total


def _download_to_file(
    url: str,
    dest_dir: Path,
    *,
    expected_sha: str,
    job: _JobContext,
    env: dict | None,
) -> tuple[Path, str]:
    """下载安装包到 staging：网络中断时用 Range 断点续传（最多 4 次尝试）。"""
    max_download, _, _ = _limits(env)
    dest = dest_dir / f"download-{uuid.uuid4().hex}.pkg"
    part = dest.with_name(dest.name + ".part")
    job.update(
        phase="download",
        progress=0.02,
        message="正在下载安装包…",
        bytes_done=0,
        bytes_total=None,
    )
    try:
        from .capabilities import is_local_url
        from .network import make_httpx_client, make_local_client

        client_cls = make_local_client if is_local_url(url) else make_httpx_client
    except Exception as exc:  # noqa: BLE001
        raise ExtensionInstallError(f"下载安装包失败：{str(exc)[:200]}", 502)

    attempts = 4
    last_error = ""
    completed = False
    for attempt in range(attempts):
        job.raise_if_cancelled()
        offset = part.stat().st_size if part.exists() else 0
        headers: dict[str, str] = {}
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
        try:
            with client_cls(timeout=60.0, follow_redirects=True) as client:
                with client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    if status == 416 and offset > 0:
                        # 已有分片与服务器文件不一致：删掉分片重下
                        part.unlink(missing_ok=True)
                        last_error = "HTTP 416（分片失效，已重置）"
                        continue
                    if status == 206 and offset > 0:
                        cr_start, cr_total = _parse_content_range(
                            response.headers.get("content-range", "")
                        )
                        if cr_start != offset:
                            part.unlink(missing_ok=True)
                            last_error = "Content-Range 与续传偏移不一致"
                            continue
                        total_expected = cr_total
                        if total_expected is None:
                            cl = response.headers.get("content-length")
                            if cl and str(cl).strip().isdigit():
                                total_expected = offset + int(str(cl).strip())
                        mode = "ab"
                    elif status == 200:
                        offset = 0
                        part.unlink(missing_ok=True)
                        cl = response.headers.get("content-length")
                        total_expected = (
                            int(str(cl).strip())
                            if cl and str(cl).strip().isdigit()
                            else None
                        )
                        mode = "wb"
                    else:
                        raise ExtensionInstallError(
                            f"下载安装包失败：HTTP {status}", 502
                        )
                    if total_expected is not None and total_expected > max_download:
                        raise ExtensionInstallError(
                            f"安装包体积超过上限（{max_download} 字节）", 400
                        )
                    job.update(bytes_done=offset, bytes_total=total_expected)
                    done = offset
                    with open(part, mode) as out:
                        for chunk in response.iter_bytes(chunk_size=_CHUNK_SIZE):
                            job.raise_if_cancelled()
                            if not chunk:
                                continue
                            done += len(chunk)
                            if done > max_download:
                                raise ExtensionInstallError(
                                    f"安装包体积超过上限（{max_download} 字节）", 400
                                )
                            out.write(chunk)
                            progress = (
                                min(done / total_expected, 1.0) * 0.3
                                if total_expected
                                else min(done / max_download, 1.0) * 0.1
                            )
                            job.update(
                                bytes_done=done,
                                progress=round(0.02 + progress, 4),
                            )
                    completed = True
                    break
        except ExtensionInstallCancelled:
            part.unlink(missing_ok=True)
            raise
        except ExtensionInstallError:
            part.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001 - 网络中断：保留 .part 供 Range 续传
            last_error = str(exc)[:200]
            if attempt + 1 < attempts:
                job.update(
                    message=f"下载中断，正在断点续传（{attempt + 2}/{attempts}）…"
                )
                time.sleep(0.3)
                continue
            part.unlink(missing_ok=True)
            raise ExtensionInstallError(f"下载安装包失败：{last_error}", 502)
    if not completed:
        if part.exists():
            part.unlink(missing_ok=True)
        raise ExtensionInstallError(
            f"下载安装包失败：{last_error or '下载未完成'}", 502
        )
    actual = _sha256_file(part)
    try:
        _verify_sha(actual, expected_sha)
    except ExtensionInstallError:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    final_size = part.stat().st_size if part.exists() else 0
    try:
        os.replace(part, dest)
    except OSError as exc:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExtensionInstallError(f"写入安装包临时文件失败：{exc}", 500)
    job.update(bytes_done=final_size, bytes_total=final_size)
    return dest, actual


def _prepare_source(
    ext_id: str,
    payload: dict,
    staging_root: Path,
    *,
    job: _JobContext,
    env: dict | None,
    settings=None,
    upload: tuple[object, str] | None = None,
) -> _PreparedSource:
    source = str(payload.get("source") or "").strip().lower()
    raw_path = str(payload.get("path") or "").strip() or None
    raw_url = str(payload.get("url") or "").strip() or None
    raw_sha = payload.get("sha256")
    source_label = ""

    if upload is not None:
        fileobj, filename = upload
        source = "upload"
        expected_sha = _normalize_expected_sha(raw_sha)
        if expected_sha is None:
            raise ExtensionInstallError("上传安装包必须提供 sha256 校验值", 400)
        suffix = ""
        lower_name = str(filename or "").lower()
        for candidate in _ARCHIVE_SUFFIXES:
            if lower_name.endswith(candidate):
                suffix = candidate
                break
        if not suffix:
            raise ExtensionInstallError(
                "不支持的安装包格式（支持 .zip / .tar / .tar.gz / .tgz / .tar.xz / .tar.bz2）",
                400,
            )
        max_download, _, _ = _limits(env)
        dest = staging_root / f"upload-{uuid.uuid4().hex}{suffix}"
        job.update(phase="upload", progress=0.02, message="正在接收上传的安装包…")
        hasher = hashlib.sha256()
        done = 0
        try:
            with open(dest, "wb") as out:
                while True:
                    job.raise_if_cancelled()
                    chunk = fileobj.read(_CHUNK_SIZE)  # type: ignore[attr-defined]
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    done += len(chunk)
                    if done > max_download:
                        raise ExtensionInstallError(
                            f"安装包体积超过上限（{max_download} 字节）", 400
                        )
                    out.write(chunk)
                    hasher.update(chunk)
                    job.update(
                        bytes_done=done,
                        progress=round(0.02 + min(done / max_download, 1.0) * 0.3, 4),
                    )
        except ExtensionInstallError:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        actual = hasher.hexdigest()
        try:
            _verify_sha(actual, expected_sha)
        except ExtensionInstallError:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return _PreparedSource(
            kind="archive",
            path=dest,
            expected_sha=expected_sha,
            actual_sha=actual,
            source_label="upload",
            format_hint=_detect_archive_format(dest, filename),
        )

    if not source:
        if raw_path:
            source = "local"
        elif raw_url:
            source = "url"
        else:
            source = "catalog"

    if source == "catalog":
        entry = catalog_entry_for(ext_id, env=env, settings=settings)
        if not entry:
            raise ExtensionInstallError(f"扩展目录中没有 {ext_id} 的可用安装包", 404)
        if raw_sha is None:
            raw_sha = entry.get("sha256")
        if raw_path is None and raw_url is None:
            if entry.get("url"):
                raw_url = entry["url"]
            elif entry.get("path"):
                raw_path = entry["path"]
        source_label = "catalog"
    elif source == "local":
        source_label = "local"
    elif source == "url":
        source_label = "url"
    else:
        raise ExtensionInstallError(f"不支持的安装来源：{source}", 400)

    expected_sha = _normalize_expected_sha(raw_sha)

    # URL 下载来源
    if raw_url is not None and not raw_path:
        url = str(raw_url).strip()
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ExtensionInstallError("安装包 URL 必须是 http/https 地址", 400)
        if expected_sha is None:
            raise ExtensionInstallError(
                "从 URL 安装必须提供 sha256 校验值（或由扩展目录提供）", 400
            )
        job.update(phase="download", message="正在下载安装包…", progress=0.02)
        downloaded, actual = _download_to_file(
            url,
            staging_root,
            expected_sha=expected_sha,
            job=job,
            env=env,
        )
        return _PreparedSource(
            kind="archive",
            path=downloaded,
            expected_sha=expected_sha,
            actual_sha=actual,
            source_label=source_label or "url",
            format_hint=_detect_archive_format(downloaded, parsed.path),
        )

    # 本地路径来源（文件归档或目录）
    if not raw_path:
        raise ExtensionInstallError("缺少安装包路径（path）", 400)
    local_path = Path(str(raw_path)).expanduser()
    if not local_path.exists():
        raise ExtensionInstallError(f"安装包不存在：{local_path}", 400)
    if local_path.is_symlink():
        raise ExtensionInstallError("安装包路径不能是符号链接", 400)
    if local_path.is_dir():
        job.update(phase="hash", progress=0.05, message="正在校验扩展目录…")
        actual = _sha256_tree(local_path)
        if expected_sha is not None:
            _verify_sha(actual, expected_sha)
        return _PreparedSource(
            kind="directory",
            path=local_path,
            expected_sha=expected_sha,
            actual_sha=actual,
            source_label=source_label or "local",
        )
    if not local_path.is_file():
        raise ExtensionInstallError(f"安装包不是文件或目录：{local_path}", 400)
    if expected_sha is None:
        raise ExtensionInstallError(
            "安装本地归档必须提供 sha256 校验值（或使用带 sha256 的扩展目录）", 400
        )
    job.update(phase="hash", progress=0.05, message="正在校验安装包 sha256…")
    actual = _sha256_file(local_path)
    _verify_sha(actual, expected_sha)
    return _PreparedSource(
        kind="archive",
        path=local_path,
        expected_sha=expected_sha,
        actual_sha=actual,
        source_label=source_label or "local",
        format_hint=_detect_archive_format(local_path),
    )


# ---------------------------------------------------------------------- 残留清理 / 恢复


def cleanup_stale_artifacts(
    env: dict | None = None,
    settings=None,
    *,
    ext_id: str | None = None,
) -> dict:
    """清理安装/升级/卸载中断留下的 staging/trash/旧备份并恢复被移走的旧版本。

    - 目标扩展目录缺失且存在 ``.backup-<id>-*``：把最新备份移回 ``<id>/``（升级中断恢复）；
    - 目标扩展目录存在：清理所有旧备份；
    - 清理 ``.staging-<id>-*`` / ``.trash-<id>-*``；
    - ``ext_id`` 指定时只处理该扩展（安装/卸载前在持有该扩展锁时调用）；
    默认处理全部受支持扩展（后端 lifespan 启动期调用）。
    只操作扩展根目录内的自有隐藏目录，任何异常不向外抛出。
    """
    env_eff = os.environ if env is None else env
    root = extensions_dir(env=env_eff, settings=settings)
    result: dict = {"restored": [], "removed": [], "errors": []}
    if not root.is_dir():
        return result
    try:
        root_resolved = root.resolve()
    except OSError:
        return result
    ids = [ext_id] if ext_id else list(SUPPORTED_EXTENSION_IDS)
    for eid in ids:
        if eid not in SUPPORTED_EXTENSION_IDS:
            continue
        target = root / eid
        try:
            backups = [
                path
                for path in root.glob(f".backup-{eid}-*")
                if path.is_dir() and not path.is_symlink() and _is_within(path, root)
            ]
            backups.sort(key=lambda path: path.stat().st_mtime)
        except OSError as exc:
            result["errors"].append(f"扫描备份失败（{eid}）：{exc}")
            backups = []
        target_exists = target.exists() or target.is_symlink()
        if backups:
            if not target_exists:
                latest = backups[-1]
                try:
                    _move_dir(latest, target)
                    result["restored"].append(latest.name)
                    backups = backups[:-1]
                    target_exists = True
                except OSError as exc:
                    result["errors"].append(f"恢复备份失败（{latest.name}）：{exc}")
                    # 恢复失败时保留最新备份，不删除任何备份，等待人工处理
                    backups = []
            if target_exists:
                for leftover in backups:
                    _rmtree_under(leftover, root)
                    result["removed"].append(leftover.name)
        for pattern in (
            f".staging-{eid}-*",
            f".trash-{eid}-*",
            f".backup-{eid}-*",
        ):
            try:
                candidates = list(root.glob(pattern))
            except OSError:
                candidates = []
            for path in candidates:
                if path.is_symlink() or not path.is_dir():
                    continue
                if not _is_within(path, root):
                    continue
                if pattern.startswith(".backup-") and not target.exists():
                    # 目标仍缺失：保留备份用于恢复，不清理
                    continue
                _rmtree_under(path, root)
                result["removed"].append(path.name)
    return result


# ---------------------------------------------------------------------- 安装 / 升级


def _read_package_manifest(package_root: Path, ext_id: str) -> dict:
    manifest_path = package_root / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ExtensionInstallError("安装包缺少 manifest.json", 400)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ExtensionInstallError(f"manifest.json 不是合法 JSON：{str(exc)[:160]}", 400)
    try:
        return validate_manifest(raw, expected_id=ext_id, base_dir=package_root)
    except ManifestError as exc:
        raise ExtensionInstallError(f"扩展清单无效：{exc}", 400)


def _swap_into_place(
    package_root: Path, target: Path, root: Path, ext_id: str
) -> None:
    """原子替换扩展目录；失败恢复旧目录并抛出 ExtensionInstallError。"""
    backup: Path | None = None
    if target.is_symlink():
        raise ExtensionInstallError("扩展目录是符号链接，拒绝替换", 400)
    if not _is_within(target, root) or target.resolve().parent != root.resolve():
        raise ExtensionInstallError("扩展目录越界，拒绝替换", 400)
    if target.exists():
        backup = root / f".backup-{ext_id}-{uuid.uuid4().hex}"
        try:
            _move_dir(target, backup)
        except OSError as exc:
            raise ExtensionInstallError(f"无法备份旧扩展目录：{exc}", 500)
    try:
        _move_dir(package_root, target)
    except Exception as exc:  # noqa: BLE001 - 回滚旧版本
        restored = False
        if backup is not None and backup.exists() and not target.exists():
            try:
                _move_dir(backup, target)
                restored = True
            except OSError:
                logger.exception("回滚旧扩展目录失败（%s）", ext_id)
        if backup is not None and restored:
            backup = None
        suffix = "（已回滚旧版本）" if restored else ("（回滚失败，请检查扩展目录）" if backup is not None else "")
        raise ExtensionInstallError(f"写入新扩展目录失败：{exc}{suffix}", 500)
    if backup is not None:
        try:
            shutil.rmtree(backup, ignore_errors=True)
        except OSError:
            logger.warning("清理旧扩展备份失败：%s", backup)


def _run_install(
    ext_id: str,
    payload: dict,
    *,
    job: _JobContext,
    upgrade: bool,
    env: dict | None,
    settings=None,
    upload: tuple[object, str] | None = None,
) -> dict:
    env_eff = os.environ if env is None else env
    root = extensions_dir(env=env_eff, settings=settings)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExtensionInstallError(f"无法创建扩展目录：{exc}", 500)
    # 持有该扩展锁期间，回收上次中断留下的 staging / trash / 旧备份（必要时恢复旧版本）
    try:
        cleanup_stale_artifacts(env=env_eff, settings=settings, ext_id=ext_id)
    except Exception as exc:  # noqa: BLE001 - 清理失败不阻断安装
        logger.warning("清理扩展 %s 残留失败：%s", ext_id, exc)
    existing = read_manifest_state(ext_id, env=env_eff, settings=settings)
    if upgrade:
        if not existing.exists:
            raise ExtensionInstallError(f"扩展 {ext_id} 未安装，无法升级", 404)
        if not existing.valid:
            raise ExtensionInstallError(
                f"已安装扩展清单无效（{existing.error or 'unknown'}），请先卸载后重新安装", 400
            )
        old_version = existing.manifest["version"]
    else:
        if existing.valid:
            raise ExtensionInstallError(
                f"扩展 {ext_id} 已安装（版本 {existing.manifest['version']}）；如需更新请使用升级或先卸载",
                409,
            )
        old_version = None

    staging_root = root / f".staging-{ext_id}-{uuid.uuid4().hex}"
    try:
        staging_root.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise ExtensionInstallError(f"无法创建临时目录：{exc}", 500)

    try:
        job.raise_if_cancelled()
        source = _prepare_source(
            ext_id,
            payload,
            staging_root,
            job=job,
            env=env_eff,
            settings=settings,
            upload=upload,
        )
        job.raise_if_cancelled()

        job.update(
            phase="extract",
            progress=0.35,
            message="正在解压安装包…",
        )
        extract_dir = staging_root / "extracted"
        try:
            if source.kind == "archive":
                def _extract_progress(done: int, total: int) -> None:
                    job.raise_if_cancelled()
                    if total > 0:
                        job.update(progress=round(0.35 + min(done / total, 1.0) * 0.4, 4))

                _safe_extract(
                    source.path,
                    extract_dir,
                    env=env_eff,
                    format_hint=source.format_hint,
                    progress_cb=_extract_progress,
                )
            else:
                _copy_directory_tree(source.path, extract_dir, env=env_eff)
            job.raise_if_cancelled()
        except ExtensionInstallError:
            raise
        except (OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
            raise ExtensionInstallError(f"解压安装包失败：{str(exc)[:200]}", 400)

        job.raise_if_cancelled()
        package_root = _locate_package_root(extract_dir)
        manifest = _read_package_manifest(package_root, ext_id)

        if upgrade:
            new_version = manifest["version"]
            try:
                cmp = compare_versions(new_version, old_version)
            except ManifestError as exc:
                raise ExtensionInstallError(f"版本比较失败：{exc}", 400)
            if cmp == 0:
                raise ExtensionInstallError(
                    f"已是版本 {old_version}，无需升级", 409
                )
            if cmp < 0:
                raise ExtensionInstallError(
                    f"新版本 {new_version} 低于已安装版本 {old_version}，拒绝降级", 409
                )

        entry_ok, entry_detail = manifest_entry_detail(ext_id, manifest, package_root)
        if not entry_ok:
            raise ExtensionInstallError(f"扩展入口校验失败：{entry_detail}", 400)

        job.update(
            phase="validate",
            progress=0.82,
            message="正在校验扩展清单与入口…",
        )
        installed_at = datetime.now(timezone.utc).isoformat()
        install_meta = {
            "schema": 1,
            "id": ext_id,
            "version": manifest["version"],
            "source": source.source_label,
            "sha256": source.actual_sha,
            "installed_at": installed_at,
        }
        if upgrade and old_version:
            install_meta["upgrade_from"] = old_version
        try:
            (package_root / INSTALL_META_FILENAME).write_text(
                json.dumps(install_meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            raise ExtensionInstallError(f"写入安装元数据失败：{exc}", 500)

        job.raise_if_cancelled()
        job.update(
            phase="swap",
            progress=0.9,
            message="正在替换扩展目录…",
        )
        target = root / ext_id
        _swap_into_place(package_root, target, root, ext_id)
        try:
            (root / f".uninstalled-{ext_id}").unlink(missing_ok=True)
        except OSError:
            logger.warning("清理扩展 %s 的卸载标记失败", ext_id)
        # 安装/升级成功后旧的失败重试组件缓存已无必要
        _remove_component_cache(root, ext_id)

        event = "upgrade" if upgrade else "install"
        supervisor = {"ok": True, "skipped": True, "reason": "not_supervised"}
        try:
            from .extension_supervisor import notify_extension_changed

            supervisor = notify_extension_changed(ext_id, event, settings=settings)
        except Exception as exc:  # noqa: BLE001 - 服务联动失败不影响安装结果
            logger.warning("扩展 %s 安装后服务联动失败：%s", ext_id, exc)
            supervisor = {"ok": False, "action": "error", "detail": str(exc)[:200]}

        job.succeed(
            message=f"扩展 {ext_id} 已{'升级' if upgrade else '安装'}（版本 {manifest['version']}）"
        )
        return {
            "ok": True,
            "action": "upgraded" if upgrade else "installed",
            "extension_id": ext_id,
            "version": manifest["version"],
            "previous_version": old_version,
            "job": job.snapshot(),
            "supervisor": supervisor,
        }
    except ExtensionInstallError as exc:
        if job.cancel_requested or isinstance(exc, ExtensionInstallCancelled):
            job.mark_cancelled()
        else:
            job.fail(exc.detail)
        raise
    except Exception as exc:  # noqa: BLE001 - 未预期异常转可读错误
        if job.cancel_requested:
            logger.info("扩展 %s %s 任务已取消", ext_id, "升级" if upgrade else "安装")
            job.mark_cancelled()
            raise ExtensionInstallCancelled() from exc
        logger.exception("扩展 %s %s 失败", ext_id, "升级" if upgrade else "安装")
        detail = f"扩展{'升级' if upgrade else '安装'}失败：{str(exc)[:200]}"
        job.fail(detail)
        raise ExtensionInstallError(detail, 500)
    finally:
        _rmtree_under(staging_root, root)
        # 清理失败残留的备份（仅在成功路径之外不应残留；_swap_into_place 已处理）


def install_extension(
    ext_id: str,
    payload: dict | None = None,
    *,
    upgrade: bool = False,
    env: dict | None = None,
    settings=None,
) -> dict:
    """安装（upgrade=False）或升级（upgrade=True）扩展。"""
    _validate_ext_id(ext_id)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ExtensionInstallError("请求体必须是对象", 400)
    action = "upgrade" if upgrade else "install"
    with _JobContext(ext_id, action) as job:
        return _run_install(
            ext_id,
            payload,
            job=job,
            upgrade=upgrade,
            env=env,
            settings=settings,
        )


def install_extension_upload(
    ext_id: str,
    fileobj,
    filename: str,
    sha256: str | None = None,
    *,
    upgrade: bool = False,
    env: dict | None = None,
    settings=None,
) -> dict:
    """从上传文件安装/升级（Web 端上传安装包）。"""
    _validate_ext_id(ext_id)
    action = "upgrade" if upgrade else "install"
    with _JobContext(ext_id, action) as job:
        return _run_install(
            ext_id,
            {"source": "upload", "sha256": sha256},
            job=job,
            upgrade=upgrade,
            env=env,
            settings=settings,
            upload=(fileobj, filename or ""),
        )


# ---------------------------------------------------------------------- 卸载


def uninstall_extension(
    ext_id: str,
    *,
    env: dict | None = None,
    settings=None,
) -> dict:
    """卸载扩展：先停本进程拉起的自有服务，再删除扩展目录（不动 data/meta）。"""
    _validate_ext_id(ext_id)
    env_eff = os.environ if env is None else env
    with _JobContext(ext_id, "uninstall") as job:
        root = extensions_dir(env=env_eff, settings=settings)
        try:
            cleanup_stale_artifacts(env=env_eff, settings=settings, ext_id=ext_id)
        except Exception as exc:  # noqa: BLE001 - 清理失败不阻断卸载
            logger.warning("清理扩展 %s 残留失败：%s", ext_id, exc)
        try:
            root_resolved = root.resolve()
        except OSError as exc:
            raise ExtensionInstallError(f"无法解析扩展目录：{exc}", 500)
        target = root / ext_id
        if target.is_symlink():
            raise ExtensionInstallError("扩展目录是符号链接，拒绝删除", 400)
        if not target.exists():
            raise ExtensionInstallError(f"扩展 {ext_id} 未安装", 404)
        if not target.is_dir():
            raise ExtensionInstallError("扩展路径不是目录，拒绝删除", 400)
        try:
            resolved = target.resolve()
        except OSError as exc:
            raise ExtensionInstallError(f"无法解析扩展目录：{exc}", 500)
        if resolved.parent != root_resolved or resolved.name != ext_id:
            raise ExtensionInstallError("扩展目录越界，拒绝删除", 400)
        for protected in (
            getattr(settings, "data_dir", None),
            getattr(settings, "meta_dir", None),
        ):
            if protected is None:
                continue
            try:
                protected_resolved = Path(protected).resolve()
            except OSError:
                continue
            if resolved == protected_resolved or resolved in protected_resolved.parents:
                raise ExtensionInstallError("扩展目录与用户数据目录重叠，拒绝删除", 400)
        job.update(phase="stop", progress=0.2, message="正在停止扩展自有服务…")
        supervisor: dict = {"ok": True, "skipped": True, "reason": "not_supervised"}
        try:
            from .extension_supervisor import notify_extension_changed

            supervisor = notify_extension_changed(ext_id, "uninstall", settings=settings)
        except Exception as exc:  # noqa: BLE001 - 停止服务失败不阻断卸载
            logger.warning("卸载 %s 前停止服务失败：%s", ext_id, exc)
            supervisor = {"ok": False, "action": "error", "detail": str(exc)[:200]}
        job.update(phase="remove", progress=0.6, message="正在删除扩展文件…")
        trash = root / f".trash-{ext_id}-{uuid.uuid4().hex}"
        try:
            _move_dir(target, trash)
        except OSError as exc:
            raise ExtensionInstallError(f"无法移除扩展目录：{exc}", 500)
        try:
            shutil.rmtree(trash)
        except OSError as exc:
            # 删除中途失败：尽量恢复原目录，避免处于半删除状态
            try:
                if not target.exists() and trash.exists():
                    _move_dir(trash, target)
            except OSError:
                logger.exception("恢复扩展目录失败：%s", target)
            raise ExtensionInstallError(f"删除扩展文件失败：{exc}", 500)
        # 一并清理官方源安装的失败重试组件缓存（.cache-<id>，扩展目录之外不触碰）
        _remove_component_cache(root, ext_id)
        try:
            root.mkdir(parents=True, exist_ok=True)
            (root / f".uninstalled-{ext_id}").write_text(
                json.dumps(
                    {
                        "extension_id": ext_id,
                        "uninstalled_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            logger.warning("写入扩展 %s 的卸载标记失败（开发模式可能回退旧路径判定）", ext_id)
        job.succeed(message=f"扩展 {ext_id} 已卸载")
        return {
            "ok": True,
            "action": "uninstalled",
            "extension_id": ext_id,
            "job": job.snapshot(),
            "supervisor": supervisor,
        }

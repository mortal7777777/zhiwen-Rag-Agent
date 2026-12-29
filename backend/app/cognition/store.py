"""认知库文件存储：目录布局、跨进程锁、原子写、备份、扫描缓存与节点 CRUD。

设计稿 §4 / §5 / §6.5：
- 唯一正本在 ``COGNITION_DIR``（优先）；未设置时按 ``DATA_DIR/cognition``，
  默认 ``rag_knowledge_base/data/cognition/``（与桌面端 DATA_DIR 一致）；
- 所有写操作串行：模块内 RLock（按根路径）+ 跨进程文件锁 ``_meta/cognition.lock``；
- 原子写：同目录临时文件 → fsync → os.replace；写前备份到 ``_meta/backups/<date>/``；
- 每个动作返回 ``snapshot``（受影响文件 before/after 全文与 hash），撤销按
  hash 校验原样恢复；外部编辑改动后撤销返回 409 冲突；
- 索引 ``INDEX.md`` 全为派生，写入后由 store 重建。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .schema import (
    CONTENT_LIMITS,
    FILE_STATUSES,
    NODE_TYPES,
    block_hash,
    canonical_block,
    canonical_node_file,
    file_hash,
    normalize_date,
    normalize_node,
    parse_blocks,
    parse_node_file,
    parse_raw_blocks_with_offsets,
    scope_parts,
    today_str,
    valid_scope,
)

logger = logging.getLogger(__name__)

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_PROJECT_ROOT = _BACKEND_ROOT.parent
_META_DIR = "_meta"
_INDEX_NAME = "INDEX.md"


class CognitionError(RuntimeError):
    """认知库操作错误。"""


class CognitionConflict(CognitionError):
    """hash 校验冲突（文件被外部/手动修改，或目标不存在/状态不符）。"""


class CognitionNotFound(CognitionError):
    """节点/文件不存在。"""


def default_cognition_root() -> Path:
    env = os.environ.get("COGNITION_DIR")
    if env:
        return Path(env).expanduser()
    data_env = os.environ.get("DATA_DIR")
    if data_env:
        return Path(data_env).expanduser() / "cognition"
    return _PROJECT_ROOT / "data" / "cognition"


def cognition_root(settings=None) -> Path:
    """认知库根目录（环境变量优先；settings.data_dir 是外部知识库目录，不参与）。"""
    return default_cognition_root()


def normalize_project_dir(path: str | Path) -> str:
    """项目路径归一化：展开用户目录、绝对路径、normcase、统一正斜杠。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        resolved = Path(raw).expanduser().absolute()
    return os.path.normcase(str(resolved)).replace("\\", "/").rstrip("/")


def _slugify_project(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    return base[:40] or ""


def project_slug_for_path(norm_path: str) -> str:
    """稳定 slug：规范化目录名（ASCII 部分）+ '-' + sha1(norm_path)[:6]；中文名回退 project。"""
    if not norm_path:
        return ""
    name_part = Path(norm_path).name
    slug = _slugify_project(name_part) or "project"
    digest = hashlib.sha1(norm_path.encode("utf-8")).hexdigest()[:6]
    return f"{slug}-{digest}"


# ---------------- 跨进程锁 ----------------

_lock_registry: dict[str, threading.RLock] = {}
_lock_registry_guard = threading.Lock()
_tls = threading.local()


def _thread_rlock(key: str) -> threading.RLock:
    with _lock_registry_guard:
        lock = _lock_registry.get(key)
        if lock is None:
            lock = threading.RLock()
            _lock_registry[key] = lock
        return lock


class _CognitionFileLock:
    """认知根跨进程锁（同进程用 RLock + 线程内重入计数，跨进程用 OS 文件锁）。"""

    def __init__(self, root: Path, timeout: float = 8.0):
        self.path = Path(root) / _META_DIR / "cognition.lock"
        self.key = str(self.path)
        self.timeout = timeout
        self._rlock = _thread_rlock(self.key)
        self._handle = None

    def __enter__(self):
        self._rlock.acquire()
        depths = getattr(_tls, "locks", None)
        if depths is None:
            depths = {}
            _tls.locks = depths
        depth = int(depths.get(self.key, 0))
        if depth > 0:
            depths[self.key] = depth + 1
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout
        last_exc: Exception | None = None
        while True:
            handle = None
            try:
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
                handle = open(fd, "r+b", closefd=True)
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._handle = handle
                break
            except OSError as exc:
                last_exc = exc
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                if time.time() >= deadline:
                    self._rlock.release()
                    raise CognitionError(f"认知库写锁等待超时：{last_exc}")
                time.sleep(0.05)
        depths[self.key] = 1
        return self

    def __exit__(self, exc_type, exc, tb):
        depths = getattr(_tls, "locks", None) or {}
        depth = int(depths.get(self.key, 0))
        if depth > 1:
            depths[self.key] = depth - 1
            self._rlock.release()
            return False
        depths.pop(self.key, None)
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                handle.close()
            except OSError:
                pass
        self._rlock.release()
        return False


@dataclass
class CognitionSnapshot:
    nodes: dict[str, dict] = field(default_factory=dict)
    by_file: dict[str, list[str]] = field(default_factory=dict)
    files: dict[str, dict] = field(default_factory=dict)
    errors: list[dict] = field(default_factory=list)
    root: str = ""
    scanned_at: float = 0.0

    def node(self, node_id: str) -> dict | None:
        return self.nodes.get(str(node_id or "").lstrip("#"))


class CognitionStore:
    """文件认知存储。线程安全；跨进程写入用 `_meta/cognition.lock` 互斥。"""

    def __init__(self, root: str | Path | None = None, settings=None):
        self.settings = settings
        self.root = Path(root) if root is not None else cognition_root(settings)
        self.root = self.root.expanduser()
        self._scan_lock = threading.RLock()
        self._file_cache: dict[str, dict] = {}
        self._snapshot: CognitionSnapshot | None = None
        self._projects_cache: dict[str, str] | None = None

    # ---------------- 路径安全 ----------------

    @property
    def meta_dir(self) -> Path:
        return self.root / _META_DIR

    def _resolve(self, rel: str | Path) -> Path:
        """把相对路径解析到根内；拒绝绝对路径、`..`、`_meta` 与符号链接逃逸。"""
        raw = str(rel or "").replace("\\", "/").strip()
        if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
            raise CognitionError(f"非法路径：{rel!r}")
        parts = [p for p in raw.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts) or parts[0] == _META_DIR:
            raise CognitionError(f"非法路径：{rel!r}")
        if any(part.startswith(".") for part in parts):
            raise CognitionError(f"隐藏/临时路径不可访问：{rel!r}")
        candidate = (self.root / Path(*parts)).resolve()
        root_resolved = self.root.resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError as exc:
            raise CognitionError(f"路径越界：{rel!r}") from exc
        return candidate

    def _rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.root.resolve()).as_posix()

    def _is_meta_rel(self, rel: str) -> bool:
        return rel == _META_DIR or rel.startswith(_META_DIR + "/")

    # ---------------- 读写与备份 ----------------

    def _backup(self, rel: str, old_text: str) -> None:
        if old_text is None:
            return
        try:
            day = datetime.now().strftime("%Y-%m-%d")
            target = self.root / _META_DIR / "backups" / day / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                same = target.read_text(encoding="utf-8", errors="ignore") == old_text
                if not same:
                    target = target.with_name(
                        f"{target.stem}.{datetime.now().strftime('%H%M%S%f')}{target.suffix}"
                    )
            if not target.exists():
                target.write_text(old_text, encoding="utf-8", newline="\n")
        except OSError as exc:
            logger.warning("备份认知文件 %s 失败：%s", rel, exc)

    def _atomic_write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            last_exc: Exception | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError as exc:  # Windows 杀毒/占用时重试
                    last_exc = exc
                    time.sleep(0.05 * (attempt + 1))
            raise CognitionError(f"写入失败（文件被占用）：{path}：{last_exc}")
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _read_text(self, path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def _write_raw(self, rel: str, new_text: str | None, *, backup: bool = True) -> dict:
        """单文件原样写入/删除；返回快照条目。"""
        path = self._resolve(rel)
        old = self._read_text(path)
        entry = {
            "path": rel,
            "before": old,
            "before_hash": file_hash(old) if old is not None else None,
            "after": new_text,
            "after_hash": file_hash(new_text) if new_text is not None else None,
        }
        if backup and old is not None and old != new_text:
            self._backup(rel, old)
        if new_text is None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        else:
            self._atomic_write(path, new_text)
        self._invalidate(rel)
        return entry

    def _invalidate(self, rel: str | None = None) -> None:
        if rel is None:
            self._file_cache.clear()
        else:
            self._file_cache.pop(rel, None)
        self._snapshot = None

    # ---------------- 扫描/解析 ----------------

    def _iter_md_files(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        out: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            rel_dir = Path(dirpath).relative_to(self.root).as_posix() if Path(dirpath) != self.root else ""
            if rel_dir == _META_DIR or rel_dir.startswith(_META_DIR + "/"):
                dirnames[:] = []
                continue
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and not (rel_dir == "" and d == _META_DIR)
            )
            for name in sorted(filenames):
                if not name.endswith(".md") or name.startswith(".") or name == _INDEX_NAME:
                    continue
                out.append(Path(dirpath) / name)
        return out

    def _parse_file(self, path: Path, rel: str) -> tuple[list[dict], list[str]]:
        text = path.read_text(encoding="utf-8", errors="replace")
        if _is_single_node_file(rel):
            node, err = parse_node_file(text)
            if node is None:
                return [], [f"{rel}: {err}"]
            node["_file"] = rel
            node["_kind"] = "node"
            return [node], []
        nodes, errors = parse_blocks(text)
        for node in nodes:
            node["_file"] = rel
            node["_kind"] = "block"
        return nodes, [f"{rel}: {e}" for e in errors]

    def _snapshot_unchanged(self, snapshot: CognitionSnapshot) -> bool:
        """外部编辑器改动检测：逐文件比较 mtime/size；新增/删除也视为变化。"""
        try:
            paths = self._iter_md_files()
        except OSError:
            return False
        seen: set[str] = set()
        for path in paths:
            try:
                rel = self._rel(path)
                stat = path.stat()
            except (OSError, ValueError):
                return False
            seen.add(rel)
            info = snapshot.files.get(rel)
            if (
                info is None
                or info.get("mtime_ns") != stat.st_mtime_ns
                or info.get("size") != stat.st_size
            ):
                return False
        return len(seen) == len(snapshot.files)

    def scan(self, force: bool = False) -> CognitionSnapshot:
        """扫描并缓存：只重读 mtime/size 变化的文件，返回不可变语义的快照。"""
        with self._scan_lock:
            if self._snapshot is not None and not force and self._snapshot_unchanged(self._snapshot):
                return self._snapshot
            files: dict[str, dict] = {}
            nodes: dict[str, dict] = {}
            by_file: dict[str, list[str]] = {}
            errors: list[dict] = []
            seen_paths: set[str] = set()
            for path in self._iter_md_files():
                try:
                    rel = self._rel(path)
                except (OSError, ValueError):
                    continue
                seen_paths.add(rel)
                try:
                    stat = path.stat()
                except OSError:
                    continue
                cached = self._file_cache.get(rel)
                if (
                    cached is not None
                    and cached.get("mtime_ns") == stat.st_mtime_ns
                    and cached.get("size") == stat.st_size
                ):
                    parsed_nodes = cached["nodes"]
                    parsed_errors = cached["errors"]
                    digest = cached["hash"]
                else:
                    try:
                        text = path.read_text(encoding="utf-8", errors="replace")
                    except OSError as exc:
                        errors.append({"file": rel, "error": str(exc)})
                        continue
                    parsed_nodes, parsed_errors = self._parse_file(path, rel)
                    digest = file_hash(text)
                    self._file_cache[rel] = {
                        "mtime_ns": stat.st_mtime_ns,
                        "size": stat.st_size,
                        "hash": digest,
                        "nodes": parsed_nodes,
                        "errors": parsed_errors,
                    }
                files[rel] = {"hash": digest, "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}
                for message in parsed_errors:
                    errors.append({"file": rel, "error": message})
                ids: list[str] = []
                for node in parsed_nodes:
                    nid = str(node.get("id") or "")
                    if nid in nodes:
                        errors.append({"file": rel, "error": f"节点 id 重复：{nid}（已存在 {nodes[nid].get('_file')}）"})
                        continue
                    nodes[nid] = node
                    ids.append(nid)
                if ids:
                    by_file[rel] = ids
            # 清理缓存里已删除的文件
            for stale in list(self._file_cache):
                if stale not in seen_paths:
                    self._file_cache.pop(stale, None)
            self._snapshot = CognitionSnapshot(
                nodes=nodes,
                by_file=by_file,
                files=files,
                errors=errors,
                root=str(self.root),
                scanned_at=time.time(),
            )
            return self._snapshot

    # ---------------- 项目映射 ----------------

    @property
    def _projects_path(self) -> Path:
        return self.meta_dir / "projects.json"

    def load_projects(self) -> dict[str, str]:
        if self._projects_cache is not None:
            return dict(self._projects_cache)
        data: dict[str, str] = {}
        try:
            raw = self._projects_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = {str(k): str(v) for k, v in parsed.items() if k and v}
        except (OSError, ValueError):
            data = {}
        self._projects_cache = data
        return dict(data)

    def save_projects(self, mapping: dict[str, str]) -> None:
        with _CognitionFileLock(self.root):
            self._projects_path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(
                self._projects_path,
                json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            self._projects_cache = dict(mapping)

    def register_project(self, project_dir: str | Path) -> str:
        """登记项目路径并返回 slug（已存在复用）。"""
        norm = normalize_project_dir(project_dir)
        if not norm:
            return "unspecified"
        mapping = self.load_projects()
        if norm in mapping:
            return mapping[norm]
        slug = project_slug_for_path(norm)
        existing_slugs = set(mapping.values())
        if slug in existing_slugs:
            suffix = 2
            while f"{slug}-{suffix}" in existing_slugs:
                suffix += 1
            slug = f"{slug}-{suffix}"
        mapping[norm] = slug
        self.save_projects(mapping)
        return slug

    def scope_for_project(self, project_dir: str | Path | None) -> str:
        norm = normalize_project_dir(project_dir) if project_dir else ""
        if not norm:
            return ""
        mapping = self.load_projects()
        slug = mapping.get(norm) or project_slug_for_path(norm)
        return f"project:{slug}"

    def project_slug_exists(self, slug: str) -> bool:
        if slug == "unspecified":
            return True
        return slug in set(self.load_projects().values()) or (self.root / "projects" / slug).is_dir()

    # ---------------- 路由 ----------------

    def route_for_node(self, node: dict) -> str:
        """节点 → 文件相对路径（type/scope 决定）。"""
        node_type = str(node.get("type") or "fact")
        scope = str(node.get("scope") or "global")
        kind, value = scope_parts(scope)
        bucket = {
            "fact": "facts.md",
            "preference": "preferences.md",
            "experience": "experiences.md",
            "note": "notes.md",
        }.get(node_type, "facts.md")
        if kind == "project":
            slug = value or "unspecified"
            return f"projects/{slug}/{bucket}"
        if kind == "task":
            cls = value or "general"
            return f"domains/{cls}/{bucket}"
        return f"user/{bucket}"

    def file_for_node(self, node: dict) -> str:
        node_type = str(node.get("type") or "fact")
        nid = str(node.get("id") or "")
        if node_type == "method":
            return f"methods/principles/{nid}.md"
        if node_type == "note":
            return f"notes/{nid}.md"
        if node_type == "skill_digest":
            origin = str(node.get("skill_source") or "external")
            slug = str(node.get("skill_slug") or "").strip() or re.sub(
                r"[^a-z0-9]+", "", str(node.get("skill_name") or nid).lower()
            )
            return f"methods/digests/{origin}/{slug}.md"
        return self.route_for_node(node)

    # ---------------- 校验 ----------------

    def validate_node(self, node: dict, *, part: str = "node") -> list[str]:
        """服务端写入前校验；返回错误列表（空=通过）。"""
        errs: list[str] = []
        item = normalize_node(node)
        ntype = item["type"]
        if ntype not in NODE_TYPES:
            errs.append(f"未知节点类型：{ntype}")
        if not item["title"].strip():
            errs.append("缺少 title")
        if item["scope"] == "project:unspecified" and not item["scope_note"]:
            errs.append("project:unspecified 需要 scope_note 说明")
        if not valid_scope(item["scope"]):
            errs.append(f"非法 scope：{item['scope']}")
        if item["status"] not in FILE_STATUSES:
            errs.append(f"文件状态不允许：{item['status']}（proposed 只存 learning_actions）")
        if item["provenance"] not in ("self", "external", "system", "mixed"):
            errs.append(f"非法 provenance：{item['provenance']}")
        content = str(item.get("content") or "")
        if not content.strip():
            errs.append("缺少正文")
        limit = CONTENT_LIMITS.get(ntype, 600)
        if len(content) > limit:
            errs.append(f"正文超过上限 {limit} 字")
        if item["provenance"] == "external" and not item.get("origin"):
            errs.append("外部来源节点需要 origin")
        if ntype in ("preference", "experience") and not item.get("context"):
            errs.append(f"{ntype} 必须提供 context（何时/何地/对谁/为什么）")
        return errs

    # ---------------- 节点写操作 ----------------

    def add_node(
        self,
        fields: dict,
        *,
        expected_file_hash: str | None = None,
        backup: bool = True,
    ) -> tuple[dict, dict]:
        """追加条目块（fact/preference/experience）或单节点文件（method/note/digest）。"""
        node = normalize_node(fields)
        if node["id"] in self.scan().nodes:
            raise CognitionConflict(f"节点已存在：{node['id']}")
        errs = self.validate_node(node)
        if errs:
            raise CognitionError("；".join(errs))
        with _CognitionFileLock(self.root):
            if node["type"] in ("method", "note", "skill_digest"):
                rel = self.file_for_node(node)
                path = self._resolve(rel)
                if path.exists():
                    raise CognitionConflict(f"目标文件已存在：{rel}")
                entry = self._write_raw(rel, canonical_node_file(node), backup=backup)
                snap = {"files": [entry], "node_ids": [node["id"]]}
            else:
                rel = self.route_for_node(node)
                path = self._resolve(rel)
                old = self._read_text(path)
                if expected_file_hash is not None and old is not None:
                    if file_hash(old) != expected_file_hash:
                        raise CognitionConflict(f"{rel} 已被外部修改（hash 不一致）")
                if old and node["id"] in {n for n, *_ in parse_raw_blocks_with_offsets(old)}:
                    raise CognitionConflict(f"块已存在：{node['id']}")
                block = canonical_block(node)
                if old is None or not old.strip():
                    new_text = (
                        "<!-- cognition page: 条目块由 ## <id> · <title> 开头；INDEX.md 自动生成勿手改 -->\n\n"
                        + block
                        + "\n"
                    )
                else:
                    new_text = old.rstrip("\n") + "\n\n" + block + "\n"
                entry = self._write_raw(rel, new_text, backup=backup)
                snap = {"files": [entry], "node_ids": [node["id"]]}
            self.rebuild_index()
        return node, snap

    def _find_block(self, rel: str, node_id: str) -> tuple[str, int, int, str] | None:
        text = self._read_text(self._resolve(rel))
        if text is None:
            return None
        for nid, start, end, raw in parse_raw_blocks_with_offsets(text):
            if nid == node_id:
                return text, start, end, raw
        return None

    def replace_node(
        self,
        node_id: str,
        changes: dict,
        *,
        expected_block_hash: str | None = None,
        expected_file_hash: str | None = None,
        backup: bool = True,
        rebuild: bool = True,
    ) -> tuple[dict, dict, dict]:
        """替换节点（保留 id/type）；支持改 scope 时跨页搬迁。返回 (new, snapshot, old)。"""
        node_id = str(node_id or "").lstrip("#")
        with _CognitionFileLock(self.root):
            snap_now = self.scan()
            old = snap_now.nodes.get(node_id)
            if old is None:
                raise CognitionNotFound(f"节点不存在：{node_id}")
            old_clean = {k: v for k, v in old.items() if not k.startswith("_")}
            merged = dict(old_clean)
            for key, value in (changes or {}).items():
                if key in ("id", "type", "_file", "_kind"):
                    continue
                merged[key] = value
            merged = normalize_node(merged)
            merged["id"] = node_id
            merged["type"] = old_clean["type"]
            errs = self.validate_node(merged)
            if errs:
                raise CognitionError("；".join(errs))
            old_rel = str(old.get("_file") or self.file_for_node(old_clean))
            new_rel = self.file_for_node(merged)
            entries: list[dict] = []
            if old_rel == new_rel:
                found = self._find_block(old_rel, node_id) if old.get("_kind") == "block" else None
                path = self._resolve(old_rel)
                text = self._read_text(path)
                if text is None:
                    raise CognitionNotFound(f"节点文件不存在：{old_rel}")
                if expected_file_hash is not None and file_hash(text) != expected_file_hash:
                    raise CognitionConflict(f"{old_rel} 已被外部修改（hash 不一致）")
                if old.get("_kind") == "block":
                    if found is None:
                        raise CognitionNotFound(f"条目块不存在：{node_id}")
                    _, start, end, raw = found
                    if expected_block_hash is not None and block_hash(raw) != expected_block_hash:
                        raise CognitionConflict(f"块 {node_id} 已被修改（hash 不一致）")
                    new_block = canonical_block(merged)
                    before = text[:start].rstrip("\n")
                    after = text[end:].lstrip("\n")
                    new_text = (before + ("\n\n" if before else "") + new_block + ("\n\n" + after if after else "") + "\n")
                    entry = self._write_raw(old_rel, new_text, backup=backup)
                else:
                    old_node, err = parse_node_file(text)
                    if old_node is None:
                        raise CognitionConflict(f"{old_rel} 解析失败：{err}")
                    if expected_block_hash is not None:
                        cur_block = canonical_node_file(old_node)
                        if block_hash(cur_block) != expected_block_hash:
                            raise CognitionConflict(f"节点 {node_id} 已被修改（hash 不一致）")
                    entry = self._write_raw(old_rel, canonical_node_file(merged), backup=backup)
                entries.append(entry)
            else:
                if expected_file_hash is not None:
                    old_text = self._read_text(self._resolve(old_rel))
                    if old_text is None or file_hash(old_text) != expected_file_hash:
                        raise CognitionConflict(f"{old_rel} 已被外部修改（hash 不一致）")
                if old.get("_kind") == "block":
                    found = self._find_block(old_rel, node_id)
                    if found is None:
                        raise CognitionNotFound(f"条目块不存在：{node_id}")
                    old_text, start, end, raw = found
                    if expected_block_hash is not None and block_hash(raw) != expected_block_hash:
                        raise CognitionConflict(f"块 {node_id} 已被修改（hash 不一致）")
                    before = old_text[:start].rstrip("\n")
                    after = old_text[end:].lstrip("\n")
                    remain = (before + ("\n\n" + after if after else "")).strip("\n")
                    old_new = (
                        "<!-- cognition page: 条目块由 ## <id> · <title> 开头；INDEX.md 自动生成勿手改 -->\n\n"
                        + remain
                        + "\n"
                        if remain
                        else None
                    )
                    entries.append(self._write_raw(old_rel, old_new, backup=backup))
                    target_path = self._resolve(new_rel)
                    target_text = self._read_text(target_path)
                    block = canonical_block(merged)
                    if target_text is None or not target_text.strip():
                        new_text = (
                            "<!-- cognition page: 条目块由 ## <id> · <title> 开头；INDEX.md 自动生成勿手改 -->\n\n"
                            + block
                            + "\n"
                        )
                    else:
                        new_text = target_text.rstrip("\n") + "\n\n" + block + "\n"
                    entries.append(self._write_raw(new_rel, new_text, backup=backup))
                else:
                    entries.append(self._write_raw(old_rel, None, backup=backup))
                    entries.append(self._write_raw(new_rel, canonical_node_file(merged), backup=backup))
            snap = {
                "files": entries,
                "node_ids": [node_id],
                "old_file": old_rel,
                "new_file": new_rel,
                "old_block_hash": block_hash(
                    canonical_block(old_clean) if old.get("_kind") == "block" else canonical_node_file(old_clean)
                ),
            }
            if rebuild:
                self.rebuild_index()
        return merged, snap, old_clean

    def delete_node(
        self,
        node_id: str,
        *,
        expected_block_hash: str | None = None,
        backup: bool = True,
    ) -> tuple[dict, dict]:
        """删除节点（撤销新增/note 撤销用）；返回 (snapshot, old_node)。"""
        node_id = str(node_id or "").lstrip("#")
        with _CognitionFileLock(self.root):
            snap_now = self.scan()
            old = snap_now.nodes.get(node_id)
            if old is None:
                raise CognitionNotFound(f"节点不存在：{node_id}")
            old_clean = {k: v for k, v in old.items() if not k.startswith("_")}
            rel = str(old.get("_file") or self.file_for_node(old_clean))
            entries: list[dict] = []
            if old.get("_kind") == "block":
                found = self._find_block(rel, node_id)
                if found is None:
                    raise CognitionNotFound(f"条目块不存在：{node_id}")
                text, start, end, raw = found
                if expected_block_hash is not None and block_hash(raw) != expected_block_hash:
                    raise CognitionConflict(f"块 {node_id} 已被修改（hash 不一致）")
                before = text[:start].rstrip("\n")
                after = text[end:].lstrip("\n")
                remain = (before + ("\n\n" + after if after else "")).strip("\n")
                new_text = (
                    "<!-- cognition page: 条目块由 ## <id> · <title> 开头；INDEX.md 自动生成勿手改 -->\n\n"
                    + remain
                    + "\n"
                    if remain
                    else None
                )
                entries.append(self._write_raw(rel, new_text, backup=backup))
            else:
                entries.append(self._write_raw(rel, None, backup=backup))
            # 清理指向本节点的反向链接（尽力而为，同一快照内）
            snap_files = {e["path"] for e in entries}
            for other_id, other in snap_now.nodes.items():
                if other_id == node_id:
                    continue
                links = dict(other.get("links") or {})
                changed = False
                if links.get("superseded_by") == node_id:
                    links.pop("superseded_by", None)
                    changed = True
                if node_id in (links.get("sources") or []):
                    links["sources"] = [s for s in links["sources"] if s != node_id]
                    changed = True
                if links.get("principle_id") == node_id:
                    links.pop("principle_id", None)
                    changed = True
                other_clean = {k: v for k, v in other.items() if not k.startswith("_")}
                if other_clean.get("principle_id") == node_id:
                    other_clean["principle_id"] = None
                    changed = True
                if changed:
                    other_clean["links"] = links
                    if other.get("_kind") == "block":
                        found = self._find_block(other["_file"], other_id)
                        if found:
                            text, start, end, _raw = found
                            before = text[:start].rstrip("\n")
                            after = text[end:].lstrip("\n")
                            new_text = (
                                before + "\n\n" + canonical_block(other_clean) + "\n" + ("\n" + after + "\n" if after else "")
                            )
                            entries.append(self._write_raw(other["_file"], new_text, backup=backup))
                            snap_files.add(other["_file"])
                    elif other.get("_file") not in snap_files:
                        entries.append(
                            self._write_raw(other["_file"], canonical_node_file(other_clean), backup=backup)
                        )
                        snap_files.add(other["_file"])
            snap = {"files": entries, "node_ids": [node_id]}
            self.rebuild_index()
        return snap, old_clean

    def _rollback_entries(self, entries: list[dict]) -> dict | None:
        """多文件写入中途失败时尽力回滚已写文件；回滚失败返回剩余快照（可稍后撤销）。"""
        if not entries:
            return None
        snap = {"files": list(entries)}
        try:
            self.revert_snapshot(snap)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("多文件写入回滚失败（保留快照供撤销）：%s", exc)
            return snap

    def _run_atomic(self, entries: list[dict], fn) -> None:
        """执行多文件写操作；异常时回滚已写条目，回滚失败则在异常上挂 partial 快照。"""
        try:
            fn()
        except Exception as exc:
            leftover = self._rollback_entries(entries)
            if leftover is not None:
                try:
                    setattr(exc, "cognition_partial_snapshot", leftover)
                except Exception:  # noqa: BLE001
                    pass
            raise

    def add_principle(
        self,
        fields: dict,
        source_ids: list[str] | None = None,
        *,
        backup: bool = True,
    ) -> tuple[dict, dict]:
        """新建原则文件；sources 双向链接（源节点 links.principle_id / digest.principle_id）。

        多文件写入非原子：中途失败会回滚已写文件；回滚也失败时异常携带
        ``cognition_partial_snapshot``（剩余半成品快照，可撤销）。
        """
        sources = [str(s).strip() for s in (source_ids or []) if str(s).strip()]
        data = dict(fields)
        data["type"] = "method"
        links = dict(data.get("links") or {})
        if sources:
            links["sources"] = list(dict.fromkeys(list(links.get("sources") or []) + sources))
        data["links"] = links
        node = normalize_node(data)
        if node["id"] in self.scan().nodes:
            raise CognitionConflict(f"节点已存在：{node['id']}")
        errs = self.validate_node(node)
        if errs:
            raise CognitionError("；".join(errs))
        with _CognitionFileLock(self.root):
            entries: list[dict] = []
            rel = self.file_for_node(node)
            if self._resolve(rel).exists():
                raise CognitionConflict(f"原则文件已存在：{rel}")

            def _write_all() -> None:
                entries.append(self._write_raw(rel, canonical_node_file(node), backup=backup))
                self._link_sources(sources, node["id"], backup=backup, entries_out=entries)
                self.rebuild_index()

            self._run_atomic(entries, _write_all)
            snap = {"files": entries, "node_ids": [node["id"], *sources]}
        return node, snap

    def _link_sources(
        self,
        sources: list[str],
        principle_id: str,
        *,
        backup: bool,
        entries_out: list[dict] | None = None,
    ) -> list[dict]:
        entries: list[dict] = entries_out if entries_out is not None else []
        snapshot = self.scan(force=True)
        touched: set[str] = set()
        for source_id in sources:
            src = snapshot.nodes.get(source_id)
            if src is None:
                continue
            clean = {k: v for k, v in src.items() if not k.startswith("_")}
            rel = str(src.get("_file") or self.file_for_node(clean))
            if rel in touched:
                continue
            if clean.get("type") == "skill_digest":
                if clean.get("principle_id") == principle_id:
                    continue
                clean["principle_id"] = principle_id
            else:
                links = dict(clean.get("links") or {})
                if links.get("principle_id") == principle_id:
                    continue
                links["principle_id"] = principle_id
                clean["links"] = links
            if src.get("_kind") == "block":
                found = self._find_block(rel, source_id)
                if found is None:
                    continue
                text, start, end, _raw = found
                before = text[:start].rstrip("\n")
                after = text[end:].lstrip("\n")
                new_text = (
                    before
                    + ("\n\n" if before else "")
                    + canonical_block(clean)
                    + "\n"
                    + ("\n" + after + "\n" if after else "")
                )
                entries.append(self._write_raw(rel, new_text, backup=backup))
            else:
                entries.append(self._write_raw(rel, canonical_node_file(clean), backup=backup))
            touched.add(rel)
        return entries

    def link_principle_sources(
        self,
        principle_id: str,
        source_id: str,
        *,
        add: bool = True,
        backup: bool = True,
    ) -> tuple[dict, dict]:
        """在原则节点 sources 追加/移除来源，并维护反向链接。"""
        principle_id = str(principle_id or "").lstrip("#")
        source_id = str(source_id or "").lstrip("#")
        with _CognitionFileLock(self.root):
            snapshot = self.scan(force=True)
            principle = snapshot.nodes.get(principle_id)
            if principle is None:
                raise CognitionNotFound(f"原则不存在：{principle_id}")
            if principle.get("type") != "method":
                raise CognitionError(f"目标不是原则节点：{principle_id}")
            clean = {k: v for k, v in principle.items() if not k.startswith("_")}
            links = dict(clean.get("links") or {})
            sources = [str(s) for s in (links.get("sources") or [])]
            if add and source_id not in sources:
                sources.append(source_id)
            if not add and source_id in sources:
                sources = [s for s in sources if s != source_id]
            links["sources"] = sources
            clean["links"] = links
            if add:
                # 混合来源 → provenance=mixed（自身 + 外部）
                source_node = snapshot.nodes.get(source_id)
                if source_node is not None:
                    provs = set()
                    for sid in sources:
                        sn = snapshot.nodes.get(sid)
                        if sn is not None:
                            provs.add(str(sn.get("provenance") or ""))
                    if "external" in provs and ("self" in provs or "mixed" in provs):
                        clean["provenance"] = "mixed"
            entries: list[dict] = []

            def _write_all() -> None:
                entries.append(
                    self._write_raw(self.file_for_node(clean), canonical_node_file(clean), backup=backup)
                )
                if add:
                    self._link_sources([source_id], principle_id, backup=backup, entries_out=entries)
                    return
                src = snapshot.nodes.get(source_id)
                if src is not None:
                    src_clean = {k: v for k, v in src.items() if not k.startswith("_")}
                    if src_clean.get("type") == "skill_digest":
                        src_clean["principle_id"] = None
                    else:
                        src_links = dict(src_clean.get("links") or {})
                        src_links.pop("principle_id", None)
                        src_clean["links"] = src_links
                    src_rel = str(src.get("_file") or self.file_for_node(src_clean))
                    if src.get("_kind") == "block":
                        found = self._find_block(src_rel, source_id)
                        if found:
                            text, start, end, _raw = found
                            before = text[:start].rstrip("\n")
                            after = text[end:].lstrip("\n")
                            new_text = before + ("\n\n" if before else "") + canonical_block(src_clean) + "\n" + ("\n" + after + "\n" if after else "")
                            entries.append(self._write_raw(src_rel, new_text, backup=backup))
                    else:
                        entries.append(self._write_raw(src_rel, canonical_node_file(src_clean), backup=backup))
                self.rebuild_index()

            self._run_atomic(entries, _write_all)
            snap = {"files": entries, "node_ids": [principle_id, source_id]}
        return clean, snap

    def link_source(
        self, source_id: str, principle_id: str | None, *, backup: bool = True
    ) -> tuple[dict | None, dict]:
        """给来源节点（digest 或条目）写 principle_id。principle_id=None 表示解除。"""
        source_id = str(source_id or "").lstrip("#")
        with _CognitionFileLock(self.root):
            snapshot = self.scan(force=True)
            src = snapshot.nodes.get(source_id)
            if src is None:
                raise CognitionNotFound(f"来源节点不存在：{source_id}")
            clean = {k: v for k, v in src.items() if not k.startswith("_")}
            rel = str(src.get("_file") or self.file_for_node(clean))
            if clean.get("type") == "skill_digest":
                clean["principle_id"] = principle_id
            else:
                links = dict(clean.get("links") or {})
                if principle_id:
                    links["principle_id"] = principle_id
                else:
                    links.pop("principle_id", None)
                clean["links"] = links
            if src.get("_kind") == "block":
                found = self._find_block(rel, source_id)
                if found is None:
                    raise CognitionNotFound(f"条目块不存在：{source_id}")
                text, start, end, _raw = found
                before = text[:start].rstrip("\n")
                after = text[end:].lstrip("\n")
                new_text = before + ("\n\n" if before else "") + canonical_block(clean) + "\n" + ("\n" + after + "\n" if after else "")
                entry = self._write_raw(rel, new_text, backup=backup)
            else:
                entry = self._write_raw(rel, canonical_node_file(clean), backup=backup)
            self.rebuild_index()
        return clean, {"files": [entry], "node_ids": [source_id]}

    # ---------------- 撤销（按快照 hash 校验） ----------------

    def _current_file_hash(self, rel: str) -> tuple[bool, str | None]:
        try:
            path = self._resolve(rel)
        except CognitionError:
            return False, None
        current = self._read_text(path)
        return True, (file_hash(current) if current is not None else None)

    def check_snapshot_revertible(self, snapshot: dict) -> list[str]:
        """检查快照当前是否可撤销：按文件操作逆序模拟，返回冲突文件列表（空=可撤销）。"""
        files = (snapshot or {}).get("files") or []
        conflicts: list[str] = []
        tracked: dict[str, str | None] = {}
        valid_paths: dict[str, bool] = {}
        for entry in reversed(files):
            rel = str(entry.get("path") or "")
            if rel not in tracked:
                ok, cur_hash = self._current_file_hash(rel)
                valid_paths[rel] = ok
                tracked[rel] = cur_hash
            if not valid_paths.get(rel):
                conflicts.append(rel or "?")
                continue
            cur_hash = tracked[rel]
            before_hash = entry.get("before_hash")
            after_hash = entry.get("after_hash")
            if cur_hash == before_hash:
                continue  # 已恢复（部分失败重试幂等）
            if cur_hash != after_hash:
                conflicts.append(rel)
                continue
            tracked[rel] = before_hash
        return list(dict.fromkeys(conflicts))

    def revert_snapshot(self, snapshot: dict) -> dict:
        """按快照逆序恢复；目标被改动/缺失 → CognitionConflict；已恢复的文件幂等跳过。"""
        files = (snapshot or {}).get("files") or []
        if not files:
            raise CognitionError("快照为空，无法撤销")
        with _CognitionFileLock(self.root):
            conflicts = self.check_snapshot_revertible(snapshot)
            if conflicts:
                raise CognitionConflict(
                    "目标已被手动/外部修改，无法撤销：" + ", ".join(conflicts[:5])
                )
            for entry in reversed(files):
                rel = str(entry.get("path") or "")
                ok, cur_hash = self._current_file_hash(rel)
                if not ok:
                    raise CognitionConflict(f"路径不可访问：{rel}")
                before_hash = entry.get("before_hash")
                if cur_hash == before_hash:
                    continue
                before = entry.get("before")
                if before is None:
                    self._write_raw(rel, None, backup=False)
                else:
                    self._write_raw(rel, before, backup=False)
            self.rebuild_index()
        return {"ok": True, "files": len(files)}

    # ---------------- INDEX 重建 ----------------

    def _index_text(self, title: str, nodes: list[dict]) -> str:
        """派生目录视图（P2-9）：按类型/scope 分组列出全部 active/stale 节点。

        不按 scope/技能启用状态过滤；实际注入由 render.py 统一过滤，勿把 INDEX
        当作注入清单使用。
        """
        lines = [
            f"# {title}",
            "",
            "<!-- 自动生成的派生索引；请勿手动编辑（源文件在目录内） -->",
            "",
        ]
        ordered = sorted(nodes, key=lambda n: (str(n.get("type")), str(n.get("scope")), str(n.get("id"))))
        for node in ordered:
            if node.get("status") not in ("active", "stale"):
                continue
            label = _source_label(node)
            stale = "|待复核" if node.get("status") == "stale" else ""
            when = str(node.get("when_to_use") or node.get("context") or "").split("\n")[0][:60]
            lines.append(
                f"- [{node.get('type')}|{node.get('scope')}|{node.get('status')}{stale}] "
                f"{node.get('title')} — {when}（#{node.get('id')}；{label}）"
            )
        if len(lines) == 4:
            lines.append("（暂无生效条目）")
        return "\n".join(lines) + "\n"

    def rebuild_index(self) -> dict:
        """重建所有派生 INDEX.md（从当前快照；不动正文）。

        methods/INDEX.md 列出全部 method 节点（不论 scope/技能启用状态），仅是
        派生目录视图；注入过滤（scope、技能启用、外部验证）由 render.py 负责。
        """
        snapshot = self.scan(force=True)
        nodes = list(snapshot.nodes.values())
        targets: dict[str, list[dict]] = {"INDEX.md": []}
        targets["user/INDEX.md"] = []
        for node in nodes:
            kind, value = scope_parts(node.get("scope") or "global")
            if kind == "project":
                targets.setdefault(f"projects/{value}/INDEX.md", []).append(node)
            elif kind == "task":
                targets.setdefault(f"domains/{value}/INDEX.md", []).append(node)
            elif node.get("type") in ("preference", "fact", "experience", "note"):
                targets["user/INDEX.md"].append(node)
            else:
                targets["INDEX.md"].append(node)
            if node.get("type") == "method":
                targets.setdefault("methods/INDEX.md", []).append(node)
        built = 0
        try:
            with _CognitionFileLock(self.root, timeout=3.0):
                for rel, items in targets.items():
                    title = "认知库索引" if rel == "INDEX.md" else f"认知索引 · {rel.replace('/INDEX.md', '')}"
                    path = self._resolve(rel)
                    new_text = self._index_text(title, items)
                    old = self._read_text(path)
                    if old != new_text:
                        self._atomic_write(path, new_text)
                        built += 1
        except CognitionError as exc:
            logger.warning("重建认知索引失败：%s", exc)
        return {"rebuilt": built, "files": len(targets)}

    # ---------------- 查询辅助 ----------------

    def node_by_id(self, node_id: str) -> dict | None:
        return self.scan().nodes.get(str(node_id or "").lstrip("#"))

    def read_file(self, rel: str) -> str | None:
        path = self._resolve(rel)
        return self._read_text(path)

    def list_nodes(
        self,
        *,
        node_type: str | None = None,
        scope: str | None = None,
        status: str | None = None,
        provenance: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        snapshot = self.scan()
        rows = []
        needle = str(q or "").strip().lower()
        for node in snapshot.nodes.values():
            if node_type and node.get("type") != node_type:
                continue
            if scope and node.get("scope") != scope:
                continue
            if status and node.get("status") != status:
                continue
            if provenance and node.get("provenance") != provenance:
                continue
            if needle:
                hay = " ".join(
                    str(node.get(k) or "")
                    for k in ("title", "content", "context", "when_to_use", "id")
                ).lower()
                if needle not in hay:
                    continue
            rows.append(node)
        rows.sort(key=lambda n: (str(n.get("scope")), str(n.get("type")), str(n.get("id"))))
        total = len(rows)
        limit = max(1, min(500, int(limit or 100)))
        offset = max(0, int(offset or 0))
        page = rows[offset : offset + limit]
        return {
            "items": [
                {
                    "id": n.get("id"),
                    "type": n.get("type"),
                    "title": n.get("title"),
                    "scope": n.get("scope"),
                    "status": n.get("status"),
                    "provenance": n.get("provenance"),
                    "confidence": n.get("confidence"),
                    "when_to_use": n.get("when_to_use"),
                    "principle_id": n.get("principle_id"),
                    "file": n.get("_file"),
                    "summary": str(n.get("content") or "")[:120],
                }
                for n in page
            ],
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": offset + len(page) < total,
        }

    def overview(self) -> dict:
        snapshot = self.scan()
        by_type: dict[str, int] = {}
        by_scope: dict[str, int] = {}
        by_status: dict[str, int] = {}
        by_provenance: dict[str, int] = {}
        stale = 0
        for node in snapshot.nodes.values():
            by_type[node.get("type")] = by_type.get(node.get("type"), 0) + 1
            by_scope[node.get("scope")] = by_scope.get(node.get("scope"), 0) + 1
            by_status[node.get("status")] = by_status.get(node.get("status"), 0) + 1
            by_provenance[node.get("provenance")] = by_provenance.get(node.get("provenance"), 0) + 1
            if node.get("status") == "stale":
                stale += 1
        digest_nodes = [n for n in snapshot.nodes.values() if n.get("type") == "skill_digest"]
        principle_nodes = [n for n in snapshot.nodes.values() if n.get("type") == "method"]
        return {
            "root": str(self.root),
            "total": len(snapshot.nodes),
            "by_type": by_type,
            "by_scope": by_scope,
            "by_status": by_status,
            "by_provenance": by_provenance,
            "stale": stale,
            "digests": len(digest_nodes),
            "principles": len(principle_nodes),
            "errors": list(snapshot.errors),
            "files": len(snapshot.files),
        }


def _source_label(node: dict) -> str:
    prov = str(node.get("provenance") or "self")
    if prov == "external":
        origin = str(node.get("skill_source") or node.get("origin") or "").strip()
        return f"外·{origin}" if origin and origin not in ("digest", "external") else "外"
    if prov == "mixed":
        return "己+外"
    if prov == "system":
        return "内置"
    return "己"


def _is_single_node_file(rel: str) -> bool:
    return (
        rel.startswith("methods/principles/")
        or rel.startswith("notes/")
        or rel.startswith("methods/digests/")
    )


# ---------------- 单例（按根路径） ----------------

_STORES: dict[str, CognitionStore] = {}
_STORES_LOCK = threading.Lock()


def get_store(settings=None, root: str | Path | None = None) -> CognitionStore:
    """按解析后的根目录缓存一个 store（测试传 root 隔离）。"""
    resolved = str(Path(root).expanduser().resolve()) if root is not None else str(cognition_root(settings).expanduser().resolve())
    with _STORES_LOCK:
        store = _STORES.get(resolved)
        if store is None:
            store = CognitionStore(root=resolved, settings=settings)
            _STORES[resolved] = store
        return store

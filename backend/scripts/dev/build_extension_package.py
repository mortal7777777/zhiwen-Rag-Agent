"""扩展包构建脚本（阶段 3 后续补全）：把 OpenSearch / OCR Worker 打成可安装扩展包。

用法（仓库根执行；也可用 conda Python 运行）：
    # 知识库扩展（OpenSearch 目录默认排除顶层 data/、logs/，避免把运行数据打进包）
    python backend/scripts/dev/build_extension_package.py knowledge_base ^
        --source "D:/AI/.../opensearch-3.5.0" --version 1.0.0 --out dist/extensions ^
        --catalog dist/extensions/catalog.json

    # OCR 扩展（reference 模式引用现有 Python 绝对路径，适合本地/开发验证）
    python backend/scripts/dev/build_extension_package.py ocr ^
        --worker-script backend/scripts/dev/paddle_ocr_worker.py ^
        --python D:/conda_envs/pytorch_env/python.exe --version 1.0.0 ^
        --out dist/extensions --catalog dist/extensions/catalog.json

    # OCR 自包含包（bundle 模式把独立 Python 目录/文件复制进 runtime/；需无符号链接）
    python backend/scripts/dev/build_extension_package.py ocr ^
        --worker-script backend/scripts/dev/paddle_ocr_worker.py ^
        --python D:/standalone-python --python-mode bundle --archive tar.gz ^
        --out dist/extensions --catalog-url https://example.com/extensions/ocr-1.0.0.tar.gz

产物：
- `<out>/<id>-<version>.zip` 或 `.tar.gz`（或 `--archive none` 时输出目录 `<out>/<id>-<version>/`）；
- 归档内根目录直接是 `manifest.json` + 载荷（知识库 `opensearch/`；OCR `paddle_ocr_worker.py`、
  可选 `runtime/`、`models/`）；
- 可选更新 catalog 文件（`{"extensions": [{"id","version","name","description","path|url","sha256","size"}]}`），
  输出 JSON（`--json`）便于脚本消费。

安全约定：拒绝源目录中的符号链接/特殊文件；路径必须存在且入口产物齐全；
生成的 manifest 用 `app.extensions.validate_manifest` + `manifest_entry_detail` 自检
（与后端安装时校验同一套逻辑）；默认不覆盖已有产物，覆盖需 `--force`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
import time
import uuid
import zipfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.extension_installer import sha256_directory  # noqa: E402
from app.extensions import (  # noqa: E402
    MANIFEST_FILENAME,
    ManifestError,
    SUPPORTED_EXTENSION_IDS,
    manifest_entry_detail,
    parse_version,
    validate_manifest,
)

DEFAULT_NAMES = {
    "knowledge_base": "知识库扩展",
    "ocr": "OCR 扫描件解析扩展",
}
DEFAULT_DESCRIPTIONS = {
    "knowledge_base": "OpenSearch 检索服务（外置知识库扩展包）",
    "ocr": "PP-StructureV3 OCR Worker（外置 OCR 扩展包）",
}
DEFAULT_KB_EXCLUDES = {"data", "logs"}
_EXEC_SUFFIXES = {".exe", ".bat", ".cmd", ".sh", ".dll", ".so", ".dylib", ".py"}


class PackageBuildError(ValueError):
    """扩展包构建失败（消息可直接展示）。"""


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _copy_file(src: Path, dest: Path) -> None:
    if src.is_symlink():
        raise PackageBuildError(f"源路径包含符号链接，已拒绝：{src}")
    if not src.is_file():
        raise PackageBuildError(f"源路径不是普通文件：{src}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)


def _copy_tree(
    src: Path,
    dest: Path,
    *,
    excludes: set[str] | None = None,
) -> None:
    """安全复制目录：拒绝符号链接/特殊文件，按相对路径排除顶层或嵌套条目。"""
    src = Path(src)
    if src.is_symlink():
        raise PackageBuildError(f"源目录是符号链接，已拒绝：{src}")
    if not src.is_dir():
        raise PackageBuildError(f"源路径不是目录：{src}")
    excludes = {str(item).strip().strip("/\\").replace("\\", "/") for item in (excludes or set()) if str(item).strip()}
    dest.mkdir(parents=True, exist_ok=False)
    for current, dirs, files in os.walk(src, followlinks=False):
        current_path = Path(current)
        rel_current = current_path.relative_to(src)

        def _rel(name: str) -> str:
            return (rel_current / name).as_posix()

        kept_dirs: list[str] = []
        for name in dirs:
            full = current_path / name
            if full.is_symlink():
                raise PackageBuildError(f"源目录包含符号链接目录，已拒绝：{full}")
            if _rel(name) in excludes:
                continue
            kept_dirs.append(name)
            (dest / rel_current / name).mkdir(parents=True, exist_ok=True)
        dirs[:] = kept_dirs
        for name in files:
            full = current_path / name
            if full.is_symlink():
                raise PackageBuildError(f"源目录包含符号链接文件，已拒绝：{full}")
            if not full.is_file():
                raise PackageBuildError(f"源目录包含不支持的条目：{full}")
            if _rel(name) in excludes:
                continue
            target = dest / rel_current / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(full, target)


def _file_mode(path: Path) -> int:
    if path.suffix.lower() in _EXEC_SUFFIXES:
        return 0o755
    try:
        if os.name != "nt" and os.access(path, os.X_OK):
            return 0o755
    except OSError:
        pass
    return 0o644


def _write_zip(package_dir: Path, archive_path: Path) -> None:
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(
            package_dir.rglob("*"), key=lambda p: p.relative_to(package_dir).as_posix()
        ):
            if path.is_symlink():
                raise PackageBuildError(f"打包内容包含符号链接：{path}")
            if path.is_dir():
                continue
            if not path.is_file():
                raise PackageBuildError(f"打包内容包含不支持的条目：{path}")
            rel = path.relative_to(package_dir).as_posix()
            info = zipfile.ZipInfo(rel)
            stat_result = path.stat()
            local_time = time.localtime(stat_result.st_mtime)[:6]
            if local_time[0] < 1980:
                local_time = (1980, 1, 1, 0, 0, 0)
            info.date_time = local_time
            info.external_attr = (_file_mode(path) & 0xFFFF) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            info.file_size = stat_result.st_size
            with open(path, "rb") as reader, zf.open(info, "w") as writer:
                shutil.copyfileobj(reader, writer, 1024 * 1024)


def _write_tar_gz(package_dir: Path, archive_path: Path) -> None:
    with tarfile.open(archive_path, "w:gz") as tf:
        for path in sorted(
            package_dir.rglob("*"), key=lambda p: p.relative_to(package_dir).as_posix()
        ):
            if path.is_symlink():
                raise PackageBuildError(f"打包内容包含符号链接：{path}")
            if path.is_dir():
                continue
            if not path.is_file():
                raise PackageBuildError(f"打包内容包含不支持的条目：{path}")
            rel = path.relative_to(package_dir).as_posix()
            tf.add(path, arcname=rel, recursive=False)


def _directory_size(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _find_python_in_dir(python_dir: Path) -> Path | None:
    candidates = (
        ("Scripts/python.exe", "python.exe")
        if os.name == "nt"
        else ("bin/python", "bin/python3", "python", "python3")
    )
    for relative in candidates:
        candidate = python_dir / relative
        if candidate.is_file():
            return candidate
    return None


def _parse_env_items(items: list[str] | None) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for item in items or []:
        text = str(item)
        if "=" not in text:
            raise PackageBuildError(f"--env 需为 KEY=VALUE 形式：{text!r}")
        key, _, value = text.partition("=")
        key = key.strip()
        if not key:
            raise PackageBuildError(f"--env 键名不能为空：{text!r}")
        env_map[key] = value
    return env_map


def _populate_knowledge_base(
    package_dir: Path,
    *,
    source: str | Path | None,
    excludes: list[str] | None,
    include_data: bool,
) -> dict:
    if not source:
        raise PackageBuildError("knowledge_base 打包需要 --source 指定 OpenSearch 安装目录")
    source_path = Path(source).expanduser()
    if source_path.is_symlink():
        raise PackageBuildError(f"--source 不能是符号链接：{source_path}")
    if not source_path.is_dir():
        raise PackageBuildError(f"OpenSearch 安装目录不存在：{source_path}")
    launcher = (
        source_path / "bin" / "opensearch.bat"
        if os.name == "nt"
        else source_path / "bin" / "opensearch"
    )
    if not launcher.is_file():
        raise PackageBuildError(f"OpenSearch 目录缺少当前平台启动脚本：{launcher}")
    exclude_set: set[str] = set() if include_data else set(DEFAULT_KB_EXCLUDES)
    for item in excludes or []:
        text = str(item).strip().replace("\\", "/")
        if text:
            exclude_set.add(text)
    _copy_tree(source_path, package_dir / "opensearch", excludes=exclude_set)
    return {
        "config": {"opensearch_home": "opensearch"},
        "health": {"type": "http", "url": "http://127.0.0.1:9200/_cluster/health"},
    }


def _populate_ocr(
    package_dir: Path,
    *,
    worker_script: str | Path | None,
    python: str | Path | None,
    python_mode: str,
    env_items: list[str] | None,
    model_dir: str | Path | None,
) -> dict:
    if not worker_script:
        raise PackageBuildError("ocr 打包需要 --worker-script 指定 Worker 脚本")
    worker_src = Path(worker_script).expanduser()
    if worker_src.is_symlink():
        raise PackageBuildError(f"--worker-script 不能是符号链接：{worker_src}")
    if not worker_src.is_file():
        raise PackageBuildError(f"Worker 脚本不存在：{worker_src}")
    shutil.copy2(worker_src, package_dir / "paddle_ocr_worker.py")
    config: dict = {"ocr_worker_script": "paddle_ocr_worker.py"}
    env_map = _parse_env_items(env_items)
    if env_map:
        config["env"] = env_map

    if model_dir:
        model_src = Path(model_dir).expanduser()
        if model_src.is_symlink() or not model_src.is_dir():
            raise PackageBuildError(f"--model-dir 不是有效目录：{model_src}")
        _copy_tree(model_src, package_dir / "models")
        config["model_dir"] = "models"

    if python:
        python_path = Path(python).expanduser()
        if python_path.is_symlink():
            raise PackageBuildError(f"--python 不能是符号链接：{python_path}")
        if not python_path.exists():
            raise PackageBuildError(f"Python 解释器不存在：{python_path}")
        if python_mode == "reference":
            config["ocr_worker_python"] = str(python_path.resolve())
            config["allow_external_paths"] = True
        elif python_mode == "bundle":
            if python_path.is_dir():
                launcher = _find_python_in_dir(python_path)
                if launcher is None:
                    raise PackageBuildError(
                        f"--python 目录中未找到 Python 可执行文件：{python_path}"
                    )
                _copy_tree(python_path, package_dir / "runtime" / "python")
                rel_exe = launcher.relative_to(python_path).as_posix()
                config["ocr_worker_python"] = f"runtime/python/{rel_exe}"
            elif python_path.is_file():
                target_name = python_path.name
                _copy_file(python_path, package_dir / "runtime" / target_name)
                config["ocr_worker_python"] = f"runtime/{target_name}"
            else:
                raise PackageBuildError(f"--python 不是文件或目录：{python_path}")
        else:
            raise PackageBuildError(f"不支持的 --python-mode：{python_mode}")
    return {
        "config": config,
        "health": {"type": "http", "url": "http://127.0.0.1:8090/health"},
    }


def _build_manifest(
    ext_id: str,
    version: str,
    *,
    name: str | None,
    description: str | None,
    payload_meta: dict,
) -> dict:
    manifest = {
        "schema": 1,
        "id": ext_id,
        "name": (name or DEFAULT_NAMES.get(ext_id, ext_id)).strip(),
        "description": (
            description
            if description is not None
            else DEFAULT_DESCRIPTIONS.get(ext_id, "")
        ).strip(),
        "version": version,
        "kind": "local",
        "config": payload_meta["config"],
        "health": payload_meta["health"],
    }
    return manifest


def _catalog_path_value(final_path: Path, catalog_path: Path | None) -> str:
    if catalog_path is None:
        return str(final_path)
    catalog_resolved = catalog_path.expanduser().resolve()
    try:
        return Path(os.path.relpath(final_path, catalog_resolved.parent)).as_posix()
    except ValueError:
        return str(final_path)


def _update_catalog_file(catalog_path: Path, entry: dict) -> None:
    catalog_path = catalog_path.expanduser().resolve()
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    entries: list[dict] = []
    if catalog_path.exists():
        try:
            data = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise PackageBuildError(f"现有 catalog 文件无法解析：{exc}")
        raw = data.get("extensions") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            raise PackageBuildError(
                '现有 catalog 格式必须是 {"extensions": [...]} 或数组'
            )
        entries = [item for item in raw if isinstance(item, dict)]
    entries = [
        item
        for item in entries
        if not (
            item.get("id") == entry.get("id")
            and str(item.get("version", "")).strip() == str(entry.get("version", ""))
        )
    ]
    entries.append(entry)
    temp = catalog_path.with_name(catalog_path.name + f".tmp-{uuid.uuid4().hex}")
    try:
        temp.write_text(
            json.dumps({"extensions": entries}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(temp, catalog_path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def build_extension_package(
    ext_id: str,
    *,
    out_dir: str | Path,
    version: str = "1.0.0",
    archive: str = "zip",
    force: bool = False,
    name: str | None = None,
    description: str | None = None,
    catalog_path: str | Path | None = None,
    catalog_url: str | None = None,
    source: str | Path | None = None,
    worker_script: str | Path | None = None,
    python: str | Path | None = None,
    python_mode: str = "reference",
    env_items: list[str] | None = None,
    excludes: list[str] | None = None,
    include_data: bool = False,
    model_dir: str | Path | None = None,
) -> dict:
    """构建扩展包目录/归档并可选更新 catalog；返回产物信息 dict。"""
    if ext_id not in SUPPORTED_EXTENSION_IDS:
        raise PackageBuildError(f"未知扩展 id：{ext_id}")
    version_text = str(version or "").strip()
    try:
        parse_version(version_text)
    except ManifestError as exc:
        raise PackageBuildError(f"version 不合法：{exc}")
    archive_norm = str(archive or "zip").strip().lower()
    if archive_norm == "tgz":
        archive_norm = "tar.gz"
    if archive_norm not in ("zip", "tar.gz", "none"):
        raise PackageBuildError(
            f"不支持的归档格式：{archive}（可选 zip / tar.gz / none）"
        )
    out_path = Path(out_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    staging = out_path / f".build-{ext_id}-{uuid.uuid4().hex}"
    package_dir = staging / "package"
    try:
        package_dir.mkdir(parents=True, exist_ok=False)
        if ext_id == "knowledge_base":
            payload_meta = _populate_knowledge_base(
                package_dir,
                source=source,
                excludes=excludes,
                include_data=include_data,
            )
        else:
            payload_meta = _populate_ocr(
                package_dir,
                worker_script=worker_script,
                python=python,
                python_mode=python_mode,
                env_items=env_items,
                model_dir=model_dir,
            )
        manifest = _build_manifest(
            ext_id,
            version_text,
            name=name,
            description=description,
            payload_meta=payload_meta,
        )
        try:
            validated = validate_manifest(
                manifest, expected_id=ext_id, base_dir=package_dir
            )
        except ManifestError as exc:
            raise PackageBuildError(f"生成的扩展清单无效：{exc}")
        (package_dir / MANIFEST_FILENAME).write_text(
            json.dumps(validated, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        entry_ok, entry_detail = manifest_entry_detail(
            ext_id, validated, package_dir
        )
        if not entry_ok:
            raise PackageBuildError(f"扩展入口校验失败：{entry_detail}")

        catalog_file = Path(catalog_path).expanduser().resolve() if catalog_path else None
        if archive_norm == "none":
            final_path = out_path / f"{ext_id}-{version_text}"
            if final_path.exists() and not force:
                raise PackageBuildError(
                    f"输出目录已存在：{final_path}（使用 --force 覆盖）"
                )
            if final_path.exists():
                shutil.rmtree(final_path)
            os.replace(package_dir, final_path)
            sha256 = sha256_directory(final_path)
            size = _directory_size(final_path)
        else:
            suffix = ".zip" if archive_norm == "zip" else ".tar.gz"
            final_path = out_path / f"{ext_id}-{version_text}{suffix}"
            if final_path.exists() and not force:
                raise PackageBuildError(
                    f"输出文件已存在：{final_path}（使用 --force 覆盖）"
                )
            temp_archive = staging / final_path.name
            if archive_norm == "zip":
                _write_zip(package_dir, temp_archive)
            else:
                _write_tar_gz(package_dir, temp_archive)
            if final_path.exists():
                final_path.unlink()
            os.replace(temp_archive, final_path)
            sha256 = _sha256_file(final_path)
            size = final_path.stat().st_size

        entry: dict = {
            "id": ext_id,
            "version": version_text,
            "name": validated["name"],
            "description": validated["description"],
            "sha256": sha256,
            "size": size,
        }
        catalog_url_text = str(catalog_url or "").strip()
        if catalog_url_text:
            entry["url"] = catalog_url_text
        else:
            entry["path"] = _catalog_path_value(final_path, catalog_file)
        if catalog_file is not None:
            _update_catalog_file(catalog_file, entry)
        return {
            "ok": True,
            "extension_id": ext_id,
            "version": version_text,
            "path": str(final_path),
            "format": archive_norm,
            "sha256": sha256,
            "size": size,
            "manifest": validated,
            "catalog_entry": entry,
            "catalog": str(catalog_file) if catalog_file else None,
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="构建知问外置扩展包（OpenSearch / OCR Worker）及 catalog 条目"
    )
    parser.add_argument("extension_id", choices=list(SUPPORTED_EXTENSION_IDS))
    parser.add_argument("--version", default="1.0.0", help="扩展版本（语义化，默认 1.0.0）")
    parser.add_argument(
        "--out",
        default="dist/extensions",
        help="输出目录（默认 dist/extensions）",
    )
    parser.add_argument(
        "--archive",
        choices=["zip", "tar.gz", "none"],
        default="zip",
        help="归档格式；none=只输出目录（默认 zip）",
    )
    parser.add_argument("--force", action="store_true", help="覆盖已存在的产物")
    parser.add_argument("--name", default=None, help="扩展显示名")
    parser.add_argument("--description", default=None, help="扩展说明")
    parser.add_argument("--catalog", default=None, help="写入/更新的 catalog.json 路径")
    parser.add_argument(
        "--catalog-url",
        default=None,
        help="写入 catalog 的下载 URL（提供时条目用 url 而非本地 path）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出构建结果")

    kb = parser.add_argument_group("knowledge_base 选项")
    kb.add_argument("--source", default=None, help="OpenSearch 安装目录")
    kb.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="排除的顶层/嵌套相对路径（可重复；默认排除 data、logs）",
    )
    kb.add_argument(
        "--include-data",
        action="store_true",
        help="不排除默认的 data/logs（谨慎：可能把索引数据打进包）",
    )

    ocr = parser.add_argument_group("ocr 选项")
    ocr.add_argument("--worker-script", default=None, help="paddle_ocr_worker.py 路径")
    ocr.add_argument("--python", default=None, help="OCR Worker 使用的 Python 解释器/目录")
    ocr.add_argument(
        "--python-mode",
        choices=["reference", "bundle"],
        default="reference",
        help="reference=清单引用绝对路径（allow_external_paths）；bundle=复制进 runtime/（默认 reference）",
    )
    ocr.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="写入 manifest config.env 的额外环境变量（可重复）",
    )
    ocr.add_argument("--model-dir", default=None, help="可选模型目录（复制为 models/）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = build_extension_package(
            args.extension_id,
            out_dir=args.out,
            version=args.version,
            archive=args.archive,
            force=args.force,
            name=args.name,
            description=args.description,
            catalog_path=args.catalog,
            catalog_url=args.catalog_url,
            source=args.source,
            worker_script=args.worker_script,
            python=args.python,
            python_mode=args.python_mode,
            env_items=args.env,
            excludes=args.exclude,
            include_data=args.include_data,
            model_dir=args.model_dir,
        )
    except (PackageBuildError, ManifestError) as exc:
        print(f"[build_extension_package] 失败：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[build_extension_package] 完成：{result['extension_id']} v{result['version']}")
        print(f"  产物：{result['path']}（{result['size']} 字节）")
        print(f"  sha256：{result['sha256']}")
        if result.get("catalog"):
            print(f"  catalog：{result['catalog']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

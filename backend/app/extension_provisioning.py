"""扩展包官方源安装配方（阶段 3 后续补全：小扩展包 + 官方源下载大依赖）。

设计约定（2026-12-17 用户确认）：
- 所有大依赖（OpenSearch、BGE/reranker 模型、OCR 独立 Python/依赖、Paddle 模型缓存）
  都放在扩展目录内；卸载扩展时一并删除（另清 ``.cache-<id>`` 临时组件缓存）。
- 知识库扩展：OpenSearch 官方发行包必需；本地 BGE/reranker 模型可选
  （``include_models=False`` 可跳过，之后用 ``only_models=True`` 补下，或改用 API 模型）。
- OCR 扩展：自动下载 python-build-standalone 独立 Python，并用 pip 从官方源
  安装 ``paddlepaddle==3.2.2``（Paddle 官方 CPU 源）+ ``requirements-ocr-service.txt``；
  PP-StructureV3 模型在首次复杂解析时由 PaddleX 官方源下载到扩展目录内缓存
  （``PADDLE_PDX_CACHE_HOME`` 由 manifest ``config.model_cache_dir`` 指定）。
- 组件级复用：扩展目录内按组件分目录，install-meta 记录组件指纹；
  升级/补下模型/失败重试时，未变化组件优先从现有扩展目录或 ``.cache-<id>``
  通过硬链接复用，不重复下载大文件；安装成功清理 ``.cache-<id>``，失败保留供重试。
- 配方硬编码在后端（版本/URL/校验和/依赖清单），随 app 发布；catalog 只用于
  小扩展包/离线归档分发，不能改写官方下载地址。环境变量可为镜像/测试覆盖 URL
  与校验和（``ZHIWEN_PROVISION_*``）。
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .extension_installer import (
    ExtensionInstallCancelled,
    ExtensionInstallError,
    _JobContext,
    _is_within,
)
from .extensions import (
    INSTALL_META_FILENAME,
    MANIFEST_FILENAME,
    ManifestError,
    compare_versions,
    extensions_dir,
    manifest_entry_detail,
    read_manifest_state,
    validate_manifest,
)

logger = logging.getLogger(__name__)

RECIPE_SCHEMA = 1
KNOWLEDGE_BASE_EXTENSION_VERSION = "1.1.0"
OCR_EXTENSION_VERSION = "1.0.0"

# ---- 官方源与固定版本（2026-12-17 核对可达；校验和来自官方 .sha512 / release digest） ----
OPENSEARCH_VERSION = "3.5.0"
OPENSEARCH_URL = (
    "https://artifacts.opensearch.org/releases/bundle/opensearch/"
    "3.5.0/opensearch-3.5.0-windows-x64.zip"
)
OPENSEARCH_SHA512 = (
    "4e5f386dc79911d4ad7d1b278ec2de4a60440c6810bb049464976c76503c1534"
    "304426a72d20790a92c19999e14693e34ea14421cd1113c22d6342093ec29951"
)
OPENSEARCH_SIZE = 1073896780

PYTHON_STANDALONE_VERSION = "3.12.16+20261215"
PYTHON_STANDALONE_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    "20261215/cpython-3.12.16%2B20261215-x86_64-pc-windows-msvc-install_only_stripped.tar.gz"
)
PYTHON_STANDALONE_SHA256 = (
    "51ce1061f62891598a63d3adefd55d4e6381ac82f2d2dbc7fe352511789831da"
)
PYTHON_STANDALONE_SIZE = 22404750
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"
PIP_INDEX_URL_DEFAULT = "https://pypi.org/simple"
PADDLE_INDEX_URL_DEFAULT = "https://www.paddlepaddle.org.cn/packages/stable/cpu/"
PADDLE_REQUIREMENT = "paddlepaddle==3.2.2"
OCR_REQUIREMENTS_FILENAME = "requirements-ocr-service.txt"
OCR_REQUIREMENTS = [
    "fastapi==0.137.1",
    "uvicorn==0.49.0",
    "pymupdf==1.28.2",
    "pillow==12.2.0",
    "pydantic==2.13.4",
    "numpy>=1.24,<2.4",
    "PyYAML==6.0.2",
    "chardet>=5.0,<6",
    "paddleocr[doc-parser]==3.7.0",
]
EMBEDDING_REPO_KEY = "embedding"
RERANKER_REPO_KEY = "reranker"
EMBEDDING_DEST = "models/bge-base-zh-v1.5"
RERANKER_DEST = "models/models--BAAI--bge-reranker-v2-m3"
PADDLE_MODEL_SOURCE_DEFAULT = "bos"
TORCH_REQUIREMENT_DEFAULT = "torch==2.7.1"
TORCH_INDEX_URL_DEFAULT = "https://download.pytorch.org/whl/cpu"
LOCAL_MODEL_WORKER_FILENAME = "local_model_worker.py"
LOCAL_MODEL_REQUIREMENTS_FILENAME = "requirements-local-models.txt"
LOCAL_MODEL_REQUIREMENTS = [
    "fastapi==0.137.1",
    "uvicorn==0.49.0",
    "pydantic==2.13.4",
    "numpy>=1.24,<2.4",
    "PyYAML==6.0.2",
    "sentence-transformers==5.7.0",
    "transformers<5",
]
LOCAL_RUNTIME_DEPS_ESTIMATE_BYTES = 2500 * 1024 ** 2  # torch CPU + sentence-transformers 等
MODEL_SOURCE_DEFAULT = "modelscope,huggingface"
HF_ENDPOINT_DEFAULT = "https://huggingface.co"
MODELSCOPE_ENDPOINT_DEFAULT = "https://modelscope.cn"

# 磁盘空间预检估算（解压/下载同存的峰值；同盘硬链接复用不重复占用块）
DISK_MARGIN_BYTES = 256 * 1024 ** 2
OPENSEARCH_ARCHIVE_RATIO = 3  # 压缩包 + 解压后目录（官方 zip 约 1.0GB → 解压约 2.0GB）
OCR_DEPS_ESTIMATE_BYTES = 3 * 1024 ** 3  # paddlepaddle CPU + paddleocr 等依赖解压后
MODEL_ESTIMATE_BYTES = {
    EMBEDDING_REPO_KEY: 470 * 1024 ** 2,
    RERANKER_REPO_KEY: 2400 * 1024 ** 2,
}


# ---------------------------------------------------------------------- 配方摘要


def recipe_version(ext_id: str) -> str:
    return (
        KNOWLEDGE_BASE_EXTENSION_VERSION
        if ext_id == "knowledge_base"
        else OCR_EXTENSION_VERSION
    )


def recipe_info(ext_id: str) -> dict | None:
    """供前端展示/判断的官方源配方摘要。"""
    if ext_id == "knowledge_base":
        return {
            "schema": RECIPE_SCHEMA,
            "extension_id": ext_id,
            "version": KNOWLEDGE_BASE_EXTENSION_VERSION,
            "requires_network": True,
            "models_optional": True,
            # 本地模型由扩展目录内独立运行时（runtime/python + torch CPU +
            # sentence-transformers）执行，冻结核心也可使用
            "local_models_supported": True,
            "components": [
                {
                    "name": "opensearch",
                    "version": OPENSEARCH_VERSION,
                    "size": OPENSEARCH_SIZE,
                    "optional": False,
                    "label": f"OpenSearch {OPENSEARCH_VERSION}（Windows x64，官方发行包）",
                },
                {
                    "name": "runtime",
                    "version": f"Python {PYTHON_STANDALONE_VERSION} + {TORCH_REQUIREMENT_DEFAULT} CPU + sentence-transformers",
                    "optional": True,
                    "label": "本地模型运行时（独立 Python + torch CPU + sentence-transformers）",
                },
                {
                    "name": "embedding",
                    "version": "BAAI/bge-base-zh-v1.5",
                    "optional": True,
                    "label": "BGE 嵌入模型 bge-base-zh-v1.5",
                },
                {
                    "name": "reranker",
                    "version": "BAAI/bge-reranker-v2-m3",
                    "optional": True,
                    "label": "BGE 重排模型 bge-reranker-v2-m3",
                },
            ],
            "model_source_default": "modelscope,huggingface",
        }
    if ext_id == "ocr":
        return {
            "schema": RECIPE_SCHEMA,
            "extension_id": ext_id,
            "version": OCR_EXTENSION_VERSION,
            "requires_network": True,
            "models_optional": True,
            "components": [
                {
                    "name": "python",
                    "version": PYTHON_STANDALONE_VERSION,
                    "size": PYTHON_STANDALONE_SIZE,
                    "optional": False,
                    "label": f"独立 Python {PYTHON_STANDALONE_VERSION}",
                },
                {
                    "name": "pydeps",
                    "version": f"{PADDLE_REQUIREMENT} + paddleocr[doc-parser]==3.7.0",
                    "optional": False,
                    "label": "PaddlePaddle CPU + OCR Python 依赖（PyPI / Paddle 官方源）",
                },
                {
                    "name": "worker",
                    "version": OCR_EXTENSION_VERSION,
                    "optional": False,
                    "label": "OCR Worker 脚本",
                },
            ],
            "model_source_default": PADDLE_MODEL_SOURCE_DEFAULT,
        }
    return None


def official_update_available(ext_id: str, installed_version: str | None) -> bool:
    if not installed_version or ext_id not in ("knowledge_base", "ocr"):
        return False
    try:
        return compare_versions(recipe_version(ext_id), str(installed_version)) > 0
    except ManifestError:
        return False


def models_installed(components: dict | None) -> bool:
    comps = components if isinstance(components, dict) else {}
    return {"embedding", "reranker", "runtime"} <= set(comps)


# ---------------------------------------------------------------------- 环境与资源


def _env_or_os(env: dict | None) -> dict:
    return os.environ if env is None else env


def _env_str(env: dict, key: str, default: str = "") -> str:
    value = str(env.get(key, "") or "").strip()
    return value or default


def _env_size(env: dict, key: str, default: int) -> int:
    raw = str(env.get(key, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _cfg_str(
    env: dict, settings, env_key: str, setting_key: str, default: str
) -> str:
    """配置优先级：显式环境变量 > 设置页可调项 > 内置默认。"""
    explicit = str(env.get(env_key, "") or "").strip()
    if explicit:
        return explicit
    if settings is not None and setting_key:
        try:
            from .runtime_config import effective_or

            value = str(effective_or(settings, setting_key, "") or "").strip()
            if value:
                return value
        except Exception:  # noqa: BLE001
            pass
    return default


def _python_archive_url(env: dict, settings=None) -> str:
    return _cfg_str(
        env,
        settings,
        "ZHIWEN_PROVISION_PYTHON_URL",
        "provisioning_python_url",
        PYTHON_STANDALONE_URL,
    )


def _resource_candidates(*parts: str) -> list[Path]:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(str(meipass)).joinpath(*parts))
    repo = Path(__file__).resolve().parents[2]
    candidates.append(repo.joinpath(*parts))
    # 也兼容冻结时 __file__ 位于 _MEIPASS/app 的情况
    candidates.append(Path(__file__).resolve().parents[1].joinpath(*parts))
    return candidates


def find_worker_script_source() -> Path:
    for candidate in _resource_candidates("scripts", "dev", "paddle_ocr_worker.py"):
        if candidate.is_file():
            return candidate
    raise ExtensionInstallError(
        "找不到 OCR Worker 脚本（scripts/dev/paddle_ocr_worker.py），无法官方源安装", 500
    )


def find_model_downloader_script() -> Path:
    for candidate in _resource_candidates("scripts", "download_models.py"):
        if candidate.is_file():
            return candidate
    raise ExtensionInstallError("找不到模型下载脚本（scripts/download_models.py）", 500)


def find_local_model_worker_source() -> Path:
    for candidate in _resource_candidates("scripts", "dev", "local_model_worker.py"):
        if candidate.is_file():
            return candidate
    raise ExtensionInstallError(
        "找不到本地模型运行时脚本（scripts/dev/local_model_worker.py）", 500
    )


_downloader_cache: dict[str, object] = {}


def _load_model_downloader():
    path = find_model_downloader_script()
    key = str(path.resolve())
    cached = _downloader_cache.get(key)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location("zhiwen_download_models", path)
    if spec is None or spec.loader is None:
        raise ExtensionInstallError("无法加载模型下载脚本", 500)
    module = importlib.util.module_from_spec(spec)
    sys.modules["zhiwen_download_models"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001
        raise ExtensionInstallError(f"加载模型下载脚本失败：{exc}", 500)
    _downloader_cache[key] = module
    return module


# ---------------------------------------------------------------------- 通用工具


def _fingerprint(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _link_or_copy_file(src: Path, dest: Path) -> None:
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)


def _link_or_copy_tree(src: Path, dest: Path) -> None:
    """硬链接复用（同盘零拷贝）失败时回退复制；拒绝符号链接。"""
    src = Path(src)
    dest = Path(dest)
    if src.is_symlink():
        raise OSError(f"源路径是符号链接：{src}")
    if src.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        _link_or_copy_file(src, dest)
        return
    if not src.is_dir():
        raise FileNotFoundError(str(src))
    dest.mkdir(parents=True, exist_ok=False)
    for current, dirs, files in os.walk(src, followlinks=False):
        current_path = Path(current)
        rel = current_path.relative_to(src)
        for name in dirs:
            full = current_path / name
            if full.is_symlink():
                raise OSError(f"源目录包含符号链接：{full}")
            (dest / rel / name).mkdir(parents=True, exist_ok=True)
        for name in files:
            full = current_path / name
            if full.is_symlink():
                raise OSError(f"源目录包含符号链接：{full}")
            target = dest / rel / name
            target.parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy_file(full, target)


def _normalize_suffix(url: str, default: str = ".pkg") -> str:
    from urllib.parse import urlparse

    path = urlparse(url).path.lower()
    for suffix in (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar", ".zip"):
        if path.endswith(suffix):
            return suffix
    return default


class _ProgressWindow:
    """把某个组件的局部进度映射到全局 [0, 1) 并写入任务状态。"""

    def __init__(self, job: _JobContext, base: float, span: float) -> None:
        self.job = job
        self.base = max(0.0, min(1.0, base))
        self.span = max(0.0, span)

    def update(
        self,
        frac: float,
        *,
        phase: str | None = None,
        message: str | None = None,
        **extra,
    ) -> None:
        clamped = max(0.0, min(1.0, float(frac)))
        fields: dict = {
            "progress": round(min(0.98, self.base + self.span * clamped), 4),
        }
        if phase is not None:
            fields["phase"] = phase
        if message is not None:
            fields["message"] = message
        fields.update(extra)
        self.job.update(**fields)


def _download_artifact(
    url: str,
    dest: Path,
    *,
    job: _JobContext,
    progress: _ProgressWindow,
    label: str,
    expected_sha256: str | None = None,
    expected_sha512: str | None = None,
    expected_size: int | None = None,
    env: dict | None = None,
    partial_dir: Path | None = None,
) -> None:
    """下载大文件到扩展安装包（支持持久 .part 断点续传 + 取消）。

    partial_dir 存在时把未完成分片存放在 ``partial_dir``（通常是 ``.cache-<id>/downloads``），
    失败/取消后重试会从已有字节用 HTTP Range 续传；校验失败会删除分片。
    """
    from .capabilities import is_local_url
    from .network import make_httpx_client, make_local_client

    env_eff = _env_or_os(env)
    max_download, _, _ = _installer_limits(env_eff)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if partial_dir is not None:
        try:
            partial_dir.mkdir(parents=True, exist_ok=True)
            suffix = _normalize_suffix(url)
            part = (
                partial_dir
                / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:20]}{suffix}.part"
            )
        except OSError:
            part = dest.with_name(dest.name + ".part")
    else:
        part = dest.with_name(dest.name + ".part")

    progress.update(
        0.0,
        phase="download",
        message=f"正在{label}…",
        bytes_done=0,
        bytes_total=expected_size,
    )
    client_factory = make_local_client if is_local_url(url) else make_httpx_client
    attempts = 4
    last_error = ""
    completed = False

    def _drop_part() -> None:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass

    def _drop_part_and_dirs() -> None:
        _drop_part()
        if partial_dir is not None:
            try:
                partial_dir.rmdir()
            except OSError:
                pass
            try:
                partial_dir.parent.rmdir()
            except OSError:
                pass

    for attempt in range(attempts):
        job.raise_if_cancelled()
        try:
            offset = part.stat().st_size if part.exists() else 0
        except OSError:
            offset = 0
        headers: dict[str, str] = {}
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
        try:
            with client_factory(timeout=60.0, follow_redirects=True) as client:
                with client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    if status == 416 and offset > 0:
                        _drop_part()
                        last_error = "HTTP 416（续传分片失效，已重置）"
                        continue
                    if status == 206 and offset > 0:
                        content_range = response.headers.get("content-range") or ""
                        match = re.match(
                            r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range.strip()
                        )
                        if not match or int(match.group(1)) != offset:
                            _drop_part()
                            last_error = "Content-Range 与续传偏移不一致"
                            continue
                        total = (
                            None
                            if match.group(3) == "*"
                            else int(match.group(3))
                        ) or 0
                        if not total:
                            content_length = response.headers.get("content-length")
                            if content_length and str(content_length).strip().isdigit():
                                total = offset + int(str(content_length).strip())
                        mode = "ab"
                    elif status == 200:
                        offset = 0
                        _drop_part()
                        content_length = response.headers.get("content-length")
                        total = expected_size or (
                            int(content_length)
                            if content_length and str(content_length).strip().isdigit()
                            else 0
                        )
                        mode = "wb"
                    else:
                        raise ExtensionInstallError(
                            f"{label}失败：HTTP {status}（{url}）", 502
                        )
                    if total and total > max_download:
                        raise ExtensionInstallError(
                            f"{label}失败：文件体积超过上限（{max_download} 字节）", 400
                        )
                    done = offset
                    with open(part, mode) as out:
                        for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                            job.raise_if_cancelled()
                            if not chunk:
                                continue
                            done += len(chunk)
                            if done > max_download:
                                raise ExtensionInstallError(
                                    f"{label}失败：文件体积超过上限（{max_download} 字节）", 400
                                )
                            out.write(chunk)
                            frac = (done / total) if total else 0.0
                            progress.update(
                                frac * 0.55,
                                phase="download",
                                message=f"正在{label}（{done // (1024 * 1024)} MB"
                                + (
                                    f" / {total // (1024 * 1024)} MB"
                                    if total
                                    else ""
                                )
                                + "）…",
                                bytes_done=done,
                                bytes_total=total or None,
                            )
                    completed = True
                    break
        except ExtensionInstallCancelled:
            # 保留 .part 供下次续传；取消异常交给调用方处理
            raise
        except ExtensionInstallError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络中断：保留分片重试
            if job.cancel_requested:
                raise ExtensionInstallCancelled() from exc
            last_error = str(exc)[:200]
            if attempt + 1 < attempts:
                progress.update(
                    max(0.0, progress.base),
                    phase="download",
                    message=f"{label}下载中断，正在断点续传（{attempt + 2}/{attempts}）…",
                )
                time.sleep(0.2)
                continue
            if partial_dir is None:
                _drop_part()
            raise ExtensionInstallError(f"{label}失败：{last_error}", 502)

    if not completed:
        raise ExtensionInstallError(f"{label}失败：{last_error or '下载未完成'}", 502)

    try:
        actual_size = part.stat().st_size
    except OSError as exc:
        raise ExtensionInstallError(f"{label}读取失败：{str(exc)[:160]}", 500)
    if expected_size is not None and expected_size > 0 and actual_size != expected_size:
        _drop_part_and_dirs()
        raise ExtensionInstallError(
            f"{label}校验失败：文件大小 {actual_size} 与预期 {expected_size} 不一致", 400
        )
    if expected_sha256:
        h256 = hashlib.sha256()
        try:
            with open(part, "rb") as handle:
                while True:
                    block = handle.read(1024 * 1024)
                    if not block:
                        break
                    h256.update(block)
        except OSError as exc:
            raise ExtensionInstallError(f"{label}校验读取失败：{str(exc)[:160]}", 500)
        actual = h256.hexdigest()
        if not hmac.compare_digest(actual.lower(), expected_sha256.lower()):
            _drop_part_and_dirs()
            raise ExtensionInstallError(
                f"{label}校验失败：sha256 期望 {expected_sha256.lower()}，实际 {actual}", 400
            )
    if expected_sha512:
        h512 = hashlib.sha512()
        try:
            with open(part, "rb") as handle:
                while True:
                    block = handle.read(1024 * 1024)
                    if not block:
                        break
                    h512.update(block)
        except OSError as exc:
            raise ExtensionInstallError(f"{label}校验读取失败：{str(exc)[:160]}", 500)
        actual = h512.hexdigest()
        if not hmac.compare_digest(actual.lower(), expected_sha512.lower()):
            _drop_part_and_dirs()
            raise ExtensionInstallError(
                f"{label}校验失败：sha512 期望 {expected_sha512.lower()[:32]}…，实际 {actual[:32]}…",
                400,
            )
    try:
        os.replace(part, dest)
    except OSError as exc:
        # 跨卷/占用回退：复制后删分片
        try:
            shutil.copy2(part, dest)
            _drop_part()
        except OSError:
            raise ExtensionInstallError(f"{label}写入安装包失败：{str(exc)[:160]}", 500)
    progress.update(
        0.55,
        phase="download",
        message=f"{label}完成",
        bytes_done=actual_size,
        bytes_total=actual_size,
    )


def _installer_limits(env: dict):
    from . import extension_installer as installer

    return installer._limits(env)


def _find_extract_root(extracted: Path, predicate, *, max_depth: int = 2) -> Path:
    if predicate(extracted):
        return extracted
    frontier = [extracted]
    for _ in range(max_depth):
        next_frontier: list[Path] = []
        for current in sorted(frontier):
            try:
                entries = [
                    p for p in sorted(current.iterdir()) if p.is_dir() and not p.is_symlink()
                ]
            except OSError:
                continue
            for entry in entries:
                if predicate(entry):
                    return entry
                next_frontier.append(entry)
        frontier = next_frontier
        if not frontier:
            break
    raise ExtensionInstallError("安装包目录结构不符合预期（缺少入口可执行文件）", 400)


def _install_archive_component(
    package_dir: Path,
    work_dir: Path,
    spec: dict,
    *,
    job: _JobContext,
    progress: _ProgressWindow,
    env: dict,
    partial_dir: Path | None = None,
) -> None:
    from . import extension_installer as installer

    url = spec["url"]
    archive_path = work_dir / f"{spec['name']}{_normalize_suffix(url)}"
    _download_artifact(
        url,
        archive_path,
        job=job,
        progress=progress,
        label=f"下载 {spec['label']}",
        expected_sha256=spec.get("sha256"),
        expected_sha512=spec.get("sha512"),
        expected_size=spec.get("size"),
        env=env,
        partial_dir=partial_dir,
    )
    progress.update(0.55, phase="extract", message=f"正在解压 {spec['label']}…")
    extract_dir = work_dir / f"extract-{spec['name']}"
    try:
        def _extract_progress(done: int, total: int) -> None:
            if total > 0:
                progress.update(
                    0.55 + min(done / total, 1.0) * 0.4,
                    phase="extract",
                    message=f"正在解压 {spec['label']}（{done}/{total}）…",
                )

        installer._safe_extract(
            archive_path,
            extract_dir,
            env=env,
            progress_cb=_extract_progress,
        )
    except ExtensionInstallError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExtensionInstallError(f"解压 {spec['label']} 失败：{str(exc)[:200]}", 400)
    root = _find_extract_root(extract_dir, spec["root_check"])
    target = package_dir / spec["dest"]
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise ExtensionInstallError(f"组件目标已存在：{spec['dest']}", 500)
    os.replace(root, target)
    if not spec["check"](target):
        raise ExtensionInstallError(
            f"{spec['label']} 解压后缺少入口文件（{spec['dest']}）", 400
        )
    progress.update(0.95, phase="extract", message=f"{spec['label']} 已就绪")


def _run_command(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict | None = None,
    timeout: float = 1800.0,
) -> subprocess.CompletedProcess:
    """执行子进程（模块级便于测试替换）；返回 CompletedProcess 不主动抛错。"""
    return subprocess.run(
        [str(item) for item in args],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


# 公开别名：测试/调用方 monkeypatch 这个函数
run_command = _run_command


def _command_tail(result: subprocess.CompletedProcess, limit: int = 600) -> str:
    text = "\n".join(
        part for part in (getattr(result, "stderr", ""), getattr(result, "stdout", "")) if part
    ).strip()
    if len(text) > limit:
        text = text[-limit:]
    return text.replace("\r", "\n")


def _kill_process_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        else:
            proc.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _run_command_cancellable(
    args: list[str],
    *,
    cwd: Path | None,
    env: dict | None,
    timeout: float,
    job: _JobContext,
) -> subprocess.CompletedProcess:
    """真实子进程执行（支持取消/超时杀进程树；输出经临时文件避免管道被孙进程占住）。"""
    argv = [str(item) for item in args]
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
            )
        except OSError as exc:
            raise ExtensionInstallError(f"启动子进程失败：{str(exc)[:200]}", 500)
        deadline = time.monotonic() + max(1.0, float(timeout))
        timed_out = False
        try:
            while proc.poll() is None:
                if job.cancel_requested:
                    _kill_process_tree(proc)
                    raise ExtensionInstallCancelled()
                if time.monotonic() >= deadline:
                    timed_out = True
                    _kill_process_tree(proc)
                    break
                time.sleep(0.25)
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        finally:
            if proc.poll() is None:
                _kill_process_tree(proc)
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace")
        stderr = err_f.read().decode("utf-8", errors="replace")
    if timed_out:
        raise ExtensionInstallError(f"子进程执行超时（{int(timeout)}s）", 500)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def _check_command(
    args: list[str],
    *,
    label: str,
    cwd: Path | None = None,
    env: dict | None = None,
    timeout: float = 1800.0,
    job: _JobContext | None = None,
    progress: _ProgressWindow | None = None,
    frac: float | None = None,
) -> subprocess.CompletedProcess:
    if job is not None:
        job.raise_if_cancelled()
        job.update(phase="pip", message=label)
    if progress is not None and frac is not None:
        progress.update(frac, phase="pip", message=label)
    try:
        if job is not None and run_command is _run_command:
            result = _run_command_cancellable(
                args, cwd=cwd, env=env, timeout=timeout, job=job
            )
        else:
            result = run_command(args, cwd=cwd, env=env, timeout=timeout)
    except ExtensionInstallCancelled:
        raise
    except ExtensionInstallError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExtensionInstallError(f"{label}失败：{str(exc)[:200]}", 500)
    if job is not None:
        job.raise_if_cancelled()
    if getattr(result, "returncode", 1) != 0:
        tail = _command_tail(result)
        raise ExtensionInstallError(
            f"{label}失败（退出码 {result.returncode}）" + (f"：{tail}" if tail else ""),
            500,
        )
    return result


def _find_python_executable(runtime_dir: Path) -> Path | None:
    candidates = (
        ("python", "python.exe"),
        ("python", "Scripts", "python.exe"),
        ("python", "bin", "python"),
        ("python", "bin", "python3"),
        ("bin", "python"),
        ("python.exe",),
    )
    for parts in candidates:
        candidate = runtime_dir.joinpath(*parts)
        if candidate.is_file():
            return candidate
    return None


def _python_rel_from_package(package_dir: Path) -> str | None:
    runtime = package_dir / "runtime"
    exe = _find_python_executable(runtime)
    if exe is None:
        return None
    try:
        return exe.relative_to(package_dir).as_posix()
    except ValueError:
        return None


def _provision_runtime_component(
    package_dir: Path,
    work_dir: Path,
    spec: dict,
    *,
    job: _JobContext,
    progress: _ProgressWindow,
    env: dict,
    index_url: str,
    paddle_index_url: str = "",
    partial_dir: Path | None = None,
) -> str:
    """下载独立 Python + pip 安装依赖到 package_dir/runtime；返回相对 Python 路径。

    spec 描述依赖组合（OCR：PaddlePaddle + OCR 依赖；本地模型：PyTorch CPU +
    sentence-transformers），下载/解压/取消/续传逻辑共用。
    """
    from . import extension_installer as installer

    url = spec["url"]
    bootstrap_url = (
        str(spec.get("bootstrap_index_url") or "").strip()
        or str(paddle_index_url or "").strip()
    )
    bootstrap_requirement = str(spec.get("bootstrap_requirement") or PADDLE_REQUIREMENT)
    bootstrap_label = str(spec.get("bootstrap_label") or "安装 PaddlePaddle")
    requirements = list(spec.get("requirements") or OCR_REQUIREMENTS)
    requirements_filename = str(
        spec.get("requirements_filename") or OCR_REQUIREMENTS_FILENAME
    )
    download_label = str(spec.get("download_label") or "下载独立 Python 运行时")
    extract_message = str(spec.get("extract_message") or "正在解压独立 Python 运行时…")
    requirements_label = str(spec.get("requirements_label") or "安装 OCR Python 依赖")
    missing_python_error = str(
        spec.get("missing_python_error") or "安装后未找到 OCR Python 解释器"
    )

    archive_path = work_dir / f"python{_normalize_suffix(url)}"
    _download_artifact(
        url,
        archive_path,
        job=job,
        progress=progress,
        label=download_label,
        expected_sha256=spec.get("sha256"),
        expected_size=spec.get("size"),
        env=env,
        partial_dir=partial_dir,
    )
    progress.update(0.38, phase="extract", message=extract_message)
    extract_dir = work_dir / "extract-python"
    try:
        def _extract_progress(done: int, total: int) -> None:
            job.raise_if_cancelled()
            if total > 0:
                progress.update(
                    0.38 + min(done / total, 1.0) * 0.12,
                    phase="extract",
                    message=f"正在解压 Python 运行时（{done}/{total}）…",
                )

        installer._safe_extract(
            archive_path, extract_dir, env=env, progress_cb=_extract_progress
        )
    except ExtensionInstallCancelled:
        raise
    except ExtensionInstallError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExtensionInstallError(f"解压 Python 运行时失败：{str(exc)[:200]}", 400)
    job.raise_if_cancelled()
    root = _find_extract_root(
        extract_dir,
        lambda p: any(
            (p / name).is_file() for name in ("python.exe", "bin/python", "python")
        ),
        max_depth=3,
    )
    runtime_dir = package_dir / "runtime"
    runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    target_python_dir = runtime_dir / "python"
    if target_python_dir.exists():
        raise ExtensionInstallError("Python 运行时目标目录已存在", 500)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    os.replace(root, target_python_dir)
    python_exe = _find_python_executable(runtime_dir)
    if python_exe is None:
        raise ExtensionInstallError("解压后的 Python 运行时缺少可执行文件", 500)

    requirements_path = package_dir / requirements_filename
    requirements_path.write_text(
        "\n".join(requirements) + "\n", encoding="utf-8", newline="\n"
    )
    child_env = os.environ.copy()
    child_env.update(
        {
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
        }
    )
    py = str(python_exe)

    progress.update(0.52, phase="pip", message="正在检查 Python pip…")
    job.raise_if_cancelled()
    probe = run_command([py, "-m", "pip", "--version"], cwd=runtime_dir, env=child_env, timeout=120)
    if getattr(probe, "returncode", 1) != 0:
        ensure = run_command(
            [py, "-m", "ensurepip", "--upgrade"], cwd=runtime_dir, env=child_env, timeout=300
        )
        if getattr(ensure, "returncode", 1) == 0:
            probe = run_command(
                [py, "-m", "pip", "--version"], cwd=runtime_dir, env=child_env, timeout=120
            )
    if getattr(probe, "returncode", 1) != 0:
        get_pip_url = _env_str(env, "ZHIWEN_PROVISION_GET_PIP_URL", GET_PIP_URL)
        get_pip_path = work_dir / "get-pip.py"
        _download_artifact(
            get_pip_url,
            get_pip_path,
            job=job,
            progress=progress,
            label="下载 get-pip.py",
            expected_sha256=_env_str(env, "ZHIWEN_PROVISION_GET_PIP_SHA256") or None,
            env=env,
            partial_dir=partial_dir,
        )
        _check_command(
            [py, str(get_pip_path), "--no-warn-script-location"],
            label="安装 pip",
            cwd=runtime_dir,
            env=child_env,
            timeout=600,
            job=job,
            progress=progress,
            frac=0.55,
        )
        probe = run_command([py, "-m", "pip", "--version"], cwd=runtime_dir, env=child_env, timeout=120)
        if getattr(probe, "returncode", 1) != 0:
            tail = _command_tail(probe)
            raise ExtensionInstallError(
                "Python 运行时缺少 pip 且自动安装失败" + (f"：{tail}" if tail else ""), 500
            )

    progress.update(0.58, phase="pip", message=f"正在{bootstrap_label}…")
    _check_command(
        [
            py,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-warn-script-location",
            "--no-cache-dir",
            bootstrap_requirement,
            "--index-url",
            bootstrap_url,
            "--extra-index-url",
            index_url,
        ],
        label=bootstrap_label,
        cwd=package_dir,
        env=child_env,
        timeout=3600,
        job=job,
        progress=progress,
        frac=0.62,
    )
    progress.update(0.72, phase="pip", message=f"正在{requirements_label}…")
    _check_command(
        [
            py,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-warn-script-location",
            "--no-cache-dir",
            "-r",
            str(requirements_path),
            "--index-url",
            index_url,
        ],
        label=requirements_label,
        cwd=package_dir,
        env=child_env,
        timeout=3600,
        job=job,
        progress=progress,
        frac=0.78,
    )
    marker: dict = {
        "schema": 1,
        "fingerprint": spec["fingerprint"],
        "python_url": url,
        "python_sha256": spec.get("sha256"),
    }
    marker.update(spec.get("marker_extra") or {})
    if str(spec.get("runtime_kind") or "ocr") == "ocr":
        marker.setdefault("paddle", bootstrap_requirement)
        marker.setdefault("paddle_index_url", bootstrap_url)
    marker["requirements"] = requirements
    marker["index_url"] = index_url
    marker["installed_at"] = datetime.now(timezone.utc).isoformat()
    (runtime_dir / "pip-installed.json").write_text(
        json.dumps(marker, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    rel = _python_rel_from_package(package_dir)
    if not rel:
        raise ExtensionInstallError(missing_python_error, 500)
    return rel


# ---------------------------------------------------------------------- 模型下载


def _provision_models(
    package_dir: Path,
    work_dir: Path,
    model_specs: list[dict],
    *,
    job: _JobContext,
    progress_base: float,
    progress_span: float,
    env: dict,
    settings=None,
) -> None:
    del work_dir
    downloader = _load_model_downloader()
    models_root = package_dir / "models"
    models_root.mkdir(parents=True, exist_ok=True)
    source_order = (
        _cfg_str(
            env,
            settings,
            "ZHIWEN_PROVISION_MODEL_SOURCES",
            "provisioning_model_sources",
            MODEL_SOURCE_DEFAULT,
        )
        or MODEL_SOURCE_DEFAULT
    )
    sources = [item.strip() for item in source_order.split(",") if item.strip()]
    hf_endpoint = _cfg_str(
        env, settings, "HF_ENDPOINT", "provisioning_hf_endpoint", HF_ENDPOINT_DEFAULT
    )
    ms_endpoint = _cfg_str(
        env,
        settings,
        "MODELSCOPE_ENDPOINT",
        "provisioning_modelscope_endpoint",
        MODELSCOPE_ENDPOINT_DEFAULT,
    )
    timeout = float(_env_str(env, "ZHIWEN_PROVISION_MODEL_TIMEOUT_S", "60") or 60)
    total_specs = max(1, len(model_specs))
    for index, spec in enumerate(model_specs):
        base = progress_base + progress_span * (index / total_specs)
        span = progress_span / total_specs

        def _model_progress(event: dict, _base=base, _span=span, _spec=spec) -> None:
            if job.cancel_requested:
                raise ExtensionInstallCancelled()
            phase = str(event.get("phase") or "")
            if phase in ("start", "listing", "listed"):
                progress_val = _base + _span * 0.05
                msg = f"正在获取模型 {_spec['repo']}（{event.get('source', '')}）…"
                job.update(phase="models", message=msg, progress=round(min(0.97, progress_val), 4))
                return
            if phase in ("file", "file_done", "file_failed", "bytes"):
                file_index = int(event.get("index") or 0)
                total_files = max(1, int(event.get("total") or 1))
                if phase == "bytes":
                    total_bytes = max(1, int(event.get("bytes_total") or 1))
                    done_bytes = int(event.get("bytes_done") or 0)
                    within = min(done_bytes / total_bytes, 1.0)
                    msg = (
                        f"下载模型 {_spec['repo']} · {event.get('path', '')} "
                        f"（{done_bytes // (1024 * 1024)} MB）"
                    )
                    job.update(
                        phase="models",
                        message=msg,
                        bytes_done=done_bytes,
                        bytes_total=int(event.get("bytes_total") or 0) or None,
                    )
                else:
                    within = 0.0
                    msg = f"模型 {_spec['repo']} 文件 {file_index + 1}/{total_files}"
                    if phase == "file":
                        msg = f"下载模型 {_spec['repo']}（{file_index + 1}/{total_files}）…"
                    job.update(
                        phase="models",
                        message=msg,
                        bytes_done=0,
                        bytes_total=int(event.get("bytes_total") or 0) or None,
                    )
                frac = (file_index + within) / total_files
                job.update(progress=round(min(0.97, _base + _span * (0.05 + 0.9 * frac)), 4))
                return
            if phase == "failed":
                job.update(
                    phase="models",
                    message=f"模型 {_spec['repo']} 下载失败：{str(event.get('error') or '')[:120]}",
                )

        last_error = ""
        ok = False
        for src in sources:
            job.raise_if_cancelled()
            job.update(
                phase="models",
                message=f"正在从 {src} 获取模型 {spec['repo']}…",
                progress=round(min(0.97, base + span * 0.02), 4),
            )
            try:
                rc = downloader.sync_repo(
                    spec["repo_key"],
                    downloader.REPOS[spec["repo_key"]],
                    models_root,
                    src,
                    hf_endpoint,
                    ms_endpoint,
                    timeout,
                    False,
                    False,
                    False,
                    progress_cb=_model_progress,
                    verbose=False,
                )
            except ExtensionInstallCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                if job.cancel_requested:
                    raise ExtensionInstallCancelled() from exc
                rc = 1
                last_error = f"{src}: {str(exc)[:200]}"
            job.raise_if_cancelled()
            if rc == 0:
                ok = True
                break
            last_error = last_error or f"{src}: 下载失败（退出码 {rc}）"
        if not ok:
            raise ExtensionInstallError(
                f"下载模型 {spec['repo']} 失败（依次尝试 {', '.join(sources)}）：{last_error}",
                502,
            )
        manifest_path = package_dir / spec["dest"] / "download_manifest.json"
        if not manifest_path.is_file():
            raise ExtensionInstallError(
                f"模型 {spec['repo']} 下载后缺少校验清单（{spec['dest']}/download_manifest.json）",
                500,
            )
        job.update(
            progress=round(min(0.97, base + span), 4),
            phase="models",
            message=f"模型 {spec['repo']} 已就绪",
        )


# ---------------------------------------------------------------------- 组件复用/缓存


def _component_cache_dir(cache_root: Path, name: str, fingerprint: str) -> Path:
    return cache_root / name / fingerprint


def _disk_free_bytes(path: Path) -> int:
    """扩展目录所在卷剩余空间（路径不存在时向上找已存在父目录）。"""
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return int(shutil.disk_usage(probe).free)


def _format_gib(size: int) -> str:
    return f"{max(0, size) / (1024 ** 3):.1f} GB"


def _ensure_disk_space(
    root: Path, required_bytes: int, label: str, env: dict
) -> None:
    """安装前磁盘空间预检（可用 ZHIWEN_PROVISION_SKIP_DISK_CHECK=1 跳过）。"""
    if required_bytes <= 0:
        return
    if _env_str(env, "ZHIWEN_PROVISION_SKIP_DISK_CHECK", "").lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    try:
        free = _disk_free_bytes(root)
    except OSError as exc:
        logger.warning("磁盘空间预检读取失败（忽略）：%s", exc)
        return
    if free < required_bytes:
        raise ExtensionInstallError(
            f"磁盘空间不足：{label}预计需要约 {_format_gib(required_bytes)}，"
            f"扩展目录所在磁盘仅剩 {_format_gib(free)}；请清理空间后重试（已下载组件会复用）",
            507,
        )


def _existing_component_reusable(
    existing, existing_ext_dir: Path | None, spec: dict, check_fn
) -> bool:
    if existing_ext_dir is None or not getattr(existing, "valid", False):
        return False
    components = existing.meta.get("components") if isinstance(existing.meta, dict) else None
    if not isinstance(components, dict):
        return False
    record = components.get(spec["name"])
    if not isinstance(record, dict):
        return False
    if str(record.get("fingerprint") or "") != spec["fingerprint"]:
        return False
    if str(record.get("dest") or "") != spec["dest"]:
        return False
    path = existing_ext_dir / spec["dest"]
    try:
        return path.exists() and not path.is_symlink() and bool(check_fn(path))
    except OSError:
        return False


def _cached_component_reusable(cache_root: Path, spec: dict, check_fn) -> bool:
    entry = _component_cache_dir(cache_root, spec["name"], spec["fingerprint"])
    try:
        return entry.exists() and not entry.is_symlink() and bool(check_fn(entry))
    except OSError:
        return False


def _issue_preflight_disk_check(
    ext_id: str,
    *,
    root: Path,
    cache_root: Path,
    existing,
    existing_ext_dir: Path | None,
    include_models: bool,
    only_models: bool,
    env: dict,
    pypi_url: str,
    paddle_url: str,
    torch_url: str = TORCH_INDEX_URL_DEFAULT,
    settings=None,
) -> None:
    """按尚未可复用/未缓存的组件估算并预检剩余空间。"""
    required = 0
    labels: list[str] = []
    existing_kind = "local"
    if only_models and existing.valid and existing.manifest:
        existing_kind = str(existing.manifest.get("kind") or "local")
    if ext_id == "knowledge_base":
        if not only_models:
            os_spec = _opensearch_component_spec(env, settings=settings)
            reusable = _existing_component_reusable(
                existing, existing_ext_dir, os_spec, os_spec["check"]
            ) or _cached_component_reusable(cache_root, os_spec, os_spec["check"])
            if not reusable:
                required += os_spec["size"] * OPENSEARCH_ARCHIVE_RATIO + DISK_MARGIN_BYTES
                labels.append(f"OpenSearch {OPENSEARCH_VERSION}")
        if include_models or only_models:
            runtime_spec = _local_model_runtime_component_spec(
                env,
                settings=settings,
                pypi_url=pypi_url,
                torch_index_url=torch_url,
            )
            runtime_reusable = _existing_component_reusable(
                existing, existing_ext_dir, runtime_spec, runtime_spec["check"]
            ) or _cached_component_reusable(cache_root, runtime_spec, runtime_spec["check"])
            if not runtime_reusable:
                required += (
                    int(runtime_spec.get("size") or 0) * OPENSEARCH_ARCHIVE_RATIO
                    + LOCAL_RUNTIME_DEPS_ESTIMATE_BYTES
                    + DISK_MARGIN_BYTES
                )
                labels.append("本地模型运行时（独立 Python + PyTorch CPU + sentence-transformers）")
            for model_spec in _model_component_specs(env):
                check_fn = lambda p: (p / "download_manifest.json").is_file()  # noqa: E731
                reusable = _existing_component_reusable(
                    existing, existing_ext_dir, model_spec, check_fn
                ) or _cached_component_reusable(cache_root, model_spec, check_fn)
                if not reusable:
                    required += int(model_spec.get("estimate_bytes") or 0)
                    labels.append(model_spec["repo"])
            if labels and any("BAAI/" in item for item in labels):
                required += DISK_MARGIN_BYTES
        label_text = "知识库扩展（" + "、".join(labels) + "）" if labels else ""
    else:
        runtime_spec = _runtime_component_spec(
            env, index_url=pypi_url, paddle_index_url=paddle_url, settings=settings
        )
        reusable = _existing_component_reusable(
            existing, existing_ext_dir, runtime_spec, runtime_spec["check"]
        ) or _cached_component_reusable(cache_root, runtime_spec, runtime_spec["check"])
        if not reusable:
            required = max(
                runtime_spec["size"] * OPENSEARCH_ARCHIVE_RATIO,
                64 * 1024 ** 2,
            ) + OCR_DEPS_ESTIMATE_BYTES + DISK_MARGIN_BYTES
            label_text = "OCR 扩展（独立 Python 与依赖）"
        else:
            label_text = ""
    if required > 0:
        _ensure_disk_space(root, required, label_text or f"扩展 {ext_id} ", env)


def _store_in_cache(cache_root: Path, component_path: Path, name: str, fingerprint: str) -> None:
    try:
        if component_path.is_file():
            src = component_path
        elif component_path.is_dir():
            src = component_path
        else:
            return
        entry = _component_cache_dir(cache_root, name, fingerprint)
        if entry.exists():
            return
        entry.parent.mkdir(parents=True, exist_ok=True)
        temp = entry.parent / f".tmp-{uuid.uuid4().hex}"
        try:
            _link_or_copy_tree(src, temp)
            if entry.exists():
                shutil.rmtree(entry, ignore_errors=True)
            os.replace(temp, entry)
        except Exception:
            shutil.rmtree(temp, ignore_errors=True)
            raise
    except Exception as exc:  # noqa: BLE001 - 缓存失败不影响已完成的组件
        logger.warning("写入组件缓存失败（%s/%s）：%s", name, fingerprint[:12], exc)


def _try_reuse_component(
    existing_path: Path | None,
    cache_entry: Path | None,
    dest: Path,
    check_fn,
) -> str | None:
    """尝试从现有扩展目录或组件缓存硬链接复用；成功返回来源标记。"""
    for label, source in (("existing", existing_path), ("cache", cache_entry)):
        if source is None:
            continue
        try:
            if not source.exists() or source.is_symlink():
                continue
            if not check_fn(source):
                continue
            if dest.exists():
                continue
            _link_or_copy_tree(source, dest)
            return label
        except Exception as exc:  # noqa: BLE001 - 复用失败转重新下载
            logger.warning("复用组件失败（%s -> %s）：%s", source, dest, exc)
            if dest.exists():
                try:
                    if dest.is_dir():
                        shutil.rmtree(dest, ignore_errors=True)
                    else:
                        dest.unlink(missing_ok=True)
                except OSError:
                    pass
    return None


def _write_install_meta(
    package_dir: Path,
    *,
    ext_id: str,
    manifest: dict,
    meta_extra: dict,
) -> None:
    payload = {
        "schema": 1,
        "id": ext_id,
        "version": manifest["version"],
        "source": "official",
        "installed_at": datetime.now(timezone.utc).isoformat(),
    }
    payload.update(meta_extra)
    (package_dir / INSTALL_META_FILENAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


# ---------------------------------------------------------------------- 配方组件定义


def _opensearch_component_spec(env: dict, settings=None) -> dict:
    url = _cfg_str(
        env,
        settings,
        "ZHIWEN_PROVISION_OPENSEARCH_URL",
        "provisioning_opensearch_url",
        OPENSEARCH_URL,
    )
    sha512 = _env_str(env, "ZHIWEN_PROVISION_OPENSEARCH_SHA512", OPENSEARCH_SHA512)
    size = _env_size(env, "ZHIWEN_PROVISION_OPENSEARCH_SIZE", OPENSEARCH_SIZE)
    launcher_name = "opensearch.bat" if os.name == "nt" else "opensearch"

    def _check(root: Path) -> bool:
        return (root / "bin" / launcher_name).is_file()

    fingerprint = _fingerprint(
        {
            "kind": "archive",
            "name": "opensearch",
            "version": OPENSEARCH_VERSION,
            "url": url,
            "sha512": sha512.lower(),
            "dest": "opensearch",
        }
    )
    return {
        "name": "opensearch",
        "kind": "archive",
        "label": f"OpenSearch {OPENSEARCH_VERSION}",
        "version": OPENSEARCH_VERSION,
        "url": url,
        "sha512": sha512,
        "size": size,
        "dest": "opensearch",
        "check": _check,
        "root_check": _check,
        "fingerprint": fingerprint,
    }


def _model_component_specs(env: dict) -> list[dict]:
    del env
    specs = [
        {
            "name": "embedding",
            "kind": "model",
            "repo_key": EMBEDDING_REPO_KEY,
            "repo": "BAAI/bge-base-zh-v1.5",
            "version": "BAAI/bge-base-zh-v1.5",
            "dest": EMBEDDING_DEST,
            "estimate_bytes": MODEL_ESTIMATE_BYTES[EMBEDDING_REPO_KEY],
        },
        {
            "name": "reranker",
            "kind": "model",
            "repo_key": RERANKER_REPO_KEY,
            "repo": "BAAI/bge-reranker-v2-m3",
            "version": "BAAI/bge-reranker-v2-m3",
            "dest": RERANKER_DEST,
            "estimate_bytes": MODEL_ESTIMATE_BYTES[RERANKER_REPO_KEY],
        },
    ]
    for spec in specs:
        spec["fingerprint"] = _fingerprint(
            {
                "kind": "model",
                "name": spec["name"],
                "repo": spec["repo"],
                "dest": spec["dest"],
            }
        )
    return specs


def _runtime_component_spec(
    env: dict, *, index_url: str, paddle_index_url: str, settings=None
) -> dict:
    url = _python_archive_url(env, settings)
    sha256 = _env_str(env, "ZHIWEN_PROVISION_PYTHON_SHA256", PYTHON_STANDALONE_SHA256)
    size = _env_size(env, "ZHIWEN_PROVISION_PYTHON_SIZE", PYTHON_STANDALONE_SIZE)
    fingerprint = _fingerprint(
        {
            "kind": "runtime",
            "name": "runtime",
            "python_url": url,
            "python_sha256": sha256.lower(),
            "python_version": PYTHON_STANDALONE_VERSION,
            "paddle": PADDLE_REQUIREMENT,
            "requirements": OCR_REQUIREMENTS,
            "index_url": index_url,
            "paddle_index_url": paddle_index_url,
            "dest": "runtime",
        }
    )

    def _check(root: Path) -> bool:
        if not (root / "pip-installed.json").is_file():
            return False
        return _find_python_executable(root) is not None

    return {
        "name": "runtime",
        "kind": "runtime",
        "runtime_kind": "ocr",
        "label": f"独立 Python {PYTHON_STANDALONE_VERSION} + OCR 依赖",
        "version": PYTHON_STANDALONE_VERSION,
        "url": url,
        "sha256": sha256,
        "size": size,
        "dest": "runtime",
        "fingerprint": fingerprint,
        "check": _check,
        "index_url": index_url,
        "paddle_index_url": paddle_index_url,
        "bootstrap_requirement": PADDLE_REQUIREMENT,
        "bootstrap_index_url": paddle_index_url,
        "bootstrap_label": "安装 PaddlePaddle",
        "requirements": OCR_REQUIREMENTS,
        "requirements_filename": OCR_REQUIREMENTS_FILENAME,
        "requirements_label": "安装 OCR Python 依赖",
        "download_label": "下载独立 Python 运行时",
        "extract_message": "正在解压独立 Python 运行时…",
        "missing_python_error": "安装后未找到 OCR Python 解释器",
        "marker_extra": {
            "paddle": PADDLE_REQUIREMENT,
            "paddle_index_url": paddle_index_url,
        },
    }


def _local_model_runtime_component_spec(
    env: dict,
    *,
    settings=None,
    pypi_url: str,
    torch_index_url: str,
) -> dict:
    url = _python_archive_url(env, settings)
    sha256 = _env_str(env, "ZHIWEN_PROVISION_PYTHON_SHA256", PYTHON_STANDALONE_SHA256)
    size = _env_size(env, "ZHIWEN_PROVISION_PYTHON_SIZE", PYTHON_STANDALONE_SIZE)
    torch_requirement = _env_str(
        env, "ZHIWEN_PROVISION_TORCH_REQUIREMENT", TORCH_REQUIREMENT_DEFAULT
    )
    fingerprint = _fingerprint(
        {
            "kind": "local_model_runtime",
            "name": "runtime",
            "python_url": url,
            "python_sha256": sha256.lower(),
            "python_version": PYTHON_STANDALONE_VERSION,
            "torch": torch_requirement,
            "torch_index_url": torch_index_url,
            "requirements": LOCAL_MODEL_REQUIREMENTS,
            "index_url": pypi_url,
            "dest": "runtime",
        }
    )

    def _check(root: Path) -> bool:
        if not (root / "pip-installed.json").is_file():
            return False
        return _find_python_executable(root) is not None

    return {
        "name": "runtime",
        "kind": "runtime",
        "runtime_kind": "local_models",
        "label": f"独立 Python {PYTHON_STANDALONE_VERSION} + {torch_requirement} CPU + sentence-transformers",
        "version": f"{PYTHON_STANDALONE_VERSION} / {torch_requirement}",
        "url": url,
        "sha256": sha256,
        "size": size,
        "dest": "runtime",
        "fingerprint": fingerprint,
        "check": _check,
        "index_url": pypi_url,
        "paddle_index_url": torch_index_url,
        "bootstrap_requirement": torch_requirement,
        "bootstrap_index_url": torch_index_url,
        "bootstrap_label": "安装 PyTorch CPU",
        "requirements": LOCAL_MODEL_REQUIREMENTS,
        "requirements_filename": LOCAL_MODEL_REQUIREMENTS_FILENAME,
        "requirements_label": "安装本地模型 Python 依赖",
        "download_label": "下载独立 Python 运行时（本地模型）",
        "extract_message": "正在解压独立 Python 运行时…",
        "missing_python_error": "安装后未找到本地模型运行时 Python 解释器",
        "marker_extra": {
            "torch": torch_requirement,
            "torch_index_url": torch_index_url,
        },
    }


# ---------------------------------------------------------------------- 主流程


def _default_index_urls(
    env: dict,
    index_url: str | None,
    paddle_index_url: str | None,
    settings=None,
    torch_index_url: str | None = None,
) -> tuple[str, str, str]:
    pypi = (
        str(index_url or "").strip()
        or _cfg_str(
            env,
            settings,
            "ZHIWEN_PROVISION_PIP_INDEX_URL",
            "provisioning_pip_index_url",
            PIP_INDEX_URL_DEFAULT,
        )
    )
    paddle = (
        str(paddle_index_url or "").strip()
        or _cfg_str(
            env,
            settings,
            "ZHIWEN_PROVISION_PADDLE_INDEX_URL",
            "provisioning_paddle_index_url",
            PADDLE_INDEX_URL_DEFAULT,
        )
    )
    torch_url = (
        str(torch_index_url or "").strip()
        or _cfg_str(
            env,
            settings,
            "ZHIWEN_PROVISION_TORCH_INDEX_URL",
            "provisioning_torch_index_url",
            TORCH_INDEX_URL_DEFAULT,
        )
    )
    return pypi, paddle, torch_url


def provision_extension(
    ext_id: str,
    *,
    upgrade: bool = False,
    include_models: bool = True,
    only_models: bool = False,
    index_url: str | None = None,
    paddle_index_url: str | None = None,
    paddle_model_source: str | None = None,
    torch_index_url: str | None = None,
    env: dict | None = None,
    settings=None,
) -> dict:
    """按内置官方源配方安装 / 升级扩展（或仅补下知识库本地模型）。"""
    if ext_id not in ("knowledge_base", "ocr"):
        raise ExtensionInstallError(f"未知扩展 id：{ext_id}", 404)
    if only_models and ext_id != "knowledge_base":
        raise ExtensionInstallError("只有知识库扩展支持单独下载本地模型", 400)
    env_eff = _env_or_os(env)
    action = "upgrade" if upgrade else ("models" if only_models else "install")
    with _JobContext(ext_id, action) as job:
        try:
            return _run_provision(
                ext_id,
                job=job,
                upgrade=upgrade,
                include_models=include_models,
                only_models=only_models,
                index_url=index_url,
                paddle_index_url=paddle_index_url,
                paddle_model_source=paddle_model_source,
                torch_index_url=torch_index_url,
                env=env_eff,
                settings=settings,
            )
        except ExtensionInstallCancelled:
            job.mark_cancelled()
            raise
        except ExtensionInstallError as exc:
            if job.cancel_requested:
                job.mark_cancelled()
                raise ExtensionInstallCancelled() from exc
            job.fail(exc.detail)
            raise
        except Exception as exc:  # noqa: BLE001
            if job.cancel_requested:
                job.mark_cancelled()
                raise ExtensionInstallCancelled() from exc
            logger.exception("官方源%s扩展 %s 失败", "升级" if upgrade else "安装", ext_id)
            detail = f"官方源安装失败：{str(exc)[:200]}"
            job.fail(detail)
            raise ExtensionInstallError(detail, 500)


def _run_provision(
    ext_id: str,
    *,
    job: _JobContext,
    upgrade: bool,
    include_models: bool,
    only_models: bool,
    index_url: str | None,
    paddle_index_url: str | None,
    paddle_model_source: str | None,
    env: dict,
    settings=None,
    torch_index_url: str | None = None,
) -> dict:
    from . import extension_installer as installer

    recipe_ver = recipe_version(ext_id)
    root = extensions_dir(env=env, settings=settings)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExtensionInstallError(f"无法创建扩展目录：{exc}", 500)
    try:
        installer.cleanup_stale_artifacts(env=env, settings=settings, ext_id=ext_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理扩展 %s 残留失败：%s", ext_id, exc)

    existing = read_manifest_state(ext_id, env=env, settings=settings)
    existing_components = (
        dict(existing.meta.get("components") or {})
        if isinstance(existing.meta.get("components"), dict)
        else {}
    )
    old_version: str | None = None

    if only_models:
        if not existing.exists or not existing.valid:
            raise ExtensionInstallError(
                f"知识库扩展未安装或清单无效：{existing.error or '未安装'}；请先安装知识库扩展", 404
            )
        old_version = existing.manifest["version"]
        include_models = True
    elif upgrade:
        if not existing.exists:
            raise ExtensionInstallError(f"扩展 {ext_id} 未安装，无法升级", 404)
        if not existing.valid:
            raise ExtensionInstallError(
                f"已安装扩展清单无效（{existing.error or 'unknown'}），请先卸载后重新安装", 400
            )
        old_version = existing.manifest["version"]
        try:
            cmp = compare_versions(recipe_ver, old_version)
        except ManifestError as exc:
            raise ExtensionInstallError(f"版本比较失败：{exc}", 400)
        if cmp == 0:
            raise ExtensionInstallError(f"已是版本 {old_version}，无需升级", 409)
        if cmp < 0:
            raise ExtensionInstallError(
                f"配方版本 {recipe_ver} 低于已安装版本 {old_version}，拒绝降级", 409
            )
    else:
        if existing.valid:
            raise ExtensionInstallError(
                f"扩展 {ext_id} 已安装（版本 {existing.manifest['version']}）；如需更新请使用升级或先卸载",
                409,
            )
        if existing.exists and existing.error and "符号链接" in existing.error:
            raise ExtensionInstallError(existing.error, 400)

    staging_root = root / f".staging-{ext_id}-{uuid.uuid4().hex}"
    package_dir = staging_root / "package"
    work_dir = staging_root / "work"
    cache_root = root / f".cache-{ext_id}"
    existing_ext_dir = root / ext_id if existing.exists else None
    pypi_url, paddle_url, torch_url = _default_index_urls(
        env, index_url, paddle_index_url, settings=settings, torch_index_url=torch_index_url
    )
    _issue_preflight_disk_check(
        ext_id,
        root=root,
        cache_root=cache_root,
        existing=existing,
        existing_ext_dir=existing_ext_dir,
        include_models=include_models,
        only_models=only_models,
        env=env,
        pypi_url=pypi_url,
        paddle_url=paddle_url,
        torch_url=torch_url,
        settings=settings,
    )
    try:
        package_dir.mkdir(parents=True, exist_ok=False)
        work_dir.mkdir(parents=True, exist_ok=False)
        job.update(phase="prepare", progress=0.02, message="准备官方源安装配方…")
        components_meta: dict = {}
        now_iso = datetime.now(timezone.utc).isoformat()

        # 复用检查：现有扩展目录 / 失败重试缓存
        def _reuse(
            name: str,
            fingerprint: str,
            dest_rel: str,
            check_fn,
            *,
            allow_existing: bool = True,
            allow_cache: bool = True,
        ) -> str | None:
            dest_path = package_dir / dest_rel
            existing_path: Path | None = None
            if allow_existing and existing_ext_dir is not None:
                record = existing_components.get(name)
                if (
                    isinstance(record, dict)
                    and str(record.get("fingerprint") or "") == fingerprint
                    and str(record.get("dest") or "") == dest_rel
                ):
                    existing_path = existing_ext_dir / dest_rel
                elif only_models and check_fn(existing_ext_dir / dest_rel):
                    # 从本地归档/旧版目录安装的扩展没有组件元数据：
                    # 仅补下模型时直接复用现有同目录组件，避免无谓重下 OpenSearch
                    existing_path = existing_ext_dir / dest_rel
            cache_entry = (
                _component_cache_dir(cache_root, name, fingerprint) if allow_cache else None
            )
            return _try_reuse_component(existing_path, cache_entry, dest_path, check_fn)

        def _record_component(name: str, spec: dict, reused_from: str | None) -> None:
            item = {
                "fingerprint": spec["fingerprint"],
                "version": spec.get("version") or "",
                "dest": spec["dest"],
                "installed_at": now_iso,
            }
            if spec.get("sha512"):
                item["sha512"] = str(spec["sha512"]).lower()
            if spec.get("sha256"):
                item["sha256"] = str(spec["sha256"]).lower()
            if spec.get("repo"):
                item["repo"] = spec["repo"]
            if reused_from:
                item["reused_from"] = reused_from
            components_meta[name] = item

        if ext_id == "knowledge_base":
            os_spec = _opensearch_component_spec(env, settings=settings)
            model_specs = _model_component_specs(env) if include_models else []
            runtime_spec = (
                _local_model_runtime_component_spec(
                    env, settings=settings, pypi_url=pypi_url, torch_index_url=torch_url
                )
                if model_specs
                else None
            )
            existing_kind = (
                str(existing.manifest.get("kind") or "local")
                if only_models and existing.valid and existing.manifest
                else "local"
            )
            skip_opensearch = only_models and existing_kind == "external"
            # 权重：OpenSearch 0.6，运行时 0.2，模型合计 0.4（按组件均分）
            weights: list[tuple[str, float]] = []
            if not skip_opensearch:
                weights.append(("opensearch", 0.6 if model_specs else 0.9))
            if model_specs:
                weights.append(("runtime", 0.2))
                for model_spec in model_specs:
                    weights.append((model_spec["name"], 0.4 / len(model_specs)))
            cursor = 0.03
            weight_map = {name: w for name, w in weights}
            total_weight = sum(w for _, w in weights) or 1.0
            partial_dir = cache_root / "downloads"
            runtime_python_rel: str | None = None

            for step_name in [w[0] for w in weights]:
                span = 0.88 * (weight_map[step_name] / total_weight)
                progress = _ProgressWindow(job, cursor, span)
                job.raise_if_cancelled()
                if step_name == "opensearch":
                    reused = _reuse(
                        os_spec["name"],
                        os_spec["fingerprint"],
                        os_spec["dest"],
                        os_spec["check"],
                    )
                    if reused:
                        job.update(
                            phase="reuse",
                            progress=round(progress.base + progress.span * 0.9, 4),
                            message=f"复用已有 {os_spec['label']}",
                        )
                    else:
                        _install_archive_component(
                            package_dir,
                            work_dir,
                            os_spec,
                            job=job,
                            progress=progress,
                            env=env,
                            partial_dir=partial_dir,
                        )
                        _store_in_cache(
                            cache_root,
                            package_dir / os_spec["dest"],
                            os_spec["name"],
                            os_spec["fingerprint"],
                        )
                    _record_component(os_spec["name"], os_spec, reused)
                elif step_name == "runtime":
                    assert runtime_spec is not None
                    reused = _reuse(
                        runtime_spec["name"],
                        runtime_spec["fingerprint"],
                        runtime_spec["dest"],
                        runtime_spec["check"],
                    )
                    if reused:
                        job.update(
                            phase="reuse",
                            progress=round(progress.base + progress.span * 0.9, 4),
                            message="复用已有本地模型运行时（独立 Python + PyTorch CPU）",
                        )
                    else:
                        _provision_runtime_component(
                            package_dir,
                            work_dir,
                            runtime_spec,
                            job=job,
                            progress=progress,
                            env=env,
                            index_url=pypi_url,
                            paddle_index_url=torch_url,
                            partial_dir=partial_dir,
                        )
                        _store_in_cache(
                            cache_root,
                            package_dir / runtime_spec["dest"],
                            runtime_spec["name"],
                            runtime_spec["fingerprint"],
                        )
                    _record_component("runtime", runtime_spec, reused)
                else:
                    model_spec = next(m for m in model_specs if m["name"] == step_name)
                    reused = _reuse(
                        model_spec["name"],
                        model_spec["fingerprint"],
                        model_spec["dest"],
                        lambda p: (p / "download_manifest.json").is_file(),
                    )
                    if reused:
                        job.update(
                            phase="reuse",
                            progress=round(progress.base + progress.span * 0.9, 4),
                            message=f"复用已有模型 {model_spec['repo']}",
                        )
                    else:
                        _provision_models(
                            package_dir,
                            work_dir,
                            [model_spec],
                            job=job,
                            progress_base=progress.base,
                            progress_span=progress.span * 0.95,
                            env=env,
                            settings=settings,
                        )
                        _store_in_cache(
                            cache_root,
                            package_dir / model_spec["dest"],
                            model_spec["name"],
                            model_spec["fingerprint"],
                        )
                    _record_component(model_spec["name"], model_spec, reused)
                cursor += span

            if model_specs:
                runtime_python_rel = _python_rel_from_package(package_dir)
                if not runtime_python_rel:
                    raise ExtensionInstallError("本地模型运行时缺少 Python 解释器", 500)
                worker_source = find_local_model_worker_source()
                shutil.copy2(worker_source, package_dir / LOCAL_MODEL_WORKER_FILENAME)
                worker_sha256 = hashlib.sha256(
                    (package_dir / LOCAL_MODEL_WORKER_FILENAME).read_bytes()
                ).hexdigest()
                components_meta["worker"] = {
                    "fingerprint": worker_sha256,
                    "sha256": worker_sha256,
                    "version": recipe_ver,
                    "dest": LOCAL_MODEL_WORKER_FILENAME,
                    "installed_at": now_iso,
                }

            if only_models:
                base_config = dict(existing.manifest.get("config") or {})
                if existing_kind != "external":
                    base_config.setdefault("opensearch_home", "opensearch")
                base_config["embedding_model_dir"] = EMBEDDING_DEST
                base_config["reranker_cache_dir"] = RERANKER_DEST
                if runtime_python_rel:
                    base_config["local_model_runtime_python"] = runtime_python_rel
                    base_config["local_model_runtime_script"] = LOCAL_MODEL_WORKER_FILENAME
                manifest = {
                    "schema": 1,
                    "id": ext_id,
                    "name": existing.manifest.get("name") or "知识库扩展",
                    "description": existing.manifest.get("description") or "",
                    "version": existing.manifest["version"],
                    "kind": existing_kind,
                    "config": base_config,
                    "health": existing.manifest.get("health")
                    or {"type": "http", "url": "http://127.0.0.1:9200/_cluster/health"},
                }
            else:
                config = {"opensearch_home": "opensearch"}
                if model_specs:
                    config["embedding_model_dir"] = EMBEDDING_DEST
                    config["reranker_cache_dir"] = RERANKER_DEST
                    if runtime_python_rel:
                        config["local_model_runtime_python"] = runtime_python_rel
                        config["local_model_runtime_script"] = LOCAL_MODEL_WORKER_FILENAME
                manifest = {
                    "schema": 1,
                    "id": ext_id,
                    "name": "知识库扩展",
                    "description": "OpenSearch 检索服务与本地 BGE 模型（官方源安装）",
                    "version": recipe_ver,
                    "kind": "local",
                    "config": config,
                    "health": {"type": "http", "url": "http://127.0.0.1:9200/_cluster/health"},
                }
        else:
            runtime_spec = _runtime_component_spec(
                env, index_url=pypi_url, paddle_index_url=paddle_url, settings=settings
            )
            model_source = (
                str(paddle_model_source or "").strip()
                or _cfg_str(
                    env,
                    settings,
                    "ZHIWEN_PROVISION_PADDLE_MODEL_SOURCE",
                    "provisioning_paddle_model_source",
                    PADDLE_MODEL_SOURCE_DEFAULT,
                )
            )
            partial_dir = cache_root / "downloads"
            # 组件 1：runtime（Python + pip 依赖）
            runtime_progress = _ProgressWindow(job, 0.03, 0.78)
            reused = _reuse(
                runtime_spec["name"],
                runtime_spec["fingerprint"],
                runtime_spec["dest"],
                runtime_spec["check"],
            )
            if reused:
                job.update(
                    phase="reuse",
                    progress=round(runtime_progress.base + runtime_progress.span * 0.9, 4),
                    message="复用已有 OCR Python 运行时与依赖",
                )
                python_rel = _python_rel_from_package(package_dir)
                if not python_rel:
                    raise ExtensionInstallError("复用运行时后未找到 Python 解释器", 500)
            else:
                python_rel = _provision_runtime_component(
                    package_dir,
                    work_dir,
                    runtime_spec,
                    job=job,
                    progress=runtime_progress,
                    env=env,
                    index_url=pypi_url,
                    paddle_index_url=paddle_url,
                    partial_dir=partial_dir,
                )
                _store_in_cache(
                    cache_root,
                    package_dir / runtime_spec["dest"],
                    runtime_spec["name"],
                    runtime_spec["fingerprint"],
                )
            _record_component("runtime", runtime_spec, reused)

            # 组件 2：PaddleX 模型缓存目录（保留升级前已下载的模型）
            cache_dest = "cache"
            cache_path = package_dir / cache_dest
            cache_reused = None
            existing_cache = (
                existing_ext_dir / cache_dest
                if existing_ext_dir is not None and (existing_ext_dir / cache_dest).is_dir()
                else None
            )
            if existing_cache is not None:
                try:
                    _link_or_copy_tree(existing_cache, cache_path)
                    cache_reused = "existing"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("复用 OCR 模型缓存失败：%s", exc)
                    if cache_path.exists():
                        shutil.rmtree(cache_path, ignore_errors=True)
            if not cache_path.exists():
                cache_path.mkdir(parents=True, exist_ok=True)
            components_meta["model_cache"] = {
                "fingerprint": "cache-v1",
                "version": "cache-v1",
                "dest": cache_dest,
                "installed_at": now_iso,
                **({"reused_from": cache_reused} if cache_reused else {}),
            }

            # 组件 3：OCR Worker 脚本（小文件每次复制最新）
            worker_source = find_worker_script_source()
            shutil.copy2(worker_source, package_dir / "paddle_ocr_worker.py")
            worker_sha256 = hashlib.sha256(
                (package_dir / "paddle_ocr_worker.py").read_bytes()
            ).hexdigest()
            components_meta["worker"] = {
                "fingerprint": worker_sha256,
                "sha256": worker_sha256,
                "version": recipe_ver,
                "dest": "paddle_ocr_worker.py",
                "installed_at": now_iso,
            }
            job.update(
                phase="validate",
                progress=0.86,
                message="正在校验 OCR 扩展清单与入口…",
            )
            manifest = {
                "schema": 1,
                "id": ext_id,
                "name": "OCR 扫描件解析扩展",
                "description": "PP-StructureV3 OCR Worker（官方源安装独立 Python）",
                "version": recipe_ver,
                "kind": "local",
                "config": {
                    "ocr_worker_script": "paddle_ocr_worker.py",
                    "ocr_worker_python": python_rel,
                    "model_cache_dir": cache_dest,
                    "env": {"PADDLE_PDX_MODEL_SOURCE": model_source},
                },
                "health": {"type": "http", "url": "http://127.0.0.1:8090/health"},
            }

        # ---- 校验清单与入口 ----
        try:
            validated = validate_manifest(
                manifest, expected_id=ext_id, base_dir=package_dir
            )
        except ManifestError as exc:
            raise ExtensionInstallError(f"生成的扩展清单无效：{exc}", 500)
        (package_dir / MANIFEST_FILENAME).write_text(
            json.dumps(validated, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        entry_ok, entry_detail = manifest_entry_detail(ext_id, validated, package_dir)
        if not entry_ok:
            raise ExtensionInstallError(f"扩展入口校验失败：{entry_detail}", 400)

        meta_extra: dict = {"components": components_meta, "recipe": {"schema": RECIPE_SCHEMA}}
        if old_version and upgrade:
            meta_extra["upgrade_from"] = old_version
        if ext_id == "knowledge_base":
            meta_extra["include_models"] = bool(include_models)
        else:
            meta_extra["include_models"] = False
        _write_install_meta(
            package_dir,
            ext_id=ext_id,
            manifest=validated,
            meta_extra=meta_extra,
        )

        job.update(phase="swap", progress=0.93, message="正在写入扩展目录…")
        target = root / ext_id
        installer._swap_into_place(package_dir, target, root, ext_id)
        try:
            (root / f".uninstalled-{ext_id}").unlink(missing_ok=True)
        except OSError:
            logger.warning("清理扩展 %s 卸载标记失败", ext_id)

        event = "upgrade" if upgrade else "install"
        supervisor: dict = {"ok": True, "skipped": True, "reason": "not_supervised"}
        try:
            from .extension_supervisor import notify_extension_changed

            supervisor = notify_extension_changed(ext_id, event, settings=settings)
        except Exception as exc:  # noqa: BLE001
            logger.warning("官方源安装后服务联动失败：%s", exc)
            supervisor = {"ok": False, "action": "error", "detail": str(exc)[:200]}

        # 成功后清理组件缓存（下次升级可从扩展目录本身复用）
        try:
            if cache_root.is_dir() and not cache_root.is_symlink() and _is_within(cache_root, root):
                shutil.rmtree(cache_root, ignore_errors=True)
        except OSError:
            pass

        if only_models:
            action_label = "models"
        elif upgrade:
            action_label = "upgraded"
        else:
            action_label = "installed"
        job.succeed(
            message=f"扩展 {ext_id} 已"
            + ("更新" if upgrade else ("补齐本地模型" if only_models else "安装"))
            + f"（版本 {validated['version']}）"
        )
        return {
            "ok": True,
            "action": action_label,
            "extension_id": ext_id,
            "version": validated["version"],
            "previous_version": old_version,
            "components": components_meta,
            "include_models": bool(include_models),
            "job": job.snapshot(),
            "supervisor": supervisor,
        }
    finally:
        installer._rmtree_under(staging_root, root)


# ---------------------------------------------------------------------- 便利入口


def provision_knowledge_base_models(
    *,
    index_url: str | None = None,
    torch_index_url: str | None = None,
    env: dict | None = None,
    settings=None,
) -> dict:
    return provision_extension(
        "knowledge_base",
        only_models=True,
        include_models=True,
        index_url=index_url,
        torch_index_url=torch_index_url,
        env=env,
        settings=settings,
    )

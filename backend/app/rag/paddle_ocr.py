"""PP-StructureV3 Worker 客户端 + 页级缓存 + PDF 路由画像。

缓存键：文件指纹（大小+修改时间）+ 页码 + DPI + 管线版本。
缓存目录：{meta_dir}/ocr_cache/{版本}/{文件指纹}/p0001_d200.json + 图片块。
第二次重建索引时零 Worker 调用；修改文件后指纹变化自动重算。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from ..network import make_local_client
from ..runtime_config import effective_or, resolve_ocr_start_mode

logger = logging.getLogger(__name__)

CACHE_VERSION = "paddle-structure-v2-2026-11-18"
VLM_CACHE_VERSION = "vlm-page-ocr-v1-2026-11-18"
HEALTH_TTL_S = 20.0
# 启动失败后的冷却：重建时每个文件都会尝试懒启动，不冷却会反复等满
# start_timeout（paddle 环境坏掉时 N 个文件 = N×120s）
START_FAIL_COOLDOWN_S = 60.0

# 进程内共享的 Worker 登记：懒启动客户端与扩展 Supervisor 共用同一套
# 解释器 / 日志 / 令牌规则；Supervisor 据此能停止本进程拉起的 Worker。
_WORKER_LOCK = threading.Lock()
_WORKER_PROC: subprocess.Popen | None = None
_AUTO_OCR_TOKEN = uuid.uuid4().hex
_AUTO_TOKEN_IN_USE = False


def shared_ocr_token() -> str:
    """Worker 共享令牌：环境变量优先；本进程拉起 Worker 时统一使用自动令牌。"""
    env_tok = os.environ.get("PADDLE_OCR_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if _AUTO_TOKEN_IN_USE:
        return _AUTO_OCR_TOKEN
    return ""


def owned_ocr_worker() -> subprocess.Popen | None:
    """本进程拉起的 OCR Worker（已退出则清理并返回 None）。"""
    global _WORKER_PROC
    with _WORKER_LOCK:
        proc = _WORKER_PROC
    if proc is not None and proc.poll() is not None:
        with _WORKER_LOCK:
            if _WORKER_PROC is proc:
                _WORKER_PROC = None
        return None
    return proc


def clear_owned_ocr_worker(proc: subprocess.Popen | None = None) -> None:
    global _WORKER_PROC
    with _WORKER_LOCK:
        if proc is None or _WORKER_PROC is proc:
            _WORKER_PROC = None


def ocr_worker_log_dir(settings=None) -> Path:
    """OCR Worker 日志目录：ZHIWEN_LOG_DIR > backend/logs > meta_dir/logs。"""
    candidates: list[Path] = []
    log_dir = str(os.environ.get("ZHIWEN_LOG_DIR", "") or "").strip()
    if log_dir:
        candidates.append(Path(log_dir).expanduser())
    candidates.append(Path(__file__).resolve().parents[2] / "logs")
    meta_dir = getattr(settings, "meta_dir", None)
    if meta_dir:
        candidates.append(Path(meta_dir) / "logs")
    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            continue
    raise OSError("无法创建 OCR Worker 日志目录")


def spawn_ocr_worker(settings, base_url: str | None = None) -> subprocess.Popen:
    """拉起本地 PP-StructureV3 Worker（独立进程）。

    懒启动（PaddleOCRClient）与扩展 Supervisor 共用本函数：统一解释器探测
    （OCR_WORKER_PYTHON 优先）、日志落盘、设备/空闲/页数参数与共享令牌。
    """
    global _AUTO_TOKEN_IN_USE, _WORKER_PROC
    from ..capabilities import (
        is_local_url,
        ocr_worker_python,
        ocr_worker_script,
    )
    from ..extensions import resolve_ocr_worker_env, resolve_ocr_url

    script = ocr_worker_script(settings=settings)
    if not script.exists():
        raise FileNotFoundError(f"Worker 脚本不存在：{script}")
    python = ocr_worker_python(settings=settings)
    if not python or not Path(python).exists():
        raise FileNotFoundError(
            f"OCR Worker 解释器不可用：{python or '未配置 OCR_WORKER_PYTHON'}"
        )
    url = str(base_url or resolve_ocr_url(settings)).strip()
    if not is_local_url(url):
        raise ValueError(f"OCR Worker 地址不是本机地址：{url}")
    repo_script = Path(__file__).resolve().parents[2] / "scripts" / "dev" / "paddle_ocr_worker.py"
    try:
        is_repo_script = script.resolve() == repo_script.resolve()
    except OSError:
        is_repo_script = False
    # 仓库内 Worker 以 backend/ 为工作目录；扩展包 Worker 以脚本所在目录为工作目录
    backend = script.parents[2] if is_repo_script else script.parent
    log_dir = ocr_worker_log_dir(settings)
    env = os.environ.copy()
    for key, value in resolve_ocr_worker_env(settings=settings).items():
        env[key] = value
    env.setdefault("PADDLE_PDX_MODEL_SOURCE", "bos")
    device = str(effective_or(settings, "paddle_ocr_device", "cpu") or "cpu").lower()
    env["PADDLE_OCR_DEVICE"] = device if device in ("cpu", "gpu") else "cpu"
    env["PADDLE_OCR_PORT"] = str(urlparse(url).port or 8090)
    if resolve_ocr_start_mode(settings) == "always_on":
        # 常驻模式：空闲不退出（由 Supervisor 在异常退出/页数轮换后拉起）
        env["PADDLE_OCR_IDLE_TIMEOUT_S"] = "0"
    else:
        env["PADDLE_OCR_IDLE_TIMEOUT_S"] = str(
            int(effective_or(settings, "paddle_ocr_idle_timeout_s", 600))
        )
    env["PADDLE_OCR_PAGES_PER_PROCESS"] = str(
        int(effective_or(settings, "paddle_ocr_pages_per_process", 300))
    )
    if not env.get("PADDLE_OCR_TOKEN", "").strip():
        env["PADDLE_OCR_TOKEN"] = _AUTO_OCR_TOKEN
        _AUTO_TOKEN_IN_USE = True
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    out = open(log_dir / "paddle_ocr_worker.log", "ab")
    err = open(log_dir / "paddle_ocr_worker.err.log", "ab")
    try:
        proc = subprocess.Popen(
            [python, "-u", str(script)],
            cwd=str(backend),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            creationflags=flags,
            close_fds=True,
        )
    finally:
        out.close()
        err.close()
    with _WORKER_LOCK:
        _WORKER_PROC = proc
    logger.info(
        "已启动 OCR Worker（pid=%s, device=%s, idle=%ss）",
        proc.pid,
        env["PADDLE_OCR_DEVICE"],
        env["PADDLE_OCR_IDLE_TIMEOUT_S"],
    )
    return proc


@dataclass
class PageOCR:
    page: int
    markdown: str
    text_chars: int
    native_chars: int
    images: list[dict] = field(default_factory=list)
    ocr_conf: float | None = None
    image_ocr_chars: int = 0
    elapsed_s: float = 0.0
    from_cache: bool = False
    lines: list[dict] = field(default_factory=list)
    width: int = 0
    height: int = 0

    @property
    def has_content(self) -> bool:
        return bool(self.markdown.strip()) or bool(self.images)


def _file_key(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return "missing"
    raw = f"{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _vlm_cache_dir(meta_dir: Path | str, pdf_path: Path | str) -> Path:
    """VLM 页缓存的目录（与 Paddle 页缓存同卷，文件名前缀区分管线）。"""
    return Path(meta_dir) / "ocr_cache" / CACHE_VERSION / _file_key(Path(pdf_path))


def load_cached_vlm_text(
    meta_dir: Path | str, pdf_path: Path | str, page: int
) -> str:
    path = _vlm_cache_dir(meta_dir, pdf_path) / f"{VLM_CACHE_VERSION}_p{page:04d}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("text") or "")
    except Exception:
        return ""


def save_cached_vlm_text(
    meta_dir: Path | str, pdf_path: Path | str, page: int, text: str
) -> None:
    cache_dir = _vlm_cache_dir(meta_dir, pdf_path)
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{VLM_CACHE_VERSION}_p{page:04d}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"text": text}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)


def profile_pdf(path: Path, sample_pages: int = 80) -> dict:
    """快速画像（抽样页）：稀疏页比例、平均字符、图片面积、课件版式。"""
    import pymupdf

    try:
        with pymupdf.open(str(path)) as doc:
            pages = doc.page_count
            if pages <= 0:
                return {"pages": 0, "sampled": 0}
            step = max(1, pages // max(1, sample_pages))
            indices = list(range(0, pages, step))[:sample_pages]
            chars: list[int] = []
            img_fracs: list[float] = []
            aspects: list[float] = []
            for i in indices:
                page = doc[i]
                chars.append(len(page.get_text().strip()))
                rect = page.rect
                area = max(1.0, rect.width * rect.height)
                img_area = 0.0
                for info in page.get_images(full=True):
                    try:
                        for r in page.get_image_rects(info[0], transform=False):
                            img_area += abs(r.width * r.height)
                    except Exception:
                        continue
                img_fracs.append(min(1.0, img_area / area))
                aspects.append(rect.width / rect.height if rect.height else 0.0)
    except Exception as exc:
        logger.warning("PDF 画像失败 %s：%s", path.name, exc)
        return {"pages": 0, "sampled": 0, "error": str(exc)[:200]}

    n = max(1, len(chars))
    return {
        "pages": pages,
        "sampled": len(chars),
        "avg_chars": sum(chars) / n,
        "sparse_ratio": sum(1 for c in chars if c < 30) / n,
        "image_area_ratio": sum(img_fracs) / n,
        "slide_ratio": sum(1 for a in aspects if 1.5 <= a <= 2.0) / n,
    }


def choose_pdf_backend(profile: dict, requested: str) -> str:
    """auto：扫描件/课件/图片密度高 → paddle；健康文本层书籍 → pymupdf。"""
    requested = (requested or "auto").strip().lower()
    if requested in ("pymupdf", "paddle", "vlm"):
        return requested
    if profile.get("pages", 0) <= 0:
        return "pymupdf"
    if profile.get("sparse_ratio", 0.0) >= 0.05:
        return "paddle"
    if profile.get("slide_ratio", 0.0) >= 0.5:
        return "paddle"
    if profile.get("image_area_ratio", 0.0) >= 0.30:
        return "paddle"
    # 图片型课件：字符偏少且图片占比不低（判断/言语/申论都属于这一类）
    if (
        profile.get("avg_chars", 0.0) < 700
        and profile.get("image_area_ratio", 0.0) >= 0.04
    ):
        return "paddle"
    return "pymupdf"


class PaddleOCRClient:
    """Worker 的轻量 HTTP 客户端；Worker 未启动时 available()=False。"""

    def __init__(self, settings) -> None:
        self.settings = settings
        self._healthy = False
        self._healthy_until = 0.0
        self._last_error = ""
        self._start_lock = threading.Lock()
        self._cooldown_until = 0.0
        self._start_proc: subprocess.Popen | None = None
        self._health_data: dict = {}
        self._settings_checked = False

    @property
    def base_url(self) -> str:
        from ..extensions import resolve_ocr_url

        return str(resolve_ocr_url(self.settings)).rstrip("/")

    @property
    def dpi(self) -> int:
        return int(effective_or(self.settings, "paddle_ocr_dpi", 200))

    @property
    def timeout(self) -> float:
        return float(effective_or(self.settings, "paddle_ocr_timeout", 120))

    @property
    def max_image_ocr(self) -> int:
        return int(effective_or(self.settings, "paddle_ocr_max_image_ocr", 6))

    @property
    def lazy_start(self) -> bool:
        # manual 模式不自动拉起；其余模式（按需 / 后台预热 / 常驻）首次需要时都允许拉起并预热
        return resolve_ocr_start_mode(self.settings) != "manual"

    @property
    def idle_timeout_s(self) -> int:
        if resolve_ocr_start_mode(self.settings) == "always_on":
            return 0
        return int(effective_or(self.settings, "paddle_ocr_idle_timeout_s", 600))

    @property
    def pages_per_process(self) -> int:
        return int(
            effective_or(self.settings, "paddle_ocr_pages_per_process", 300)
        )

    @property
    def device(self) -> str:
        value = str(effective_or(self.settings, "paddle_ocr_device", "cpu")).lower()
        return value if value in ("cpu", "gpu") else "cpu"

    @property
    def token(self) -> str:
        """共享令牌：环境变量 PADDLE_OCR_TOKEN 或本进程拉起 Worker 时的自动令牌。"""
        return shared_ocr_token()

    def _headers(self) -> dict[str, str]:
        return {"X-OCR-Token": self.token} if self.token else {}

    @property
    def start_timeout(self) -> float:
        return float(effective_or(self.settings, "paddle_ocr_timeout", 120))

    @property
    def last_error(self) -> str:
        return self._last_error

    def _probe_health(self) -> bool:
        try:
            with make_local_client(timeout=3.0) as client:
                resp = client.get(f"{self.base_url}/health")
            data = resp.json() if resp.status_code == 200 else {}
            self._health_data = data if isinstance(data, dict) else {}
            self._healthy = bool(data.get("status") == "ok" and data.get("model_ready"))
            if self._healthy:
                self._last_error = ""
            else:
                self._last_error = f"worker 未就绪：{resp.status_code} {data}"
        except Exception as exc:
            self._healthy = False
            self._last_error = f"{type(exc).__name__}: {exc}"
        self._healthy_until = time.monotonic() + HEALTH_TTL_S
        return self._healthy

    def available(self, force: bool = False) -> bool:
        from ..capabilities import capability_enabled

        if not capability_enabled("ocr", self.settings):
            self._healthy = False
            self._last_error = "OCR 扫描件解析扩展未启用"
            return False
        now = time.monotonic()
        if not force and now < self._healthy_until:
            return self._healthy
        return self._probe_health()

    def _spawn_worker(self) -> None:
        """按需拉起 Worker（与扩展 Supervisor 共用启动实现）。"""
        self._start_proc = spawn_ocr_worker(self.settings, self.base_url)

    def ensure_started(self) -> bool:
        """Worker 不可用时按需拉起并等待就绪（懒启动）。

        启动失败（子进程退出 / 就绪超时）后进入 START_FAIL_COOLDOWN_S 冷却，
        避免重建期间每个文件都重新拉起并等满 start_timeout。
        """
        from ..capabilities import capability_enabled

        if not capability_enabled("ocr", self.settings):
            self._last_error = "OCR 扫描件解析扩展未启用"
            return False
        if self.available(force=True):
            return True
        if not self.lazy_start:
            return False
        with self._start_lock:
            if self.available(force=True):
                return True
            if time.monotonic() < self._cooldown_until:
                return False  # 近期启动失败，避免每个文件重复等待
            try:
                self._spawn_worker()
            except Exception as exc:
                self._last_error = f"启动 Worker 失败：{exc}"
                self._cooldown_until = time.monotonic() + START_FAIL_COOLDOWN_S
                logger.warning(self._last_error)
                return False
            proc = self._start_proc
            deadline = time.monotonic() + self.start_timeout
            failed = False
            while time.monotonic() < deadline:
                time.sleep(2.0)
                # 子进程秒退（缺少 paddle/import 错误）不必再等满超时
                if proc is not None and proc.poll() is not None:
                    self._last_error = (
                        f"OCR Worker 启动后退出（码 {proc.returncode}），"
                        "请查看 backend/logs/paddle_ocr_worker.err.log"
                    )
                    logger.warning(self._last_error)
                    failed = True
                    break
                if self.available(force=True):
                    return True
            if not failed:
                self._last_error = "OCR Worker 启动超时"
                logger.warning(self._last_error)
            self._cooldown_until = time.monotonic() + START_FAIL_COOLDOWN_S
            return False

    def _params_mismatch(self) -> bool:
        """运行中的 Worker 参数是否与设置页当前值不一致。"""
        data = self._health_data or {}
        try:
            idle = int(data.get("idle_timeout_s"))
            pages = int(data.get("max_pages_per_process"))
        except (TypeError, ValueError):
            return False
        device = str(data.get("device") or "").strip().lower()
        return (
            idle != self.idle_timeout_s
            or pages != self.pages_per_process
            or (bool(device) and device != self.device)
        )

    def _sync_worker_settings(self) -> None:
        """预启动的 Worker（start_all）用启动时环境变量：与设置不一致时重启一次。

        每个客户端实例只检查一次（设置保存会重建客户端）；仅懒启动模式生效，
        关闭懒启动时由用户完全掌管 Worker 进程。
        """
        if self._settings_checked or not self.lazy_start:
            return
        # Worker 还没起来时不标记"已检查"：等它就绪（可能由 start_all 预热）
        # 后再对齐，避免把自己刚拉起的实例误判成参数不一致
        if not self.available(force=True):
            return
        self._settings_checked = True
        if not self._params_mismatch():
            return
        data = self._health_data or {}
        logger.info(
            "OCR Worker 参数与设置不一致（device %s→%s，idle %s→%s，pages %s→%s），重启以应用设置",
            data.get("device"),
            self.device,
            data.get("idle_timeout_s"),
            self.idle_timeout_s,
            data.get("max_pages_per_process"),
            self.pages_per_process,
        )
        try:
            with make_local_client(timeout=3.0) as client:
                resp = client.post(
                    f"{self.base_url}/shutdown", headers=self._headers()
                )
            if resp.status_code >= 400:
                logger.warning(
                    "Worker 拒绝 /shutdown（HTTP %s），继续使用当前实例",
                    resp.status_code,
                )
                return
        except Exception as exc:
            logger.warning("请求 OCR Worker 退出失败：%s", exc)
            return
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if not self.available(force=True):
                return
        logger.warning("OCR Worker 未在 10s 内退出，继续使用当前实例")

    def _cache_dir(self, pdf_path: Path) -> Path:
        return (
            Path(self.settings.meta_dir)
            / "ocr_cache"
            / CACHE_VERSION
            / _file_key(pdf_path)
        )

    def cached_pages(self, pdf_path: Path) -> int:
        """已缓存的页数（Worker 不可用时仍可复用这些页）。"""
        try:
            return sum(1 for _ in self._cache_dir(Path(pdf_path)).glob("p*_d*.json"))
        except OSError:
            return 0

    def load_vlm_text(self, pdf_path: Path, page: int) -> str:
        return load_cached_vlm_text(self.settings.meta_dir, pdf_path, page)

    def save_vlm_text(self, pdf_path: Path, page: int, text: str) -> None:
        save_cached_vlm_text(self.settings.meta_dir, pdf_path, page, text)

    def image_path(self, pdf_path: Path, image: dict) -> Path:
        return self._cache_dir(pdf_path) / str(image.get("file") or "")

    def image_rel_path(self, pdf_path: Path, image: dict) -> str:
        """图片相对 meta_dir 的路径（写入索引元数据，避免绝对路径）。"""
        path = self.image_path(pdf_path, image)
        try:
            return path.relative_to(Path(self.settings.meta_dir)).as_posix()
        except ValueError:
            return path.as_posix()

    def _load_cache(self, pdf_path: Path, page: int) -> PageOCR | None:
        cache_dir = self._cache_dir(pdf_path)
        cache_file = cache_dir / f"p{page:04d}_d{self.dpi}.json"
        if not cache_file.exists():
            return None
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if data.get("cache_version") != CACHE_VERSION:
                return None
            for img in data.get("images") or []:
                if not (cache_dir / img.get("file", "")).exists():
                    return None
            return PageOCR(
                page=page,
                markdown=data.get("markdown") or "",
                text_chars=int(data.get("text_chars") or 0),
                native_chars=int(data.get("native_chars") or 0),
                images=data.get("images") or [],
                ocr_conf=data.get("ocr_conf"),
                image_ocr_chars=int(data.get("image_ocr_chars") or 0),
                elapsed_s=float(data.get("elapsed_s") or 0.0),
                from_cache=True,
                lines=list(data.get("lines") or []),
                width=int(data.get("width") or 0),
                height=int(data.get("height") or 0),
            )
        except Exception:
            return None

    def _save_cache(self, pdf_path: Path, result: PageOCR) -> None:
        cache_dir = self._cache_dir(pdf_path)
        cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "cache_version": CACHE_VERSION,
            "pipeline_version": CACHE_VERSION,
            "page": result.page,
            "dpi": self.dpi,
            "markdown": result.markdown,
            "text_chars": result.text_chars,
            "native_chars": result.native_chars,
            "images": result.images,
            "ocr_conf": result.ocr_conf,
            "image_ocr_chars": result.image_ocr_chars,
            "elapsed_s": result.elapsed_s,
            "lines": result.lines,
            "width": result.width,
            "height": result.height,
        }
        target = cache_dir / f"p{result.page:04d}_d{self.dpi}.json"
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)

    def _post_page(self, payload: dict) -> dict | None:
        try:
            with make_local_client(timeout=self.timeout) as client:
                resp = client.post(
                    f"{self.base_url}/ocr/page",
                    json=payload,
                    headers=self._headers(),
                )
            if resp.status_code != 200:
                self._healthy = False
                self._last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                logger.warning(
                    "PaddleOCR 第 %s 页失败：%s",
                    payload.get("page"),
                    self._last_error,
                )
                return None
            return resp.json()
        except Exception as exc:
            self._healthy = False
            self._last_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "PaddleOCR 第 %s 页请求失败：%s",
                payload.get("page"),
                self._last_error,
            )
            return None

    def ocr_page(self, pdf_path: Path, page: int, *, force: bool = False) -> PageOCR | None:
        """单页解析：缓存优先；Worker 崩溃时按需自动重启并重试一次。"""
        pdf_path = Path(pdf_path)
        if not force:
            cached = self._load_cache(pdf_path, page)
            if cached is not None:
                return cached
        self._sync_worker_settings()
        if not self.available() and not self.ensure_started():
            return None
        payload = {
            "pdf_path": str(pdf_path.resolve()),
            "page": int(page),
            "dpi": self.dpi,
            "image_dir": str(self._cache_dir(pdf_path)),
            "max_image_ocr": self.max_image_ocr,
            "ocr_images": True,
        }
        data = self._post_page(payload)
        if data is None and self.lazy_start:
            logger.info("Worker 请求失败，尝试自动重启并重试第 %d 页", page)
            if self.ensure_started():
                data = self._post_page(payload)
        if data is None:
            return None

        result = PageOCR(
            page=page,
            markdown=data.get("markdown") or "",
            text_chars=int(data.get("text_chars") or 0),
            native_chars=int(data.get("native_chars") or 0),
            images=data.get("images") or [],
            ocr_conf=data.get("ocr_conf"),
            image_ocr_chars=int(data.get("image_ocr_chars") or 0),
            elapsed_s=float(data.get("elapsed_s") or 0.0),
            lines=list(data.get("lines") or []),
            width=int(data.get("width") or 0),
            height=int(data.get("height") or 0),
        )
        pipeline = str(data.get("pipeline_version") or "")
        if pipeline == CACHE_VERSION:
            self._save_cache(pdf_path, result)
        else:
            # Worker 升级但客户端 CACHE_VERSION 未同步（或旧 worker 还在跑）：
            # 本次结果仍可用，但不能写成新版本缓存，否则旧管线产物会被永久复用
            self._last_error = (
                f"Worker 管线版本不匹配（{pipeline or '未上报'} != {CACHE_VERSION}），"
                "本次不入页缓存"
            )
            logger.warning(self._last_error)
        return result

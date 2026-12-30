"""本地扩展服务 Supervisor：后端按扩展开关统一拉起 / 停止 OpenSearch 与 OCR Worker。

唯一事实来源是 DB runtime_overrides 的 ``knowledge_base_enabled`` / ``ocr_enabled``：
- 后端 lifespan 加载 overrides 后调用 :func:`start_supervisor`，由后台线程
  reconcile（不阻塞 /api/livez；知识库启用时 /api/readyz 等待 OpenSearch 就绪）；
- ``PUT /api/capabilities/{id}`` 通过 :func:`notify_capability_changed` 即时触发；
- ``ZHIWEN_SUPERVISE_EXTENSIONS=0``（Docker / 远程部署）关闭自动编排；
  未显式设置时容器内默认关闭、本机默认开启。

策略（2026-12-17 启动优化）：
- 关闭知识库不强制停止 OpenSearch（可能被共享 / 重启慢），仅停止探活与拉起；
- OCR 启动方式 ``paddle_ocr_start_mode``：默认 on_demand（首次复杂解析懒启动并预热）、
  background（启动后等界面/知识库就绪再后台预热一次，空闲退出后按需拉起）、
  always_on（常驻，空闲不退出）、manual（不自动拉起）；旧键
  ``paddle_ocr_lazy_start`` / ``paddle_ocr_prewarm_on_start`` 兼容映射；
- 只停止本进程拉起的 OCR Worker（外部 / 独立 OCR 服务不受影响）。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from .capabilities import (
    capability_enabled,
    is_local_url,
    probe_ocr_worker,
)
from .extensions import (
    DEFAULT_OPENSEARCH_HOME,
    read_manifest_state,
    repo_root as _repo_root,
    resolve_local_model_runtime,
    resolve_ocr_url,
    resolve_opensearch_home as _resolve_opensearch_home_impl,
    resolve_opensearch_url,
)
from .runtime_config import effective_or, resolve_ocr_start_mode

logger = logging.getLogger(__name__)
OPENSEARCH_START_TIMEOUT_S = 90.0
START_FAIL_COOLDOWN_S = 60.0
DEFAULT_RECONCILE_INTERVAL_S = 30.0
FAST_RECONCILE_INTERVAL_S = 5.0
# OCR「后台预热」模式：应用启动后等界面/知识库就绪再预热，避免与 OpenSearch 冷启动抢资源
OCR_BACKGROUND_DELAY_S = 15.0
OCR_BACKGROUND_OPENSEARCH_WAIT_S = 90.0
OCR_BACKGROUND_POLL_S = 3.0

_FALSY = {"0", "false", "off", "no", "disable", "disabled"}
_TRUTHY = {"1", "true", "on", "yes", "enable", "enabled"}


def in_container(env: dict | None = None) -> bool:
    """容器 / Kubernetes 环境判定（用于未显式设置 ZHIWEN_SUPERVISE_EXTENSIONS 时的默认值）。"""
    env = os.environ if env is None else env
    if env.get("KUBERNETES_SERVICE_HOST"):
        return True
    return Path("/.dockerenv").exists()


def supervision_enabled(env: dict | None = None) -> bool:
    """是否启用后端扩展服务编排：显式环境变量 > 容器默认关 / 本机默认开。"""
    env = os.environ if env is None else env
    raw = str(env.get("ZHIWEN_SUPERVISE_EXTENSIONS", "") or "").strip().lower()
    if raw in _FALSY:
        return False
    if raw in _TRUTHY:
        return True
    return not in_container(env)


def _read_first_line(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    for line in text.splitlines():
        value = line.strip()
        if value:
            return value
    return ""


def repo_root() -> Path:
    """仓库根（backend/app/extension_supervisor.py → parents[2]）。"""
    return _repo_root()


def resolve_opensearch_home(
    env: dict | None = None,
    root: Path | None = None,
    settings=None,
) -> Path:
    """OpenSearch 安装目录：ZHIWEN_OPENSEARCH_HOME > 扩展 manifest > 仓库根 .zhiwen-opensearch > 默认路径。"""
    return _resolve_opensearch_home_impl(env=env, root=root, settings=settings)


def resolve_java_home(
    env: dict | None = None,
    platform: str | None = None,
    runner=None,
) -> str:
    """OpenSearch 兼容的可写 Java Home（优先环境变量，Windows 回退 Machine JAVA_HOME）。"""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    exe = "java.exe" if platform == "win32" else "java"
    for key in ("OPENSEARCH_JAVA_HOME", "JAVA_HOME"):
        raw = str(env.get(key, "") or "").strip()
        if raw and Path(raw, "bin", exe).exists():
            return raw
    if platform == "win32":
        try:
            if runner is None:
                r = subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "[Environment]::GetEnvironmentVariable('JAVA_HOME','Machine')",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
            else:
                r = runner(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "[Environment]::GetEnvironmentVariable('JAVA_HOME','Machine')",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
            home = str(getattr(r, "stdout", "") or "").strip()
            if home and Path(home, "bin", "java.exe").exists():
                return home
        except Exception:
            # 无法探测时交给 opensearch.bat 的默认 JDK
            pass
    return ""


class ExtensionSupervisor:
    """本地扩展服务生命周期编排（可注入 env/platform 便于测试）。"""

    def __init__(
        self,
        settings=None,
        *,
        env: dict | None = None,
        platform: str | None = None,
        reconcile_interval_s: float | None = None,
        ocr_background_delay_s: float | None = None,
    ) -> None:
        self._settings = settings
        self._env = env
        self._platform = sys.platform if platform is None else platform
        self._enabled = supervision_enabled(env)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._status: dict[str, dict] = {
            "knowledge_base": {"state": "idle", "detail": ""},
            "ocr": {"state": "idle", "detail": ""},
            "local_models": {"state": "idle", "detail": ""},
        }
        self._os_launching = False
        self._os_launched_at = 0.0
        self._os_proc: subprocess.Popen | None = None
        self._os_fail_until = 0.0
        self._ocr_fail_until = 0.0
        self._models_launching = False
        self._models_proc: subprocess.Popen | None = None
        self._models_fail_until = 0.0
        self._started_at = 0.0
        self._ocr_background_prewarmed = False
        self._ocr_bg_deferred = False
        if ocr_background_delay_s is None:
            source_env = env if env is not None else os.environ
            raw_delay = str(
                source_env.get("ZHIWEN_OCR_BACKGROUND_DELAY_S", "") or ""
            ).strip()
            try:
                ocr_background_delay_s = (
                    float(raw_delay) if raw_delay else OCR_BACKGROUND_DELAY_S
                )
            except ValueError:
                ocr_background_delay_s = OCR_BACKGROUND_DELAY_S
        self._ocr_background_delay_s = max(0.0, float(ocr_background_delay_s))
        if reconcile_interval_s is None:
            source_env = env if env is not None else os.environ
            raw = str(
                source_env.get("ZHIWEN_EXTENSION_RECONCILE_INTERVAL_S", "") or ""
            ).strip()
            try:
                reconcile_interval_s = (
                    float(raw) if raw else DEFAULT_RECONCILE_INTERVAL_S
                )
            except ValueError:
                reconcile_interval_s = DEFAULT_RECONCILE_INTERVAL_S
        self._interval = max(1.0, float(reconcile_interval_s))

    # ------------------------------------------------------------------ 基本属性
    @property
    def settings(self):
        if self._settings is None:
            from .config import get_settings

            self._settings = get_settings()
        return self._settings

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def started(self) -> bool:
        return self._started

    def _setting(self, key: str, fallback):
        try:
            value = effective_or(self.settings, key, fallback)
        except Exception:
            value = fallback
        return fallback if value is None else value

    def _set_status(self, capability_id: str, state: str, detail: str = "", **extra) -> None:
        item = {"state": state, "detail": detail, "updated_at": time.time()}
        item.update(extra)
        with self._lock:
            self._status[capability_id] = item

    def status_for(self, capability_id: str) -> dict:
        with self._lock:
            return dict(self._status.get(capability_id) or {})

    def snapshot(self) -> dict:
        with self._lock:
            return {key: dict(value) for key, value in self._status.items()}

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        if not self._enabled:
            return False
        with self._lock:
            if self._started:
                return True
            self._started = True
            self._stop_event.clear()
            self._started_at = time.monotonic()
            self._thread = threading.Thread(
                target=self._run_loop, name="extension-supervisor", daemon=True
            )
            self._thread.start()
        logger.info("扩展服务自动编排已启动（按 knowledge_base_enabled / ocr_enabled 管理本地服务）")
        return True

    def _run_loop(self) -> None:
        try:
            self.reconcile_once()
        except Exception:  # noqa: BLE001 - 后台线程不能因单次失败退出
            logger.exception("扩展服务 reconcile 失败")
        while not self._stop_event.is_set():
            if self._stop_event.wait(self._next_delay()):
                break
            try:
                self.reconcile_once()
            except Exception:  # noqa: BLE001
                logger.exception("扩展服务 reconcile 失败")

    def _next_delay(self) -> float:
        with self._lock:
            if self._os_launching or self._models_launching:
                return min(self._interval, FAST_RECONCILE_INTERVAL_S)
            if self._ocr_bg_deferred:
                return min(self._interval, OCR_BACKGROUND_POLL_S)
        return self._interval

    def stop(self) -> None:
        with self._lock:
            was_started = self._started
            self._started = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if was_started and thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if was_started:
            try:
                self.stop_ocr_worker(reason="backend_shutdown")
            except Exception as exc:  # noqa: BLE001 - 退出清理失败不阻断关闭
                logger.warning("关闭本进程拉起的 OCR Worker 失败：%s", exc)
            try:
                self.stop_model_runtime(reason="backend_shutdown")
            except Exception as exc:  # noqa: BLE001
                logger.warning("关闭本进程拉起的本地模型运行时失败：%s", exc)

    def reconcile_once(self) -> dict:
        settings = self.settings
        kb_on = capability_enabled("knowledge_base", settings)
        ocr_on = capability_enabled("ocr", settings)
        return {
            "knowledge_base": self.ensure_opensearch(kb_on),
            "ocr": self.ensure_ocr_worker(ocr_on),
            "local_models": self.ensure_local_model_runtime(kb_on),
        }

    def _manifest_kind(self, capability_id: str) -> str:
        """已安装扩展 manifest 的 kind（local / external；无扩展或坏清单返回空串）。"""
        try:
            from .extensions import read_manifest_state

            state = read_manifest_state(
                capability_id, env=self._env, settings=self.settings
            )
            if state.valid:
                return str(state.manifest.get("kind") or "local")
        except Exception:
            pass
        return ""

    # ------------------------------------------------------------------ OpenSearch
    def _opensearch_url(self) -> str:
        try:
            return str(resolve_opensearch_url(self.settings, self._env) or "").strip()
        except Exception:
            return str(
                effective_or(self.settings, "opensearch_url", "http://localhost:9200") or ""
            ).strip()

    def _probe_opensearch(self, timeout: float = 1.5) -> dict:
        url = self._opensearch_url().rstrip("/")
        if not url:
            return {"reachable": False, "ready": False, "status": "", "detail": "未配置 opensearch_url"}
        started = time.perf_counter()
        try:
            from .network import make_local_client

            with make_local_client(timeout=timeout) as client:
                resp = client.get(f"{url}/_cluster/health")
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
            status = str((data or {}).get("status") or "").lower()
            return {
                "reachable": True,
                "ready": status in ("green", "yellow"),
                "status": status,
                "latency_ms": round((time.perf_counter() - started) * 1000),
            }
        except Exception as exc:  # noqa: BLE001 - 探活失败转状态
            return {
                "reachable": False,
                "ready": False,
                "status": "",
                "detail": str(exc)[:200],
            }

    def _logs_dir(self) -> Path:
        candidates: list[Path] = []
        env_dir = str(
            (self._env if self._env is not None else os.environ).get("ZHIWEN_LOG_DIR", "")
            or ""
        ).strip()
        if env_dir:
            candidates.append(Path(env_dir).expanduser())
        candidates.append(Path(__file__).resolve().parents[1] / "logs")
        meta_dir = getattr(self.settings, "meta_dir", None)
        if meta_dir:
            candidates.append(Path(meta_dir) / "logs")
        for path in candidates:
            try:
                path.mkdir(parents=True, exist_ok=True)
                return path
            except OSError:
                continue
        return candidates[-1]

    def _spawn_opensearch(self, home: Path) -> None:
        """拉起本机 OpenSearch（Windows 用 bin/opensearch.bat，非 Windows 用 bin/opensearch）。"""
        if self._platform == "win32":
            bat = home / "bin" / "opensearch.bat"
            if not bat.exists():
                raise FileNotFoundError(
                    f"未找到 {bat}；可安装知识库扩展、设置 ZHIWEN_OPENSEARCH_HOME 或在仓库根 .zhiwen-opensearch 写入安装目录"
                )
            executable = ["cmd.exe", "/c", str(bat)]
        else:
            launcher = home / "bin" / "opensearch"
            if not launcher.exists():
                raise FileNotFoundError(
                    f"未找到 {launcher}；非 Windows 仅支持已安装的 OpenSearch 或使用外部 URL"
                )
            executable = [str(launcher)]
        env = os.environ.copy()
        if self._env is not None:
            env.update({str(k): str(v) for k, v in self._env.items()})
        java_home = resolve_java_home(env, self._platform)
        if java_home:
            env.setdefault("OPENSEARCH_JAVA_HOME", java_home)
            env.setdefault("JAVA_HOME", java_home)
        log_target = subprocess.DEVNULL
        try:
            logs_dir = self._logs_dir()
            tmp_dir = logs_dir / "opensearch-tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            env.setdefault("OPENSEARCH_TMPDIR", str(tmp_dir))
            log_target = open(logs_dir / "opensearch.log", "ab")
        except OSError:
            log_target = subprocess.DEVNULL
        flags = 0
        if self._platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            proc = subprocess.Popen(
                executable,
                cwd=str(home),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_target,
                stderr=log_target,
                creationflags=flags,
                close_fds=True,
                start_new_session=self._platform != "win32",
            )
        finally:
            if log_target is not subprocess.DEVNULL:
                try:
                    log_target.close()
                except OSError:
                    pass
        with self._lock:
            self._os_proc = proc
        logger.info(
            "正在启动 OpenSearch（pid=%s, home=%s）", getattr(proc, "pid", None), home
        )

    def ensure_opensearch(self, enabled: bool | None = None) -> dict:
        """按知识库开关确保 OpenSearch 运行（幂等：先探活再决定是否拉起）。"""
        if enabled is None:
            enabled = capability_enabled("knowledge_base", self.settings)
        if not enabled:
            # 关闭知识库不强制停止 OpenSearch（可能被共享 / 重启慢）；仅停止探活与拉起
            self._set_status(
                "knowledge_base",
                "disabled",
                "知识库未启用：不探活、不拉起 OpenSearch（不强制停止已有进程）",
            )
            return {"action": "disabled"}
        url = self._opensearch_url()
        if self._manifest_kind("knowledge_base") == "external" or not is_local_url(url):
            self._set_status("knowledge_base", "external", f"使用外部 OpenSearch：{url}")
            return {"action": "external", "detail": url}
        health = self._probe_opensearch()
        if health.get("reachable"):
            with self._lock:
                self._os_launching = False
            cluster = str(health.get("status") or "unknown")
            detail = f"OpenSearch 正在运行（集群 {cluster}）"
            if not health.get("ready"):
                detail = f"OpenSearch 已响应但集群状态为 {cluster}"
            self._set_status("knowledge_base", "running", detail, cluster=cluster)
            return {"action": "reused", "cluster": cluster}
        now = time.monotonic()
        with self._lock:
            if self._os_launching:
                elapsed = now - self._os_launched_at
                if elapsed < OPENSEARCH_START_TIMEOUT_S:
                    detail = f"正在启动 OpenSearch（已等待 {int(elapsed)}s）…"
                    self._set_status("knowledge_base", "starting", detail)
                    return {"action": "starting"}
                self._os_launching = False
                self._os_fail_until = now + START_FAIL_COOLDOWN_S
                detail = (
                    f"OpenSearch 启动超时（{int(OPENSEARCH_START_TIMEOUT_S)}s 内未就绪）"
                )
                self._set_status("knowledge_base", "error", detail)
                logger.warning(detail)
                return {"action": "timeout", "ok": False, "detail": detail}
            if now < self._os_fail_until:
                detail = self.status_for("knowledge_base").get("detail") or "OpenSearch 启动失败冷却中"
                return {"action": "cooldown", "ok": False, "detail": detail}
        home = resolve_opensearch_home(self._env, settings=self.settings)
        try:
            self._spawn_opensearch(home)
        except Exception as exc:  # noqa: BLE001 - 缺安装目录/启动失败转状态
            detail = f"启动 OpenSearch 失败：{exc}"
            logger.warning(detail)
            with self._lock:
                self._os_fail_until = time.monotonic() + START_FAIL_COOLDOWN_S
            self._set_status("knowledge_base", "unavailable", detail, home=str(home))
            return {"action": "unavailable", "ok": False, "detail": detail}
        with self._lock:
            self._os_launching = True
            self._os_launched_at = time.monotonic()
        detail = "正在启动 OpenSearch（首次约 30–90 秒）…"
        self._set_status("knowledge_base", "starting", detail, home=str(home))
        return {"action": "starting"}

    def wait_for_opensearch(
        self, timeout_s: float = 120.0, interval_s: float = 1.0
    ) -> bool:
        """等待 OpenSearch 可响应（启动期索引迁移 / 兼容性检查前调用）。"""
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            if self._probe_opensearch(timeout=1.5).get("reachable"):
                return True
            if time.monotonic() >= deadline:
                return False
            if self._stop_event.wait(max(0.1, interval_s)):
                return False

    # ------------------------------------------------------------------ OCR Worker
    def _ocr_url(self) -> str:
        try:
            return str(resolve_ocr_url(self.settings, self._env) or "").strip()
        except Exception:
            return str(
                self._setting("paddle_ocr_url", "http://127.0.0.1:8090") or ""
            ).strip()

    def _ocr_mode(self) -> str:
        """生效的 OCR Worker 启动方式（on_demand / background / always_on / manual）。"""
        try:
            return str(resolve_ocr_start_mode(self.settings) or "on_demand")
        except Exception:  # noqa: BLE001 - 读取失败按默认按需启动处理
            return "on_demand"

    def _ocr_prewarm_requested(self) -> bool:
        return self._ocr_mode() in ("background", "always_on")

    def _ocr_lazy_start(self) -> bool:
        return self._ocr_mode() != "manual"

    def _ocr_background_ready(self) -> bool:
        """后台预热时机：启动后延迟 + 知识库/OpenSearch 就绪（或等待超时）。

        未处于 running（直接单测 / 开关即时触发）时不等待，立即拉起。
        """
        if not self._started or self._started_at <= 0.0:
            return True
        elapsed = time.monotonic() - self._started_at
        if elapsed < self._ocr_background_delay_s:
            return False
        if elapsed >= OCR_BACKGROUND_OPENSEARCH_WAIT_S:
            return True
        try:
            kb_on = capability_enabled("knowledge_base", self.settings)
        except Exception:  # noqa: BLE001
            kb_on = False
        if not kb_on:
            return True
        try:
            external = self._manifest_kind("knowledge_base") == "external"
            url = self._opensearch_url()
        except Exception:  # noqa: BLE001
            return True
        if external or not is_local_url(url):
            return True
        # 本地 OpenSearch 仍在冷启动：等它就绪再做 OCR 预热（优先级：界面 → 知识库 → OCR）
        return bool(self._probe_opensearch(timeout=1.0).get("reachable"))

    def _spawn_ocr_worker(self, url: str) -> subprocess.Popen:
        from .rag.paddle_ocr import spawn_ocr_worker

        return spawn_ocr_worker(self.settings, url)

    def ensure_ocr_worker(self, enabled: bool | None = None) -> dict:
        """按 OCR 开关与启动方式确保 Worker 状态。

        - on_demand（默认）：首次需要时由客户端拉起并预热，Supervisor 不主动启动；
        - background：启动后队列预热一次（等界面/知识库就绪），空闲退出后按需拉起；
        - always_on：随应用启动并常驻（异常退出/页数轮换后由 reconcile 重新拉起）；
        - manual：不自动拉起，由用户/外部管理。
        """
        from .rag.paddle_ocr import owned_ocr_worker

        if enabled is None:
            enabled = capability_enabled("ocr", self.settings)
        mode = self._ocr_mode()
        if not enabled:
            self._mark_ocr_bg_deferred(False)
            if owned_ocr_worker() is not None:
                return self.stop_ocr_worker(reason="ocr_disabled")
            self._set_status("ocr", "disabled", "OCR 已关闭：不拉起 Worker")
            return {"action": "disabled"}
        url = self._ocr_url()
        if self._manifest_kind("ocr") == "external" or not is_local_url(url):
            self._mark_ocr_bg_deferred(False)
            self._set_status("ocr", "external", f"使用外部 OCR Worker：{url}")
            return {"action": "external", "detail": url}
        health = probe_ocr_worker(self.settings, timeout=1.5)
        if health.get("ok"):
            self._mark_ocr_bg_deferred(False)
            if mode in ("background", "always_on"):
                self._ocr_background_prewarmed = True
            self._set_status("ocr", "running", "OCR Worker 已就绪")
            return {"action": "reused"}
        if owned_ocr_worker() is not None:
            self._mark_ocr_bg_deferred(False)
            # 本进程拉起的 Worker 仍在加载模型（HTTP 尚未就绪）
            detail = "OCR Worker 启动中（首次加载模型约 40–100 秒）…"
            self._set_status("ocr", "starting", detail)
            return {"action": "starting"}
        if mode == "manual":
            self._mark_ocr_bg_deferred(False)
            detail = "OCR 已启用：启动方式为手动，Worker 未自动运行（由用户或外部管理）"
            self._set_status("ocr", "stopped", detail)
            return {"action": "stopped"}
        if mode == "on_demand":
            self._mark_ocr_bg_deferred(False)
            detail = "OCR 已启用：Worker 按需启动（首次复杂解析时自动拉起并预热模型，空闲自动退出）"
            self._set_status("ocr", "lazy", detail)
            return {"action": "lazy"}
        if mode == "background" and self._ocr_background_prewarmed:
            # 后台预热已做过一次：空闲退出后由客户端按需拉起，不再反复常驻拉起
            self._mark_ocr_bg_deferred(False)
            detail = "OCR 后台预热已完成过；Worker 空闲退出后首次解析时按需拉起"
            self._set_status("ocr", "lazy", detail)
            return {"action": "lazy"}
        # background / always_on 都排在界面与知识库之后拉起（避免和 OpenSearch 冷启动抢资源）
        if not self._ocr_background_ready():
            self._mark_ocr_bg_deferred(True)
            detail = (
                "OCR 常驻 Worker 已排队：等待应用启动与知识库就绪后自动拉起…"
                if mode == "always_on"
                else "OCR 后台预热已排队：等待应用启动与知识库就绪后自动拉起…"
            )
            self._set_status("ocr", "lazy", detail)
            return {"action": "deferred"}
        self._mark_ocr_bg_deferred(False)
        # background（时机已到）或 always_on：拉起 Worker
        now = time.monotonic()
        with self._lock:
            if now < self._ocr_fail_until:
                detail = (
                    self.status_for("ocr").get("detail") or "OCR Worker 近期启动失败，冷却中"
                )
                return {"action": "cooldown", "ok": False, "detail": detail}
        try:
            proc = self._spawn_ocr_worker(url)
        except Exception as exc:  # noqa: BLE001 - 缺解释器/脚本转状态
            detail = f"启动 OCR Worker 失败：{exc}"
            logger.warning(detail)
            with self._lock:
                self._ocr_fail_until = time.monotonic() + START_FAIL_COOLDOWN_S
            self._set_status("ocr", "error", detail)
            return {"action": "error", "ok": False, "detail": detail}
        if mode == "background":
            self._ocr_background_prewarmed = True
        detail = (
            "OCR Worker 启动中（常驻模式，首次加载模型约 40–100 秒）…"
            if mode == "always_on"
            else "OCR Worker 后台预热中（首次加载模型约 40–100 秒）…"
        )
        self._set_status("ocr", "starting", detail, pid=getattr(proc, "pid", None))
        return {"action": "started", "pid": getattr(proc, "pid", None)}

    def _mark_ocr_bg_deferred(self, deferred: bool) -> None:
        with self._lock:
            self._ocr_bg_deferred = bool(deferred)

    def stop_ocr_worker(self, reason: str = "disabled") -> dict:
        """停止本进程拉起的 OCR Worker（外部 / 未托管进程不受影响）。"""
        from .rag.paddle_ocr import (
            clear_owned_ocr_worker,
            owned_ocr_worker,
            shared_ocr_token,
        )

        proc = owned_ocr_worker()
        disabled_state = reason in ("ocr_disabled", "disabled")
        if proc is None:
            self._set_status(
                "ocr",
                "disabled" if disabled_state else "stopped",
                "OCR Worker 未运行（外部 / 未托管进程不受影响）",
            )
            return {
                "action": "not_running",
                "ok": True,
                "detail": "未发现本进程拉起的 OCR Worker（外部服务不受影响）",
            }
        pid = getattr(proc, "pid", None)
        logger.info("正在停止本进程拉起的 OCR Worker（pid=%s, reason=%s）", pid, reason)
        url = self._ocr_url().rstrip("/")
        if is_local_url(url):
            try:
                from .network import make_local_client

                token = shared_ocr_token()
                headers = {"X-OCR-Token": token} if token else {}
                with make_local_client(timeout=2.0) as client:
                    client.post(f"{url}/shutdown", headers=headers)
            except Exception:
                # /shutdown 不可用时直接进入强制清理
                pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                else:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception as exc:  # noqa: BLE001
                logger.warning("强制结束 OCR Worker 失败：%s", exc)
        clear_owned_ocr_worker(proc)
        self._set_status(
            "ocr",
            "disabled" if disabled_state else "stopped",
            "OCR Worker 已停止",
        )
        logger.info("OCR Worker 已停止（pid=%s）", pid)
        return {"action": "stopped", "ok": True, "pid": pid}

    # ------------------------------------------------------------------ 本地模型运行时（BGE 嵌入/重排）
    def _local_models_url(self) -> str:
        try:
            info = resolve_local_model_runtime(self.settings, env=self._env)
            return str(info.get("url") or "").strip()
        except Exception:  # noqa: BLE001
            return "http://127.0.0.1:8091"

    def _probe_local_model_runtime(self, url: str | None = None, timeout: float = 1.5) -> dict:
        target = str(url or self._local_models_url() or "").rstrip("/")
        if not target:
            return {"ok": False, "detail": "未配置本地模型运行时地址"}
        try:
            from .network import make_httpx_client, make_local_client

            factory = make_local_client if is_local_url(target) else make_httpx_client
            with factory(timeout=timeout) as client:
                resp = client.get(f"{target}/health")
            if resp.status_code != 200:
                return {"ok": False, "detail": f"HTTP {resp.status_code}"}
            data = resp.json() if resp.content else {}
            ok = isinstance(data, dict) and data.get("status") == "ok"
            return {
                "ok": bool(ok),
                "data": data if isinstance(data, dict) else {},
                "detail": "" if ok else "健康检查未就绪",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": str(exc)[:200]}

    def _spawn_local_model_runtime(self, info: dict) -> subprocess.Popen:
        """拉起知识库扩展声明的本地模型运行时（独立 Python + sentence-transformers）。"""
        python = str(info.get("python") or "").strip()
        script = Path(str(info.get("script") or ""))
        if not python or not Path(python).exists():
            raise FileNotFoundError(
                f"本地模型运行时解释器不可用：{python or '未声明 local_model_runtime_python'}"
            )
        if not script.is_file():
            raise FileNotFoundError(f"本地模型运行时脚本不存在：{script}")
        url = str(info.get("url") or "http://127.0.0.1:8091").strip()
        parsed = urlparse(url)
        host = str(parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"本地模型运行时地址不是本机地址：{url}")
        port = parsed.port or 8091
        log_dir = self._logs_dir()
        env = os.environ.copy()
        for key, value in (info.get("env") or {}).items():
            if isinstance(key, str) and isinstance(value, str):
                env[key] = value
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["LOCAL_MODEL_WORKER_PORT"] = str(port)
        embedding_dir = info.get("embedding_model_dir")
        reranker_dir = info.get("reranker_cache_dir")
        if embedding_dir:
            env["LOCAL_MODEL_WORKER_EMBEDDING_DIR"] = str(embedding_dir)
        if reranker_dir:
            env["LOCAL_MODEL_WORKER_RERANKER_DIR"] = str(reranker_dir)
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        out = open(log_dir / "local_models_worker.log", "ab")
        err = open(log_dir / "local_models_worker.err.log", "ab")
        try:
            proc = subprocess.Popen(
                [
                    python,
                    "-u",
                    str(script),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=str(script.parent),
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
        logger.info("已启动本地模型运行时（pid=%s, port=%s）", proc.pid, port)
        return proc

    def _owned_model_runtime_alive(self) -> bool:
        with self._lock:
            proc = self._models_proc
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:  # noqa: BLE001
            return False

    def ensure_local_model_runtime(self, enabled: bool | None = None) -> dict:
        """按知识库开关确保本地模型运行时（manifest 声明时拉起；外部 URL 复用）。"""
        if enabled is None:
            enabled = capability_enabled("knowledge_base", self.settings)
        with self._lock:
            proc = self._models_proc
            alive = proc is not None and proc.poll() is None
            if proc is not None and not alive:
                self._models_proc = None
                self._models_launching = False
        if not enabled:
            if alive:
                return self.stop_model_runtime(reason="knowledge_base_disabled")
            self._set_status(
                "local_models", "disabled", "知识库未启用：本地模型运行时不启动"
            )
            return {"action": "disabled"}
        try:
            info = resolve_local_model_runtime(self.settings, env=self._env)
        except Exception as exc:  # noqa: BLE001
            info = {"declared": False, "url": "http://127.0.0.1:8091", "explicit_url": False}
            logger.warning("解析本地模型运行时配置失败：%s", exc)
        url = str(info.get("url") or "").strip()
        if info.get("explicit_url") and not info.get("declared"):
            probe = self._probe_local_model_runtime(url)
            if probe.get("ok"):
                self._set_status(
                    "local_models", "running", f"使用外部本地模型运行时：{url}"
                )
                return {"action": "reused", "external": True, "detail": url}
            self._set_status(
                "local_models",
                "external",
                f"配置了外部本地模型运行时但不可达：{probe.get('detail')}",
            )
            return {
                "action": "external",
                "ok": False,
                "detail": probe.get("detail", ""),
            }
        if not info.get("declared"):
            self._set_status(
                "local_models",
                "none",
                "知识库未声明本地模型运行时（使用 API 嵌入/重排或进程内本地模型）",
            )
            return {"action": "none"}
        probe = self._probe_local_model_runtime(url)
        if probe.get("ok"):
            with self._lock:
                self._models_launching = False
            self._set_status("local_models", "running", "本地模型运行时已就绪")
            return {"action": "reused"}
        if alive:
            self._set_status("local_models", "starting", "本地模型运行时启动中…")
            return {"action": "starting"}
        now = time.monotonic()
        with self._lock:
            if now < self._models_fail_until:
                detail = (
                    self.status_for("local_models").get("detail")
                    or "本地模型运行时近期启动失败，冷却中"
                )
                return {"action": "cooldown", "ok": False, "detail": detail}
        try:
            new_proc = self._spawn_local_model_runtime(info)
        except Exception as exc:  # noqa: BLE001
            detail = f"启动本地模型运行时失败：{exc}"
            logger.warning(detail)
            with self._lock:
                self._models_fail_until = time.monotonic() + START_FAIL_COOLDOWN_S
                self._models_launching = False
            self._set_status("local_models", "error", detail)
            return {"action": "error", "ok": False, "detail": detail}
        with self._lock:
            self._models_proc = new_proc
            self._models_launching = True
            self._models_fail_until = 0.0
        self._set_status(
            "local_models",
            "starting",
            "本地模型运行时启动中…",
            pid=getattr(new_proc, "pid", None),
        )
        return {"action": "started", "pid": getattr(new_proc, "pid", None)}

    def wait_for_local_model_runtime(
        self, timeout_s: float = 90.0, interval_s: float = 0.5
    ) -> bool:
        """等待本地模型运行时 HTTP 就绪（BGE 预热前调用，避免冷启动竞态）。

        未声明本地模型运行时（进程内模型 / API）直接返回 True。
        """
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            try:
                info = resolve_local_model_runtime(self.settings, env=self._env)
            except Exception:  # noqa: BLE001
                return True
            if not info.get("declared") and not info.get("explicit_url"):
                return True
            url = str(info.get("url") or "").strip()
            if not url:
                return True
            # 未声明运行时但显式配置了 URL：探一次即可，不等外部服务
            probe_timeout = 1.5 if info.get("declared") else 1.0
            if self._probe_local_model_runtime(url, timeout=probe_timeout).get("ok"):
                return True
            if not info.get("declared"):
                return False
            self.ensure_local_model_runtime(True)
            if time.monotonic() >= deadline:
                return False
            if self._stop_event.wait(max(0.1, interval_s)):
                return False

    def stop_model_runtime(self, reason: str = "disabled") -> dict:
        """停止本进程拉起的本地模型运行时（外部进程不受影响）。"""
        with self._lock:
            proc = self._models_proc
            self._models_proc = None
            self._models_launching = False
        disabled_state = reason in ("knowledge_base_disabled", "disabled")
        if proc is None or proc.poll() is not None:
            self._set_status(
                "local_models",
                "disabled" if disabled_state else "stopped",
                "本地模型运行时未运行",
            )
            return {"action": "not_running", "ok": True}
        pid = getattr(proc, "pid", None)
        logger.info("正在停止本进程拉起的本地模型运行时（pid=%s, reason=%s）", pid, reason)
        try:
            if self._platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception as exc:  # noqa: BLE001
            logger.warning("停止本地模型运行时失败：%s", exc)
        self._set_status(
            "local_models",
            "disabled" if disabled_state else "stopped",
            "本地模型运行时已停止",
        )
        return {"action": "stopped", "ok": True, "pid": pid}

    # ------------------------------------------------------------------ 扩展包变更联动
    def _owned_opensearch_alive(self) -> bool:
        with self._lock:
            proc = self._os_proc
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:
            return False

    def stop_opensearch(self, reason: str = "extension_uninstalled") -> dict:
        """停止本进程拉起的 OpenSearch（外部/共享实例 / 非本进程拉起的进程不受影响）。"""
        with self._lock:
            proc = self._os_proc
        if proc is None or proc.poll() is not None:
            with self._lock:
                self._os_proc = None
            return {
                "action": "not_running",
                "ok": True,
                "detail": "未发现本进程拉起的 OpenSearch（外部/共享服务不受影响）",
            }
        pid = getattr(proc, "pid", None)
        logger.info("正在停止本进程拉起的 OpenSearch（pid=%s, reason=%s）", pid, reason)
        try:
            if self._platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception as exc:  # noqa: BLE001
            logger.warning("停止 OpenSearch 失败：%s", exc)
        with self._lock:
            self._os_proc = None
            self._os_launching = False
        return {"action": "stopped", "ok": True, "pid": pid}

    def handle_extension_event(self, capability_id: str, event: str) -> dict:
        """扩展包安装/升级/卸载后联动：重新探活、拉起或重启自有服务。

        - install：清失败冷却并按开关重新探活/拉起（不常驻的 OCR 保持懒启动语义）；
        - upgrade：先停本进程拉起的旧服务，再按开关拉起/重新探活；
        - uninstall：停本进程拉起的自有服务（外部/共享服务不强杀），标记 uninstalled。
        """
        if not self._enabled or not self._started:
            return {"ok": True, "skipped": True, "reason": "not_supervised"}
        if capability_id not in ("knowledge_base", "ocr"):
            return {"ok": True, "skipped": True, "reason": "unknown_capability"}
        if event == "uninstall":
            if capability_id == "ocr":
                detail = self.stop_ocr_worker(reason="extension_uninstalled")
            else:
                detail = self.stop_opensearch(reason="extension_uninstalled")
                self.stop_model_runtime(reason="extension_uninstalled")
            with self._lock:
                self._os_launching = False
                self._os_fail_until = 0.0
                self._ocr_fail_until = 0.0
                self._models_launching = False
                self._models_fail_until = 0.0
            self._set_status(
                capability_id,
                "uninstalled",
                "扩展已卸载：本地服务已停止（外部/共享服务不受影响）",
            )
            return {"action": "uninstalled", "ok": True, "event": event, "detail": detail}

        if event not in ("install", "upgrade"):
            return {"ok": True, "skipped": True, "reason": "unknown_event"}

        if event == "upgrade":
            if capability_id == "ocr":
                from .rag.paddle_ocr import owned_ocr_worker

                if owned_ocr_worker() is not None:
                    self.stop_ocr_worker(reason="extension_upgraded")
            else:
                if self._owned_opensearch_alive():
                    self.stop_opensearch(reason="extension_upgraded")
                self.stop_model_runtime(reason="extension_upgraded")

        with self._lock:
            if capability_id == "knowledge_base":
                self._os_launching = False
                self._os_fail_until = 0.0
                self._models_launching = False
                self._models_fail_until = 0.0
            else:
                self._ocr_fail_until = 0.0

        if not capability_enabled(capability_id, self.settings):
            self._set_status(
                capability_id,
                "disabled",
                "扩展已安装/更新；当前未启用，不拉起服务",
            )
            return {"action": "disabled", "ok": True, "event": event}
        if capability_id == "knowledge_base":
            result = self.ensure_opensearch(True)
            runtime_result = self.ensure_local_model_runtime(True)
            return {
                "action": result.get("action", "rechecked"),
                "ok": result.get("ok", True),
                "event": event,
                "detail": result.get("detail", ""),
                "local_models": runtime_result,
            }
        if capability_id == "ocr":
            # 安装/升级后重新按启动方式评估（后台预热模式可再预热一次）
            self._ocr_background_prewarmed = False
            self._mark_ocr_bg_deferred(False)
            result = self.ensure_ocr_worker(True)
        return {
            "action": result.get("action", "rechecked"),
            "ok": result.get("ok", True),
            "event": event,
            "detail": result.get("detail", ""),
        }

    # ------------------------------------------------------------------ 开关变更
    def handle_capability_change(self, capability_id: str, enabled: bool) -> dict:
        if not self._enabled or not self._started:
            return {"ok": True, "skipped": True, "reason": "not_supervised"}
        if capability_id == "knowledge_base":
            if enabled:
                result = self.ensure_opensearch(True)
                runtime_result = self.ensure_local_model_runtime(True)
                if isinstance(result, dict):
                    result = dict(result)
                    result["local_models"] = runtime_result
                return result
            self.stop_model_runtime(reason="knowledge_base_disabled")
            self._set_status(
                "knowledge_base",
                "disabled",
                "知识库未启用：OpenSearch 保留运行（不强制停止）",
            )
            return {
                "action": "left_running",
                "ok": True,
                "detail": "关闭知识库不强制停止 OpenSearch",
            }
        if capability_id == "ocr":
            if enabled:
                self._ocr_background_prewarmed = False
                self._mark_ocr_bg_deferred(False)
                return self.ensure_ocr_worker(True)
            return self.stop_ocr_worker(reason="ocr_disabled")
        return {"ok": True, "skipped": True, "reason": "unknown_capability"}


# ---------------------------------------------------------------------- 单例接线
_supervisor: ExtensionSupervisor | None = None
_supervisor_lock = threading.Lock()


def get_supervisor(settings=None) -> ExtensionSupervisor:
    global _supervisor
    with _supervisor_lock:
        if _supervisor is None:
            _supervisor = ExtensionSupervisor(settings)
        return _supervisor


def get_supervisor_if_started() -> ExtensionSupervisor | None:
    with _supervisor_lock:
        sup = _supervisor
    if sup is not None and sup.enabled and sup.started:
        return sup
    return None


def start_supervisor(settings=None) -> ExtensionSupervisor | None:
    """lifespan 调用：未关闭自动编排时启动全局 Supervisor（后台线程 reconcile）。"""
    if not supervision_enabled():
        logger.info(
            "扩展服务自动编排已关闭（ZHIWEN_SUPERVISE_EXTENSIONS=0 或容器环境），由外部编排负责"
        )
        return None
    sup = get_supervisor(settings)
    if not sup.enabled:
        return None
    sup.start()
    return sup


def stop_supervisor() -> None:
    global _supervisor
    with _supervisor_lock:
        sup = _supervisor
    if sup is not None:
        sup.stop()


def supervisor_view(capability_id: str) -> dict:
    sup = get_supervisor_if_started()
    if sup is None:
        return {}
    return sup.status_for(capability_id)


def notify_capability_changed(
    capability_id: str, enabled: bool, settings=None
) -> dict:
    """PUT /api/capabilities/{id} 保存后调用：让 Supervisor 即时拉起 / 停止对应服务。"""
    sup = get_supervisor_if_started()
    if sup is None:
        return {"ok": True, "skipped": True, "reason": "not_supervised"}
    try:
        return sup.handle_capability_change(capability_id, bool(enabled))
    except Exception as exc:  # noqa: BLE001 - 服务编排失败不能拖垮开关保存
        logger.warning("扩展服务编排失败（%s=%s）：%s", capability_id, enabled, exc)
        return {"ok": False, "action": "error", "detail": str(exc)[:200]}


def notify_extension_changed(
    capability_id: str, event: str, settings=None
) -> dict:
    """扩展安装/升级/卸载后调用：让已启动的 Supervisor 重新探活/拉起/停止服务。"""
    sup = get_supervisor_if_started()
    if sup is None:
        return {"ok": True, "skipped": True, "reason": "not_supervised"}
    try:
        return sup.handle_extension_event(capability_id, event)
    except Exception as exc:  # noqa: BLE001 - 服务编排失败不能拖垮扩展管理请求
        logger.warning("扩展变更编排失败（%s %s）：%s", capability_id, event, exc)
        return {"ok": False, "action": "error", "detail": str(exc)[:200]}

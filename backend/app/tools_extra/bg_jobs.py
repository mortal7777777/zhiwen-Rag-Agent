"""后台任务（bash_background / bash_output / bash_kill）：进程、日志、增量读取与清理。"""

from __future__ import annotations

import atexit
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from langchain_core.tools import BaseTool, StructuredTool

from ..runtime_config import effective
from .common import _atomic_write, _bash_argv, _kill_process_tree, _resolve_workspace, _safe_path, _truncate, command_allowed

logger = logging.getLogger(__name__)


_BG_LOCK = threading.Lock()


_BG_JOBS: dict[str, "_BgJob"] = {}


_BG_MAX_TOTAL = 10


_BG_MAX_PER_CONV = 3


_BG_DEFAULT_MAX_S = 1800   # 默认单任务 30 分钟


_BG_MAX_ALLOWED_S = 21600  # 单任务上限 6 小时（RAGAS 等长评测）


_BG_RETAIN_S = 3600        # 已结束任务保留 1 小时供读取


_BG_MAX_LOG_BYTES = 8 * 1024 * 1024


_BG_MAX_POLL_BYTES = 16000


_BG_MAX_WAIT_MS = 30000


# 进程退出中：watcher 不再把终态写成 killed（交给下次启动对账标 interrupted/backend_restart）
_BG_SHUTTING_DOWN = False


def _proc_svc():
    from .. import session_processes

    return session_processes


def _start_watcher(job_id: str, proc: subprocess.Popen) -> None:
    """等待进程结束并同步终态到 session_processes（模型之后读 bash_output 再转 delivered）。"""

    def _watch() -> None:
        try:
            proc.wait()
        except Exception:
            return
        if _BG_SHUTTING_DOWN:
            return
        with _BG_LOCK:
            job = _BG_JOBS.get(job_id)
            if job is None or job.proc is not proc:
                return
            status = job.status
            rc = proc.poll()
            duration_ms = int(max(0.0, time.time() - job.started) * 1000)
        if status == "running":
            return
        try:
            _proc_svc().sync_bash_bg_terminal(
                job_id,
                tool_status=status,
                exit_code=rc,
                delivered=False,
                duration_ms=duration_ms,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("后台任务 watcher 落表失败：%s", exc)

    threading.Thread(
        target=_watch, daemon=True, name=f"bg-watch-{job_id}"
    ).start()


@dataclass
class _BgJob:
    id: str
    conv_id: int
    command: str
    proc: subprocess.Popen
    log_path: Path
    started: float
    max_seconds: int = _BG_DEFAULT_MAX_S
    offset: int = 0
    killed: bool = False
    timed_out: bool = False
    cwd: str = ""

    @property
    def status(self) -> str:
        rc = self.proc.poll()
        if rc is None:
            # 终止信号已发出：立即对外报告 killed/timeout。SIGKILL 后到 wait 回收之间
            # 存在短暂窗口，若这段时间仍报 running，bash_kill 的调用方会误以为没杀掉
            # （CI Linux 上实测 race）：这里以标志位为准，exit_code 仍由 poll 提供。
            if self.killed:
                return "killed"
            if self.timed_out:
                return "timeout"
            return "running"
        if self.timed_out:
            return "timeout"
        if self.killed:
            return "killed"
        return "exited"


def _bg_cleanup_locked() -> None:
    """清掉过期任务；超长运行的任务直接杀。调用方必须持有 _BG_LOCK。"""
    now = time.time()
    for jid, job in list(_BG_JOBS.items()):
        age = now - job.started
        if job.proc.poll() is None and age > job.max_seconds:
            job.timed_out = True
            _kill_process_tree(job.proc)
        if job.proc.poll() is not None and age > _BG_RETAIN_S:
            try:
                keep_pending = _BG_SHUTTING_DOWN is False and _proc_svc().bg_log_still_needed(jid)
            except Exception:
                keep_pending = False
            if not keep_pending:
                try:
                    job.log_path.unlink()
                except OSError:
                    pass
            _BG_JOBS.pop(jid, None)


def _bg_clamp_seconds(value) -> int:
    try:
        seconds = int(value or _BG_DEFAULT_MAX_S)
    except (TypeError, ValueError):
        seconds = _BG_DEFAULT_MAX_S
    return max(1, min(_BG_MAX_ALLOWED_S, seconds))


def _bg_permission_check(
    settings,
    command: str,
    cwd: str,
    project_dir: str | None,
    conv_id: int | None,
) -> dict | None:
    """后台任务启动前的统一权限判定（权限模型 v2 · Phase 2）。

    与主 tools 节点共用同一 PermissionEngine / 策略快照：能力（exec）、模式
    （readonly/plan_only 拦截）、规则、工作区信任、T0/T2/T3 与策略快照继承。
    经 tools 节点审批/放行的调用（当前线程已授权上下文匹配）直接放行；
    未经审批的直接调用遇到 ask/deny 一律拒绝（后台任务不弹卡，不静默执行）。
    返回 None = 允许；否则返回拒绝结果 dict。
    """
    from ..permission.audit import record_decision
    from ..permission.engine import (
        PermissionEngine,
        PolicyContext,
        build_policy_snapshot,
        get_current_snapshot,
        is_call_authorized,
    )

    workspace = _resolve_workspace(settings, project_dir)
    snapshot = get_current_snapshot()
    if not isinstance(snapshot, dict) or not snapshot.get("mode"):
        snapshot = build_policy_snapshot(
            settings,
            workspace=workspace,
            conversation_id=conv_id,
            plan_only=bool(getattr(settings, "plan_only", False)),
        )
    else:
        snapshot = dict(snapshot)
    plan_only = bool(snapshot.get("plan_only"))
    engine = PermissionEngine(settings, snapshot)
    try:
        decision = engine.evaluate(
            PolicyContext(
                tool="bash_background",
                args={"command": command, "cwd": cwd},
                settings=settings,
                workspace=workspace,
                snapshot=snapshot,
                plan_only=plan_only,
                conversation_id=conv_id,
            )
        )
    except Exception as exc:  # noqa: BLE001 - 判定失败按拒绝处理（fail-closed）
        logger.warning("后台任务权限判定失败：%s", exc)
        return {
            "error": f"后台任务未启动：权限判定失败（{exc}）",
            "summary": "后台任务被权限策略拦截",
            "permission": "denied",
        }
    if decision.outcome == "allow":
        return None
    if decision.outcome == "ask" and is_call_authorized(
        "bash_background", {"command": command, "cwd": cwd}
    ):
        return None
    reason = decision.reason or (
        "需要人工确认后才能启动后台任务"
        if decision.outcome == "ask"
        else "该后台命令被权限策略拒绝"
    )
    try:
        record_decision(
            settings,
            tool="bash_background",
            decision="deny" if decision.outcome == "deny" else "ask",
            policy_source=decision.policy_source,
            risk=decision.risk,
            reason=reason,
            conversation_id=conv_id,
            args={"command": command, "cwd": cwd},
            extra={
                "capability": decision.capability,
                "reason_code": decision.reason_code,
            },
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响拒绝
        pass
    permission = (
        "readonly_denied"
        if decision.policy_source == "readonly_mode"
        else "plan_only"
        if decision.policy_source == "plan_only"
        else "denied"
        if decision.outcome == "deny"
        else "needs_approval"
    )
    return {
        "error": f"后台任务未启动：{reason}",
        "summary": "后台任务被权限策略拦截",
        "permission": permission,
        "policy_source": decision.policy_source,
        "reason_code": decision.reason_code,
    }


def _bg_start(
    settings,
    command: str,
    cwd: str,
    project_dir: str | None,
    sandbox_override: str | None,
    conv_id: int | None,
    max_seconds: int = _BG_DEFAULT_MAX_S,
) -> dict:
    command = (command or "").strip()
    max_seconds = _bg_clamp_seconds(max_seconds)
    if not command:
        return {"error": "命令不能为空", "summary": "后台命令不能为空"}
    if conv_id is None:
        return {"error": "后台任务需要已有会话", "summary": "后台任务需要已有会话"}
    blocked = _bg_permission_check(settings, command, cwd, project_dir, conv_id)
    if blocked is not None:
        return blocked
    sandbox = str(
        sandbox_override
        if sandbox_override is not None
        else effective(settings, "command_sandbox") or "subprocess"
    ).strip().lower()
    if sandbox == "docker":
        return {
            "error": "后台任务暂不支持 docker 沙箱，请用前台 bash 或切换到 subprocess",
            "summary": "docker 沙箱不支持后台任务",
        }
    workspace = _resolve_workspace(settings, project_dir)
    workdir = workspace if not cwd else _safe_path(workspace, cwd)
    with _BG_LOCK:
        _bg_cleanup_locked()
        running = sum(
            1
            for j in _BG_JOBS.values()
            if j.conv_id == conv_id and j.proc.poll() is None
        )
        if running >= _BG_MAX_PER_CONV:
            return {
                "error": f"当前会话已有 {running} 个后台任务在跑（上限 {_BG_MAX_PER_CONV}）",
                "summary": "后台任务数量已达上限",
            }
        if len(_BG_JOBS) >= _BG_MAX_TOTAL:
            exited = sorted(
                (j for j in _BG_JOBS.values() if j.proc.poll() is not None),
                key=lambda j: j.started,
            )
            for job in exited[: max(1, len(_BG_JOBS) - _BG_MAX_TOTAL + 1)]:
                try:
                    job.log_path.unlink()
                except OSError:
                    pass
                _BG_JOBS.pop(job.id, None)
            if len(_BG_JOBS) >= _BG_MAX_TOTAL:
                return {
                    "error": f"后台任务总数已达上限 {_BG_MAX_TOTAL}",
                    "summary": "后台任务总数已达上限",
                }
        jid = uuid.uuid4().hex[:12]
        root = Path(settings.meta_dir) / "background_jobs"
        root.mkdir(parents=True, exist_ok=True)
        log_path = root / f"{jid}.log"
        log_path.write_bytes(b"")
        argv = _bash_argv(command, settings)
        log = open(log_path, "wb")
        try:
            from ..permission.env import build_subprocess_env

            proc = subprocess.Popen(
                argv if argv else command,
                shell=argv is None,
                cwd=workdir,
                env=build_subprocess_env(),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    if os.name == "nt"
                    else 0
                ),
            )
        except Exception as exc:  # noqa: BLE001
            try:
                log_path.unlink()
            except OSError:
                pass
            return {"error": str(exc), "summary": f"后台任务启动失败：{exc}"}
        finally:
            log.close()
        started_at = time.time()
        _BG_JOBS[jid] = _BgJob(
            id=jid,
            conv_id=conv_id,
            command=command,
            proc=proc,
            log_path=log_path,
            started=started_at,
            max_seconds=max_seconds,
            cwd=str(workdir),
        )
    try:
        _proc_svc().sync_bash_bg_start(
            job_id=jid,
            conv_id=conv_id,
            command=command,
            cwd=str(workdir),
            pid=proc.pid,
            log_path=log_path,
            started_at=started_at,
            max_seconds=max_seconds,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("后台任务登记落表失败：%s", exc)
    _start_watcher(jid, proc)
    timer = threading.Timer(max_seconds, _bg_expire, args=(jid,))
    timer.daemon = True
    timer.start()
    return {
        "job_id": jid,
        "status": "running",
        "pid": proc.pid,
        "command": command,
        "cwd": str(workdir),
        "summary": f"后台任务已启动（{jid}，PID {proc.pid}）",
        "hint": (
            "用 bash_output 轮询新增输出（wait_ms 最多 30000）；"
            f"bash_kill 终止；本任务上限 {max_seconds}s"
        ),
    }


def _bg_register_existing(
    conv_id: int | None,
    job_id: str,
    command: str,
    proc: subprocess.Popen,
    log_path: Path,
    started: float,
    offset: int = 0,
    max_seconds: int = _BG_DEFAULT_MAX_S,
    cwd: str = "",
) -> str | None:
    """把已存在的进程（前台超时）登记为后台任务；超限返回 None。"""
    if conv_id is None:
        return None
    max_seconds = _bg_clamp_seconds(max_seconds)
    with _BG_LOCK:
        _bg_cleanup_locked()
        running = sum(
            1
            for j in _BG_JOBS.values()
            if j.conv_id == conv_id and j.proc.poll() is None
        )
        if running >= _BG_MAX_PER_CONV or len(_BG_JOBS) >= _BG_MAX_TOTAL:
            return None
        if job_id in _BG_JOBS:
            return None
        _BG_JOBS[job_id] = _BgJob(
            id=job_id,
            conv_id=conv_id,
            command=command,
            proc=proc,
            log_path=log_path,
            started=started,
            max_seconds=max_seconds,
            offset=max(0, int(offset or 0)),
            cwd=str(cwd or ""),
        )
    try:
        _proc_svc().sync_bash_bg_start(
            job_id=job_id,
            conv_id=conv_id,
            command=command,
            cwd=str(cwd or ""),
            pid=proc.pid,
            log_path=log_path,
            started_at=started,
            max_seconds=max_seconds,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("后台任务登记落表失败：%s", exc)
    _start_watcher(job_id, proc)
    timer = threading.Timer(max_seconds, _bg_expire, args=(job_id,))
    timer.daemon = True
    timer.start()
    return job_id


def _bg_read(conv_id: int | None, job_id: str, wait_ms: int = 0) -> dict:
    job_id = str(job_id or "").strip()
    try:
        wait_ms = max(0, min(int(wait_ms or 0), _BG_MAX_WAIT_MS))
    except (TypeError, ValueError):
        wait_ms = 0
    with _BG_LOCK:
        _bg_cleanup_locked()
        job = _BG_JOBS.get(job_id)
        if job is None or job.conv_id != conv_id:
            return {"error": "后台任务不存在或不属于当前会话", "summary": "后台任务不存在"}
    deadline = time.time() + wait_ms / 1000
    while wait_ms and time.time() < deadline and job.proc.poll() is None:
        try:
            if job.log_path.stat().st_size > job.offset:
                break
        except OSError:
            break
        time.sleep(0.1)

    with _BG_LOCK:
        _bg_cleanup_locked()
        job = _BG_JOBS.get(job_id)
        if job is None or job.conv_id != conv_id:
            return {"error": "后台任务不存在或不属于当前会话", "summary": "后台任务不存在"}
        try:
            size = job.log_path.stat().st_size
        except OSError:
            size = job.offset
        if size > _BG_MAX_LOG_BYTES:
            job.timed_out = True
            _kill_process_tree(job.proc)
            oversized_error = (
                f"后台任务输出超过 {_BG_MAX_LOG_BYTES // (1024 * 1024)}MB，已终止"
            )
            try:
                _proc_svc().sync_bash_bg_terminal(
                    job_id,
                    tool_status="timeout",
                    exit_code=job.proc.poll(),
                    error=oversized_error,
                    delivered=True,
                    duration_ms=int(max(0.0, time.time() - job.started) * 1000),
                )
            except Exception:
                pass
            return {
                "job_id": job_id,
                "status": "timeout",
                "error": oversized_error,
                "summary": "后台任务输出过大已终止",
            }
        output = ""
        if size > job.offset:
            try:
                with open(job.log_path, "rb") as f:
                    f.seek(job.offset)
                    chunk = f.read(_BG_MAX_POLL_BYTES)
                job.offset += len(chunk)
                output = chunk.decode("utf-8", errors="replace")
            except OSError as exc:
                output = f"[读取输出失败：{exc}]"
        status = job.status
        rc = job.proc.poll()
        has_more = size > job.offset
        elapsed = round(time.time() - job.started, 1)
        exact_duration_ms = int(max(0.0, time.time() - job.started) * 1000)
    if status != "running":
        # 模型已从 bash_output 读到终态 → 通知标记 delivered，不再进 D 块
        try:
            _proc_svc().sync_bash_bg_terminal(
                job_id,
                tool_status=status,
                exit_code=rc,
                delivered=True,
                duration_ms=exact_duration_ms,
            )
        except Exception:
            pass
    if status == "running":
        summary = f"后台任务运行中（已 {elapsed}s）"
        if not output:
            summary += "，暂无新输出"
    elif status == "exited":
        summary = f"后台任务已结束（exit={rc}，{elapsed}s）"
    elif status == "killed":
        summary = f"后台任务已终止（{elapsed}s）"
    else:
        summary = f"后台任务超时（>{job.max_seconds}s）已终止"
    return {
        "job_id": job_id,
        "status": status,
        "exit_code": rc,
        "elapsed_s": elapsed,
        "output": output,
        "has_more": has_more,
        "summary": summary,
        "hint": "还有更多输出，请再次调用 bash_output" if has_more else "",
    }


def _bg_kill(conv_id: int | None, job_id: str) -> dict:
    job_id = str(job_id or "").strip()
    with _BG_LOCK:
        _bg_cleanup_locked()
        job = _BG_JOBS.get(job_id)
        if job is None or job.conv_id != conv_id:
            return {"error": "后台任务不存在或不属于当前会话", "summary": "后台任务不存在"}
        if job.proc.poll() is None:
            job.killed = True
            _kill_process_tree(job.proc)
        rc = job.proc.poll()
        status = job.status
        elapsed = round(time.time() - job.started, 1)
        duration_ms = int(max(0.0, time.time() - job.started) * 1000)
    if status != "running":
        try:
            _proc_svc().sync_bash_bg_terminal(
                job_id,
                tool_status=status,
                exit_code=rc,
                delivered=False,
                duration_ms=duration_ms,
            )
        except Exception:
            pass
    return {
        "job_id": job_id,
        "status": status,
        "exit_code": rc,
        "elapsed_s": elapsed,
        "summary": f"后台任务已终止（{elapsed}s）" if status != "running" else "已发送终止信号",
    }


def _bg_expire(job_id: str) -> None:
    """单任务寿命兜底：即使模型不再轮询，也按时杀掉防孤儿。"""
    status = None
    rc = None
    duration_ms = 0
    with _BG_LOCK:
        job = _BG_JOBS.get(job_id)
        if job is not None:
            if job.proc.poll() is None:
                job.timed_out = True
                _kill_process_tree(job.proc)
            status = job.status
            rc = job.proc.poll()
            duration_ms = int(max(0.0, time.time() - job.started) * 1000)
    if status and status != "running" and not _BG_SHUTTING_DOWN:
        try:
            _proc_svc().sync_bash_bg_terminal(
                job_id,
                tool_status=status,
                exit_code=rc,
                delivered=False,
                duration_ms=duration_ms,
            )
        except Exception:
            pass


def _bg_kill_all() -> None:
    global _BG_SHUTTING_DOWN
    _BG_SHUTTING_DOWN = True
    with _BG_LOCK:
        jobs = list(_BG_JOBS.values())
    for job in jobs:
        if job.proc.poll() is None:
            job.killed = True
            _kill_process_tree(job.proc)


def make_background_tools(
    settings,
    project_dir: str | None,
    sandbox_override: str | None,
    conv_id: int | None,
) -> list[BaseTool]:
    """后台任务三件套：启动 / 增量读取 / 终止（仅已有会话）。"""
    if conv_id is None:
        return []

    def _start(
        command: str, cwd: str = "", max_seconds: int = _BG_DEFAULT_MAX_S
    ) -> dict:
        return _bg_start(
            settings,
            command,
            cwd,
            project_dir,
            sandbox_override,
            conv_id,
            max_seconds,
        )

    def _output(job_id: str, wait_ms: int = 0) -> dict:
        return _bg_read(conv_id, job_id, wait_ms)

    def _kill(job_id: str) -> dict:
        return _bg_kill(conv_id, job_id)

    return [
        StructuredTool.from_function(
            func=_start,
            name="bash_background",
            description=(
                "后台执行 shell 命令，立即返回 job_id；适合服务、构建、长测试等"
                "前台会超时的任务。之后用 bash_output 轮询新增输出、bash_kill 终止。"
                "max_seconds 默认 1800，最大 21600（RAGAS/全量评测建议传 7200）。"
                "仅 subprocess 沙箱；需要已有会话。"
                "敏感操作：默认请求用户确认，命中命令白名单自动放行。"
            ),
            args_schema=None,
        ),
        StructuredTool.from_function(
            func=_output,
            name="bash_output",
            description=(
                "读取后台任务的新增输出，返回 status（running/exited/timeout/killed）、"
                "exit_code、elapsed_s、output、has_more。wait_ms 可等待最多 30000ms；"
                "任务未结束时反复调用即可持续监控。"
            ),
            args_schema=None,
        ),
        StructuredTool.from_function(
            func=_kill,
            name="bash_kill",
            description="终止指定后台任务（杀进程树）；任务已结束时返回最终状态。",
            args_schema=None,
        ),
    ]


atexit.register(_bg_kill_all)

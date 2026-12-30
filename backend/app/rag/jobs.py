"""索引任务持久化：重建/增量入库/单文件重解析的作业状态。

为什么不用 Redis/Celery：
- 单用户单进程，同一时刻只有一个索引任务；
- 需要的是"重启后知道上次任务死在哪儿"，不是分布式调度。

状态写入 META_DIR/jobs.json（与 manifest/ocr_cache 同卷，会随备份一起走），
原子替换；启动时把遗留的 running 标记为 interrupted，前端/接口可展示并重试。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

JOBS_VERSION = 1
DEFAULT_MAX_JOBS = 50


class JobCancelled(BaseException):
    """用户取消索引任务（协作式取消信号，沿解析/嵌入循环向上传播）。

    继承 BaseException 而非 Exception：loader 里大量 ``except Exception`` 是
    “解析失败回退原生/VLM”的容错分支，取消若落进去会变成"回退继续解析"，
    取消延迟被无限放大。BaseException 只被显式的 ``except JobCancelled``
    （或 finally）处理，任务线程顶层负责收尾。
    """


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class IndexJobStore:
    """线程安全的作业记录（单进程内一个实例）。"""

    def __init__(self, meta_dir: Path, max_jobs: int = DEFAULT_MAX_JOBS) -> None:
        self.meta_dir = Path(meta_dir)
        self.path = self.meta_dir / "jobs.json"
        self.max_jobs = max(1, int(max_jobs))
        self._lock = threading.RLock()
        self._jobs: list[dict[str, Any]] = self._load()
        # 仅内存：取消信号只对当前进程内正在跑的任务有效；进程重启后任务
        # 会被 mark_interrupted 收编，事件随之清空。
        self._cancel_events: dict[str, threading.Event] = {}

    # ---------------- 读写 ----------------

    def _load(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception as exc:  # noqa: BLE001 - 坏文件不能拖垮启动
            logger.warning("读取任务账本失败，已备份并重建：%s", exc)
            try:
                self.path.replace(
                    self.path.with_name(f"{self.path.name}.bad-{int(time.time())}")
                )
            except OSError:
                pass
            return []
        jobs = data.get("jobs") if isinstance(data, dict) else data
        if not isinstance(jobs, list):
            return []
        return [j for j in jobs if isinstance(j, dict)][: self.max_jobs]

    def _save(self) -> None:
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": JOBS_VERSION, "jobs": self._jobs}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.path)

    def _find(self, job_id: str) -> dict[str, Any] | None:
        for job in self._jobs:
            if job.get("id") == job_id:
                return job
        return None

    # ---------------- 对外 API ----------------

    def start(
        self,
        kind: str,
        *,
        note: str = "",
        stats: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """创建 running 作业并返回副本。"""
        with self._lock:
            now = _now()
            job = {
                "id": f"{kind}-{uuid.uuid4().hex[:8]}",
                "kind": kind,
                "status": "running",
                "phase": "queued",
                "progress": {},
                "note": note,
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
                "error": None,
                "stats": dict(stats or {}),
            }
            self._jobs.insert(0, job)
            dropped = self._jobs[self.max_jobs :]
            self._jobs = self._jobs[: self.max_jobs]
            for old in dropped:
                self._cancel_events.pop(old.get("id"), None)
            self._save()
            return dict(job)

    def update(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        """更新字段；progress/stats 做浅合并，其余覆盖。"""
        with self._lock:
            job = self._find(job_id)
            if job is None:
                return None
            for key, value in fields.items():
                if key in ("progress", "stats") and isinstance(value, dict):
                    merged = dict(job.get(key) or {})
                    merged.update(value)
                    job[key] = merged
                else:
                    job[key] = value
            job["updated_at"] = _now()
            self._save()
            return dict(job)

    def finish(
        self,
        job_id: str,
        status: str = "succeeded",
        *,
        error: str | None = None,
        stats: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        result = self.update(
            job_id,
            status=status,
            phase=status,
            finished_at=_now(),
            error=error,
            stats=stats or {},
        )
        with self._lock:
            self._cancel_events.pop(job_id, None)
        return result

    def request_cancel(self, job_id: str) -> dict[str, Any] | None:
        """请求取消 running 作业：设置内存事件，phase 立即显示 canceling。

        返回 None=任务不存在；ok=False 表示已结束（无法取消）；调用方负责
        把 HTTP 状态映射成 404/409。实际停止由任务循环的下一个检查点完成。
        """
        with self._lock:
            job = self._find(job_id)
            if job is None:
                return None
            if job.get("status") != "running":
                return {"ok": False, "reason": "not_running", "job": dict(job)}
            self._cancel_events.setdefault(job_id, threading.Event()).set()
            job["cancel_requested"] = True
            job["phase"] = "canceling"
            job["updated_at"] = _now()
            self._save()
            return {"ok": True, "job": dict(job)}

    def is_cancel_requested(self, job_id: str) -> bool:
        with self._lock:
            event = self._cancel_events.get(job_id)
            return bool(event and event.is_set())

    def delete(self, job_id: str) -> dict[str, Any] | None:
        """删除一条已结束的任务记录。

        None=不存在；ok=False 表示仍在运行（先取消或等结束）；成功返回被删记录。
        运行中的任务不允许删——前端历史抽屉还要靠它显示进度并支持取消。
        """
        with self._lock:
            job = self._find(job_id)
            if job is None:
                return None
            if job.get("status") == "running":
                return {"ok": False, "reason": "running", "job": dict(job)}
            self._jobs = [j for j in self._jobs if j.get("id") != job_id]
            self._cancel_events.pop(job_id, None)
            self._save()
            return {"ok": True, "deleted": dict(job)}

    def clear_finished(self) -> dict[str, Any]:
        """清空所有已结束的任务记录，保留运行中的任务（含 canceling）。"""
        with self._lock:
            kept = [j for j in self._jobs if j.get("status") == "running"]
            removed = len(self._jobs) - len(kept)
            self._jobs = kept
            running_ids = {j.get("id") for j in kept}
            for job_id in list(self._cancel_events):
                if job_id not in running_ids:
                    self._cancel_events.pop(job_id, None)
            if removed:
                self._save()
            return {"ok": True, "deleted": removed, "kept_running": len(kept)}

    def mark_interrupted(self) -> list[dict[str, Any]]:
        """启动对账：上次进程遗留的 running 全部标记为 interrupted。"""
        with self._lock:
            changed: list[dict[str, Any]] = []
            now = _now()
            for job in self._jobs:
                if job.get("status") != "running":
                    continue
                job.update(
                    status="interrupted",
                    phase="interrupted",
                    finished_at=now,
                    updated_at=now,
                    error="进程重启，任务被中断（可重新发起）",
                )
                self._cancel_events.pop(job.get("id"), None)
                changed.append(dict(job))
            if changed:
                self._save()
            return changed

    def list(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(j) for j in self._jobs[: max(0, int(limit))]]

    def latest(self, kind: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            for job in self._jobs:
                if kind is None or job.get("kind") == kind:
                    return dict(job)
            return None

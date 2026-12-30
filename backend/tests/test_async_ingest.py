"""后台增量索引（start_background_ingest / ingest_state）状态机测试。

不依赖 OpenSearch / GPU：_run_ensure_index_locked 被替换为可控假实现，
只验证线程编排与状态流转（rerun 补跑 / 重建互斥 / 解析器守卫）。
"""

from __future__ import annotations

import io
import json
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.rag.loader import PARSE_SCHEMA_VERSION
from app.rag.service import IndexRebuildInProgress, RAGService
from app.rag.store import OpenSearchStore

# 复用文档 API 测试的应用夹具（TestClient + 假 repo + stub 服务）
from test_documents_versions_api import app_env  # noqa: F401


@pytest.fixture()
def service(tmp_path, monkeypatch):
    # 本文件只测线程编排，不连真实 OpenSearch；收尾 stats 的 doc_count 用本地假值。
    monkeypatch.setattr(OpenSearchStore, "doc_count", lambda self: 0)
    settings = Settings(data_dir=tmp_path / "data", meta_dir=tmp_path / "meta")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    svc = RAGService(settings)
    counter = {"runs": 0}
    lock = threading.Lock()

    def _fake_locked(force_rebuild: bool = False):
        with lock:
            counter["runs"] += 1

    svc._run_ensure_index_locked = _fake_locked  # type: ignore[method-assign]
    svc._ingest_counter = counter
    return svc


def _join(svc: RAGService) -> None:
    thread = svc._ingest_thread
    if thread is not None:
        thread.join(timeout=5)


def test_ingest_state_initial(service):
    st = service.ingest_state()
    assert st == {
        "running": False,
        "reason": None,
        "started_at": None,
        "finished_at": None,
        "error": None,
        "job_id": None,
    }


def test_start_runs_in_background_and_finishes(service):
    result = service.start_background_ingest("upload")
    assert result["started"] is True
    assert result["reason"] == "upload"
    _join(service)
    st = service.ingest_state()
    assert st["running"] is False
    assert st["finished_at"] is not None
    assert st["error"] is None
    assert service._ingest_counter["runs"] == 1


def test_rerun_while_running_picks_up_new_files(service):
    """第一轮跑的过程中又有新文件落盘：already_running → rerun 补跑一轮。"""
    entered = threading.Event()
    release = threading.Event()

    def _blocking_run(force_rebuild: bool = False):
        entered.set()
        release.wait(5)

    service._run_ensure_index_locked = _blocking_run  # type: ignore[method-assign]
    service.start_background_ingest("upload")
    assert entered.wait(5)

    second = service.start_background_ingest("upload")
    assert second["started"] is False
    assert second["skip_reason"] == "already_running"

    release.set()
    _join(service)
    st = service.ingest_state()
    assert st["running"] is False
    assert st["finished_at"] is not None


def test_start_returns_busy_when_rebuild_running(service):
    service._rebuild_state["running"] = True
    result = service.start_background_ingest("upload")
    assert result["started"] is False
    assert result["skip_reason"] == "index_busy"
    assert service._ingest_thread is None


def test_parse_upgrade_pending_skips_ingest(service):
    """解析器版本与账本不一致：后台线程不硬来（需先显式全量重建）。"""
    manifest_path = service._manifest_file()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps({"parse_version": "ancient-v0", "files": {}}), encoding="utf-8"
    )
    result = service.start_background_ingest("upload")
    assert result["started"] is True
    _join(service)
    st = service.ingest_state()
    assert st["running"] is False
    assert st["error"] is None
    assert "解析器待重建" in (st.get("note") or "")
    assert service._ingest_counter["runs"] == 0
    assert manifest_path.read_text(encoding="utf-8")  # 账本未被改动


def test_error_recorded_not_raised(service):
    def _boom(force_rebuild: bool = False):
        raise RuntimeError("OpenSearch 不可达")

    service._run_ensure_index_locked = _boom  # type: ignore[method-assign]
    service.start_background_ingest("upload")
    _join(service)
    st = service.ingest_state()
    assert st["running"] is False
    assert "RuntimeError" in (st["error"] or "")
    assert st["finished_at"] is not None


def test_index_health_exposes_ingest_state(app_env):
    """GET /api/index/health 携带 ingest 字段（前端轮询进度的数据源）。"""
    # 避免真实 Paddle 客户端探测 8090 端口
    app_env.service._paddle_ocr = SimpleNamespace(
        available=lambda: False, base_url="http://127.0.0.1:8090", last_error=""
    )
    app_env.service._ingest_state.update(
        running=True, reason="upload", started_at=datetime.now().isoformat(timespec="seconds")
    )
    resp = app_env.client.get("/index/health")
    assert resp.status_code == 200
    ingest = resp.json()["ingest"]
    assert ingest["running"] is True
    assert ingest["reason"] == "upload"


def test_cancel_ingest_marks_cancelled(service):
    """取消请求在任务线程的下一个检查点生效：状态 cancelled、state.error=用户取消。"""
    entered = threading.Event()
    release = threading.Event()
    holder = {}

    def _blocking(force_rebuild: bool = False):
        holder["job_id"] = service._ingest_state.get("job_id")
        entered.set()
        release.wait(5)
        service._check_cancelled(holder["job_id"])

    service._run_ensure_index_locked = _blocking  # type: ignore[method-assign]
    service.start_background_ingest("upload")
    assert entered.wait(5)

    result = service.cancel_job(holder["job_id"])
    assert result is not None and result["ok"] is True
    release.set()
    _join(service)

    st = service.ingest_state()
    assert st["running"] is False
    assert st["error"] == "用户取消"
    job = next(j for j in service.list_jobs(10) if j["id"] == holder["job_id"])
    assert job["status"] == "cancelled"
    assert job["finished_at"]


def test_cancel_rebuild_marks_cancelled(service):
    entered = threading.Event()
    release = threading.Event()
    holder = {}

    def _blocking(force: bool = False):
        holder["job_id"] = service._rebuild_state.get("job_id")
        entered.set()
        release.wait(5)
        service._check_cancelled(holder["job_id"])

    service._run_ensure_index = _blocking  # type: ignore[method-assign]
    result = service.start_background_rebuild()
    assert result["started"] is True
    assert entered.wait(5)

    assert service.cancel_job(holder["job_id"])["ok"] is True
    release.set()
    service._rebuild_thread.join(timeout=5)

    state = service.rebuild_state()
    assert state["running"] is False
    assert state["error"] == "用户取消"
    job = next(j for j in service.list_jobs(10) if j["id"] == holder["job_id"])
    assert job["status"] == "cancelled"


def _upload(filename: str, content: bytes):
    """构造内存 UploadFile（add_documents 的入参形态）。"""
    from fastapi import UploadFile

    return UploadFile(file=io.BytesIO(content), filename=filename)


def test_deferred_upload_not_blocked_by_running_ingest(service):
    """回归（2026-12-09）：后台入库持 index_lock 时，async_ingest 上传仍能落盘。

    修复前延迟路径也抢 index_lock，等 5 秒抛 IndexRebuildInProgress →
    409「索引维护繁忙」，一本大书入库期间批量上传的其余文件全部失败。
    """
    entered = threading.Event()
    release = threading.Event()

    def _hold_lock():
        with service.index_lock():
            entered.set()
            release.wait(5)

    holder = threading.Thread(target=_hold_lock, daemon=True)
    holder.start()
    assert entered.wait(5)
    try:
        outcome = service.add_documents(
            [_upload("新笔记.md", "# 标题\n正文".encode("utf-8"))],
            defer_index=True,
        )
        assert outcome.mode == "committed"
        assert outcome.index_deferred is True
        saved = service.settings.data_dir / "新笔记.md"
        assert saved.read_text(encoding="utf-8") == "# 标题\n正文"
    finally:
        release.set()
        holder.join(timeout=5)


def test_deferred_upload_fails_fast_during_rebuild(service):
    """全量重建期间仍快速拒绝（不落盘、不等 5 秒锁超时）。"""
    service._rebuild_state["running"] = True
    with pytest.raises(IndexRebuildInProgress):
        service.add_documents([_upload("重建中.md", b"x")], defer_index=True)
    assert not (service.settings.data_dir / "重建中.md").exists()


def test_finish_ingest_restarts_after_racy_rerun(service):
    """收尾窗口内被上传置位的 rerun：finally 补拉一轮，不丢最后一批文件。"""
    service._ingest_state.update(
        {"running": True, "rerun": True, "reason": "upload", "error": None}
    )
    service._finish_ingest()
    _join(service)
    assert service._ingest_counter["runs"] == 1
    assert service.ingest_state()["running"] is False


def test_finish_ingest_skips_restart_on_error(service):
    """上一轮出错时即便 rerun 置位也不自动重启（避免失败循环）。"""
    service._ingest_state.update(
        {"running": True, "rerun": True, "reason": "upload", "error": "boom"}
    )
    service._finish_ingest()
    assert service._ingest_counter["runs"] == 0
    assert service._ingest_state["running"] is False

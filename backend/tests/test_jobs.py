"""索引任务账本：持久化/中断对账/原子写/历史上限。"""

from __future__ import annotations

import json

from app.rag.jobs import IndexJobStore


def test_job_lifecycle_and_reload(tmp_path):
    store = IndexJobStore(tmp_path)
    job = store.start("rebuild", note="手动全量重建", stats={"target_index": "kb_1"})
    assert job["status"] == "running"
    assert job["kind"] == "rebuild"

    store.update(job["id"], phase="parsing", progress={"files_done": 1, "files_total": 3})
    store.finish(job["id"], "succeeded", stats={"doc_count": 42})

    reloaded = IndexJobStore(tmp_path)
    latest = reloaded.latest()
    assert latest is not None
    assert latest["status"] == "succeeded"
    assert latest["phase"] == "succeeded"
    assert latest["progress"]["files_done"] == 1
    assert latest["stats"]["doc_count"] == 42
    assert latest["stats"]["target_index"] == "kb_1"
    assert latest["finished_at"]


def test_mark_interrupted_after_restart(tmp_path):
    store = IndexJobStore(tmp_path)
    job = store.start("ingest", note="upload")
    assert job["status"] == "running"

    restarted = IndexJobStore(tmp_path)
    changed = restarted.mark_interrupted()
    assert len(changed) == 1
    latest = restarted.latest()
    assert latest is not None
    assert latest["status"] == "interrupted"
    assert "中断" in (latest["error"] or "")
    assert latest["finished_at"]


def test_history_is_capped(tmp_path):
    store = IndexJobStore(tmp_path, max_jobs=2)
    store.start("rebuild")
    store.start("ingest")
    store.start("reparse", note="a.md")
    jobs = store.list(limit=10)
    assert len(jobs) == 2
    assert jobs[0]["kind"] == "reparse"
    assert jobs[1]["kind"] == "ingest"


def test_corrupt_file_is_backed_up(tmp_path):
    (tmp_path / "jobs.json").write_text("{not json", encoding="utf-8")
    store = IndexJobStore(tmp_path)
    assert store.list() == []
    assert list(tmp_path.glob("jobs.json.bad-*"))


def test_jobs_file_shape(tmp_path):
    store = IndexJobStore(tmp_path)
    job = store.start("rebuild")
    data = json.loads((tmp_path / "jobs.json").read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["jobs"][0]["id"] == job["id"]


def test_request_cancel_running_job(tmp_path):
    store = IndexJobStore(tmp_path)
    job = store.start("rebuild")
    assert store.is_cancel_requested(job["id"]) is False

    result = store.request_cancel(job["id"])
    assert result is not None and result["ok"] is True
    assert result["job"]["phase"] == "canceling"
    assert result["job"]["cancel_requested"] is True
    assert store.is_cancel_requested(job["id"]) is True

    store.finish(job["id"], "cancelled", error="用户取消")
    assert store.is_cancel_requested(job["id"]) is False


def test_request_cancel_unknown_or_finished(tmp_path):
    store = IndexJobStore(tmp_path)
    assert store.request_cancel("missing") is None

    job = store.start("ingest")
    store.finish(job["id"], "succeeded")
    result = store.request_cancel(job["id"])
    assert result is not None
    assert result["ok"] is False
    assert result["reason"] == "not_running"
    assert store.is_cancel_requested(job["id"]) is False


def test_delete_finished_job_only(tmp_path):
    store = IndexJobStore(tmp_path)
    running = store.start("rebuild")
    done = store.start("ingest", note="upload")
    store.finish(done["id"], "failed", error="boom")

    refused = store.delete(running["id"])
    assert refused is not None and refused["ok"] is False
    assert refused["reason"] == "running"
    assert store.latest("rebuild")["id"] == running["id"]

    deleted = store.delete(done["id"])
    assert deleted is not None and deleted["ok"] is True
    assert deleted["deleted"]["status"] == "failed"
    assert store.latest("ingest") is None
    assert store.delete("missing") is None
    assert store.delete(done["id"]) is None

    # 删除已落盘：重载后仍是只剩运行中的任务
    reloaded = IndexJobStore(tmp_path)
    assert [j["id"] for j in reloaded.list()] == [running["id"]]


def test_clear_finished_keeps_running(tmp_path):
    store = IndexJobStore(tmp_path)
    running = store.start("rebuild")
    for status in ("succeeded", "failed", "cancelled"):
        job = store.start("ingest", note=status)
        store.finish(job["id"], status)

    result = store.clear_finished()
    assert result == {"ok": True, "deleted": 3, "kept_running": 1}
    assert [j["id"] for j in store.list()] == [running["id"]]
    assert store.clear_finished()["deleted"] == 0

"""索引任务历史与取消 API（复用文档 API 的 TestClient 夹具）。"""

from __future__ import annotations

from test_documents_versions_api import app_env  # noqa: F401


def test_list_jobs_api(app_env):
    job = app_env.service._jobs.start("ingest", note="upload")
    app_env.service._jobs.finish(job["id"], "succeeded", stats={"doc_count": 3})

    resp = app_env.client.get("/index/jobs", params={"limit": 10})
    assert resp.status_code == 200
    jobs = resp.json()["jobs"]
    assert jobs[0]["id"] == job["id"]
    assert jobs[0]["status"] == "succeeded"
    assert jobs[0]["stats"]["doc_count"] == 3


def test_cancel_job_api(app_env):
    job = app_env.service._jobs.start("rebuild")

    resp = app_env.client.post(f"/index/jobs/{job['id']}/cancel")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["job"]["phase"] == "canceling"
    assert app_env.service._jobs.is_cancel_requested(job["id"]) is True

    app_env.service._jobs.finish(job["id"], "cancelled")
    again = app_env.client.post(f"/index/jobs/{job['id']}/cancel")
    assert again.status_code == 409

    missing = app_env.client.post("/index/jobs/nope/cancel")
    assert missing.status_code == 404


def test_delete_job_api(app_env):
    done = app_env.service._jobs.start("ingest", note="upload")
    app_env.service._jobs.finish(done["id"], "failed", error="boom")
    running = app_env.service._jobs.start("rebuild")

    resp = app_env.client.delete(f"/index/jobs/{done['id']}")
    assert resp.status_code == 200
    assert resp.json()["deleted"]["id"] == done["id"]
    assert [j["id"] for j in app_env.service._jobs.list()] == [running["id"]]

    missing = app_env.client.delete("/index/jobs/nope")
    assert missing.status_code == 404

    refused = app_env.client.delete(f"/index/jobs/{running['id']}")
    assert refused.status_code == 409


def test_clear_finished_jobs_api(app_env):
    running = app_env.service._jobs.start("rebuild")
    for status in ("succeeded", "cancelled"):
        job = app_env.service._jobs.start("ingest", note=status)
        app_env.service._jobs.finish(job["id"], status)

    resp = app_env.client.delete("/index/jobs")
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted"] == 2
    assert body["kept_running"] == 1
    assert [j["id"] for j in app_env.service._jobs.list()] == [running["id"]]

"""2026-12-18 体验改进第二批后端：设置导入/恢复默认 / 诊断包 / 回答笔记 / 运行反馈。

SQLite 内存库 + 直调/最小 FastAPI 客户端，不依赖 MySQL/GPU/网络。
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import diagnostics as diag
from app import doctor as doctor_mod
from app import runtime_config as rc
from app.api import health as health_mod
from app.api import notes as notes_api
from app.api import runs as runs_api
from app.api import settings as settings_api
from app.api.deps import get_service
from app.api.notes import router as notes_router
from app.api.ops import router as ops_router
from app.db import models  # noqa: F401
from app.db import repository as repo
from app.db.database import Base, get_db_optional


def _db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class _FakeAgent:
    def __init__(self):
        self.refreshed = 0

    def refresh(self):
        self.refreshed += 1


class _FakeService:
    def __init__(self, data_dir):
        self.settings = SimpleNamespace(data_dir=data_dir)
        self.full_refreshed = 0
        self.chat_refreshed = 0
        self.ingest_reasons = []

    def refresh(self):
        self.full_refreshed += 1

    def refresh_chat_only(self):
        self.chat_refreshed += 1

    def start_background_ingest(self, reason="upload"):
        self.ingest_reasons.append(reason)
        return {"started": True}


def _local_request():
    from app.api_auth import get_active_token

    return SimpleNamespace(
        client=SimpleNamespace(host="testclient"),
        headers={"Authorization": f"Bearer {get_active_token()}"},
    )


# ---------------- 设置导入 / 恢复默认 ----------------


def test_import_settings_filters_unknown_and_masks(monkeypatch):
    db = _db()
    monkeypatch.setattr(rc, "_overrides", {})
    agent = _FakeAgent()
    service = _FakeService(None)
    payload = {
        "overrides": {
            "chat_temperature": 0.35,
            "tool_permission_mode": "readonly",
            "unknown_secret_key": "x",
            "version": "1.0.0",
        }
    }
    res = settings_api.import_settings(
        payload, request=_local_request(), db=db, agent=agent, service=service
    )
    assert res["ok"] is True
    assert "chat_temperature" in res["applied"]
    assert "tool_permission_mode" in res["applied"]
    assert "unknown_secret_key" in res["skipped"]
    assert "version" not in res["applied"]
    assert rc.get_overrides()["chat_temperature"] == pytest.approx(0.35)
    assert agent.refreshed == 1
    assert service.chat_refreshed == 1
    assert service.full_refreshed == 0

    # 再导一份裸键值对：只应用可调项，未知键全跳过
    res2 = settings_api.import_settings(
        {"chat_temperature": 0.5, "not_a_key": 1},
        request=_local_request(),
        db=db,
        agent=agent,
        service=service,
    )
    assert res2["applied"] == ["chat_temperature"]
    assert res2["skipped"] == ["not_a_key"]


def test_import_settings_empty_payload_400(monkeypatch):
    db = _db()
    monkeypatch.setattr(rc, "_overrides", {})
    with pytest.raises(Exception) as exc:
        settings_api.import_settings(
            {"overrides": {"bogus": 1}},
            request=_local_request(),
            db=db,
            agent=_FakeAgent(),
            service=_FakeService(None),
        )
    assert getattr(exc.value, "status_code", None) == 400


def test_reset_settings_clears_all_and_partial(monkeypatch):
    db = _db()
    monkeypatch.setattr(rc, "_overrides", {})
    agent = _FakeAgent()
    service = _FakeService(None)
    rc.save_overrides(
        db,
        {"chat_temperature": 0.3, "tool_permission_mode": "readonly"},
        settings=None,
    )
    res = settings_api.reset_settings(
        {}, request=_local_request(), db=db, agent=agent, service=service
    )
    assert res["ok"] is True
    assert set(res["cleared"]) >= {"chat_temperature", "tool_permission_mode"}
    assert res["remaining"] == []
    assert rc.get_overrides() == {}
    assert service.full_refreshed == 1

    rc.save_overrides(
        db,
        {"chat_temperature": 0.4, "tool_permission_mode": "readonly"},
        settings=None,
    )
    res2 = settings_api.reset_settings(
        {"keys": ["chat_temperature"]},
        request=_local_request(),
        db=db,
        agent=agent,
        service=service,
    )
    assert res2["cleared"] == ["chat_temperature"]
    assert "tool_permission_mode" in res2["remaining"]
    assert "chat_temperature" not in rc.get_overrides()


# ---------------- 诊断包 ----------------


def test_sanitize_text_replaces_secret_values_and_patterns(monkeypatch):
    monkeypatch.setenv("TEST_DIAG_API_KEY", "sk-supersecret-998877")
    secrets = diag.collect_secrets()
    assert "sk-supersecret-998877" in secrets
    text = (
        "key=sk-supersecret-998877 Authorization: Bearer abcdef123456 "
        "x-api-key: zzzz9999 sk-othersecret12345"
    )
    cleaned = diag.sanitize_text(text, secrets)
    assert "supersecret-998877" not in cleaned
    assert "abcdef123456" not in cleaned
    assert "zzzz9999" not in cleaned
    assert "othersecret12345" not in cleaned
    assert "***" in cleaned


def test_read_log_tail_takes_last_lines_and_marks_truncated(tmp_path):
    log = tmp_path / "app.log"
    log.write_text("\n".join(f"line-{i}" for i in range(300)), encoding="utf-8")
    tail = diag.read_log_tail(log, max_lines=20, max_bytes=500)
    assert tail is not None
    assert tail["truncated"] is True
    assert len(tail["lines"]) <= 20
    assert tail["lines"][-1] == "line-299"
    # 小文件不截断
    small = tmp_path / "small.log"
    small.write_text("a\nb\nc\n", encoding="utf-8")
    tail2 = diag.read_log_tail(small)
    assert tail2["truncated"] is False
    assert tail2["lines"] == ["a", "b", "c"]


def test_build_diagnostics_masks_keys_and_logs(monkeypatch):
    db = _db()
    monkeypatch.setenv("TEST_DIAG_API_KEY", "diag-env-secret-556677")
    monkeypatch.setattr(rc, "_overrides", {})
    repo.set_meta(
        db,
        "runtime_overrides",
        json.dumps(
            {
                "deepseek_api_key": "sk-deepseek-raw-secret-112233",
                "chat_temperature": 0.25,
            },
            ensure_ascii=False,
        ),
    )
    conv = repo.create_conversation(db, title="诊断会话")
    msg = repo.add_message(db, conv.id, "assistant", "这是回答正文")
    run = repo.create_agent_run(
        db,
        conversation_id=conv.id,
        question="隐藏的问题正文",
        plan=[],
        tool_trace=[{"name": "knowledge_base_search"}],
        answer_len=42,
        latency_ms=1234,
        status="ok",
        error=None,
        token_usage={
            "model": "deepseek-v4-flash",
            "llm_calls": 2,
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "cache_hit_tokens": 60,
            "cache_miss_tokens": 40,
            "calls": [{}, {}],
        },
        message_id=msg.id,
    )
    repo.save_message_feedback(
        db,
        conversation_id=conv.id,
        message_id=msg.id,
        rating=-1,
        reason="引用不对",
        run_id=run.id,
    )
    monkeypatch.setattr(
        health_mod, "health", lambda deep=False: {"status": "ok", "version": "1.0.0", "deep": deep}
    )
    monkeypatch.setattr(
        doctor_mod,
        "run_doctor",
        lambda *a, **k: {"status": "ok", "version": "1.0.0", "checks": []},
    )
    monkeypatch.setattr(
        diag,
        "read_backend_logs",
        lambda: [
            {
                "file": "backend/logs/app.log",
                "lines": [
                    "Authorization: Bearer rawtoken987654",
                    "deepseek key=sk-deepseek-raw-secret-112233",
                ],
                "size": 100,
            }
        ],
    )
    out = diag.build_diagnostics(
        db=db,
        service=None,
        desktop={
            "environment": "desktop",
            "version": "0.3.16",
            "platform": "win32",
            "logs": [
                {
                    "name": "backend.log",
                    "size": 10,
                    "lines": ["Bearer desktoptoken12345", "normal line"],
                }
            ],
        },
    )
    dump = json.dumps(out, ensure_ascii=False)
    for secret in (
        "sk-deepseek-raw-secret-112233",
        "diag-env-secret-556677",
        "rawtoken987654",
        "desktoptoken12345",
    ):
        assert secret not in dump, secret
    assert out["app"]["version"] == "1.0.0"
    assert out["health"]["deep"] is True
    assert out["doctor"]["status"] == "ok"
    assert out["settings"]["include_keys"] is False
    assert "deepseek_api_key" in out["settings"]["overrides"]
    # 最近运行只给摘要，不含问题/回答正文
    assert out["recent_runs"][0]["id"] == run.id
    assert out["recent_runs"][0]["latency_ms"] == 1234
    assert out["recent_runs"][0]["tool_calls"] == 1
    assert out["recent_runs"][0]["usage"]["llm_calls"] == 2
    assert "隐藏的问题正文" not in dump
    assert "这是回答正文" not in dump
    assert out["desktop"]["environment"] == "desktop"
    assert out["desktop"]["logs"][0]["lines"][-1] == "normal line"
    assert out["github_issues"].endswith("/issues")


def test_diagnostics_endpoint_returns_json(monkeypatch):
    db = _db()
    monkeypatch.setattr(
        health_mod, "health", lambda deep=False: {"status": "ok", "version": "1.0.0"}
    )
    monkeypatch.setattr(
        doctor_mod, "run_doctor", lambda *a, **k: {"status": "ok", "version": "1.0.0", "checks": []}
    )
    monkeypatch.setattr(diag, "read_backend_logs", lambda: [])
    app = FastAPI()
    app.include_router(ops_router, prefix="/api")
    app.dependency_overrides[get_service] = lambda: _FakeService(None)
    app.dependency_overrides[get_db_optional] = lambda: db
    client = TestClient(app)
    res = client.post("/api/diagnostics/export", json={"desktop": {"environment": "web"}})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["schema"] == 1
    assert data["app"]["version"] == "1.0.0"
    assert data["desktop"]["environment"] == "web"


# ---------------- 回答笔记 ----------------


def _notes_client(tmp_path):
    data_dir = tmp_path / "kb_data"
    data_dir.mkdir()
    service = _FakeService(data_dir)
    app = FastAPI()
    app.include_router(notes_router, prefix="/api")
    app.dependency_overrides[get_service] = lambda: service
    return TestClient(app), service, data_dir


def test_save_note_to_workspace(tmp_path):
    client, service, _ = _notes_client(tmp_path)
    ws = tmp_path / "workspace"
    ws.mkdir()
    res = client.post(
        "/api/notes",
        json={
            "title": "什么是 RAG?",
            "content": "RAG 是检索增强生成。\n\n它结合了检索与生成。",
            "sources": [
                {
                    "index": 1,
                    "source": "RAG 指南.pdf",
                    "pages": [3, 5],
                    "highlight": ["检索增强生成", "生成"],
                }
            ],
            "workspace": str(ws),
            "conversation_id": 7,
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["location"] == "workspace"
    assert data["relative_path"].startswith("zhiwen-notes/笔记-")
    target = ws / data["relative_path"]
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert text.startswith("# 什么是 RAG?")
    assert "RAG 是检索增强生成。" in text
    assert "## 引用来源" in text
    assert "RAG 指南.pdf" in text
    assert "第 3–5 页" in text
    assert "检索增强生成 … 生成" in text
    assert "会话 #7" in text
    assert service.ingest_reasons == []


def test_save_note_to_knowledge_base_triggers_ingest(tmp_path):
    client, service, data_dir = _notes_client(tmp_path)
    res = client.post(
        "/api/notes",
        json={
            "title": "回答/笔记: 含非法字符",
            "content": "正文内容",
            "sources": [],
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["location"] == "knowledge"
    assert data["indexed"] is True
    assert data["relative_path"].startswith("笔记-")
    assert data["relative_path"].endswith(".md")
    target = data_dir / data["relative_path"]
    assert target.is_file()
    assert "正文内容" in target.read_text(encoding="utf-8")
    assert service.ingest_reasons == ["note"]
    # 标题非法字符被清洗，不能穿越数据目录
    assert "/" not in data["relative_path"] and "\\" not in data["relative_path"]


def test_save_note_rejects_missing_workspace_and_remote(tmp_path, monkeypatch):
    client, _, _ = _notes_client(tmp_path)
    res = client.post(
        "/api/notes",
        json={"title": "x", "content": "y", "workspace": str(tmp_path / "missing")},
    )
    assert res.status_code == 400

    # 非本机且未配置 Token 时被本地/令牌守卫拒绝
    from fastapi import HTTPException

    def deny(_request):
        raise HTTPException(status_code=403, detail="仅允许本机")

    monkeypatch.setattr(notes_api, "require_local_or_token", deny)
    res2 = client.post("/api/notes", json={"title": "x", "content": "y"})
    assert res2.status_code == 403


def test_note_options_returns_data_dir(tmp_path):
    client, _, data_dir = _notes_client(tmp_path)
    res = client.get("/api/notes/options")
    assert res.status_code == 200, res.text
    assert res.json()["data_dir"] == str(data_dir.resolve())


def test_save_note_disk_to_custom_directory_no_ingest(tmp_path):
    client, service, _ = _notes_client(tmp_path)
    target_dir = tmp_path / "my-notes"
    target_dir.mkdir()
    res = client.post(
        "/api/notes",
        json={
            "title": "自选目录笔记",
            "content": "只存盘不入库",
            "storage": "disk",
            "directory": str(target_dir),
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["storage"] == "disk"
    assert data["location"] == "directory"
    assert data["indexed"] is False
    assert data["relative_path"].endswith(".md")
    target = target_dir / data["relative_path"]
    assert target.is_file()
    assert "只存盘不入库" in target.read_text(encoding="utf-8")
    assert service.ingest_reasons == []


def test_save_note_storage_knowledge_ignores_workspace(tmp_path):
    client, service, data_dir = _notes_client(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    res = client.post(
        "/api/notes",
        json={
            "title": "明确入库",
            "content": "入库正文",
            "storage": "knowledge",
            "workspace": str(ws),
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["storage"] == "knowledge"
    assert data["location"] == "knowledge"
    assert data["indexed"] is True
    assert (data_dir / data["relative_path"]).is_file()
    assert not (ws / "zhiwen-notes").exists()
    assert service.ingest_reasons == ["note"]


def test_save_note_storage_disk_to_workspace_no_ingest(tmp_path):
    client, service, _ = _notes_client(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    res = client.post(
        "/api/notes",
        json={
            "title": "工作区笔记",
            "content": "存到工作区 zhiwen-notes",
            "storage": "disk",
            "workspace": str(ws),
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["storage"] == "disk"
    assert data["location"] == "workspace"
    assert data["indexed"] is False
    assert data["relative_path"].startswith("zhiwen-notes/")
    target = ws / data["relative_path"]
    assert target.is_file()
    assert "存到工作区" in target.read_text(encoding="utf-8")
    assert service.ingest_reasons == []


def test_save_note_storage_disk_requires_location(tmp_path):
    client, service, _ = _notes_client(tmp_path)
    res = client.post(
        "/api/notes",
        json={"title": "缺位置", "content": "正文", "storage": "disk"},
    )
    assert res.status_code == 400, res.text

    missing = tmp_path / "not-exist"
    res2 = client.post(
        "/api/notes",
        json={
            "title": "目录不存在",
            "content": "正文",
            "storage": "disk",
            "directory": str(missing),
        },
    )
    assert res2.status_code == 400, res2.text
    assert service.ingest_reasons == []


# ---------------- 运行记录附带反馈 ----------------


def test_runs_include_message_feedback():
    db = _db()
    conv = repo.create_conversation(db, title="反馈会话")
    msg = repo.add_message(db, conv.id, "assistant", "回答")
    run = repo.create_agent_run(
        db,
        conversation_id=conv.id,
        question="q",
        plan=[],
        tool_trace=[],
        answer_len=2,
        latency_ms=500,
        status="ok",
        error=None,
        token_usage={"prompt_tokens": 10, "completion_tokens": 5},
        message_id=msg.id,
    )
    rows = runs_api.list_runs(limit=10, conversation_id=None, db=db)
    assert rows and rows[0]["id"] == run.id
    assert rows[0]["feedback"] is None

    repo.save_message_feedback(
        db,
        conversation_id=conv.id,
        message_id=msg.id,
        rating=1,
        reason="",
        run_id=run.id,
    )
    detail = runs_api.get_run(run.id, db=db)
    assert detail["feedback"]["rating"] == 1
    assert detail["feedback"]["message_id"] == msg.id
    rows2 = runs_api.list_runs(limit=10, conversation_id=None, db=db)
    assert rows2[0]["feedback"]["rating"] == 1

    # 撤销反馈后运行记录不再显示
    repo.save_message_feedback(
        db,
        conversation_id=conv.id,
        message_id=msg.id,
        rating=0,
        reason="",
        run_id=run.id,
    )
    assert runs_api.get_run(run.id, db=db)["feedback"] is None


def test_run_summary_created_at_is_json_serializable_for_sse():
    """done 事件经 SSE json.dumps：摘要里的 created_at 必须是字符串而非 datetime。"""
    from datetime import datetime as _dt

    summary = repo.run_summary(
        {
            "id": 9,
            "message_id": 12,
            "status": "ok",
            "latency_ms": 321,
            "created_at": _dt(2026, 12, 18, 19, 51, 8),
            "token_usage": {"llm_calls": 1},
        }
    )
    assert summary["created_at"] == "2026-12-18T19:51:08"
    text = json.dumps({"type": "done", "run": summary}, ensure_ascii=False)
    assert '"message_id": 12' in text

"""存储统计与保留策略：tmp 目录 + SQLite，不依赖 MySQL / OpenSearch。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import maintenance
from app.db.models import AgentRun, Base, Conversation, Message


def _settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        opensearch_url="http://127.0.0.1:9",
        version="1.0.0",
    )


def _write(path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _age(path, days: int) -> None:
    ts = (datetime.now() - timedelta(days=days)).timestamp()
    os.utime(path, (ts, ts))


def _retention(monkeypatch, **values) -> None:
    monkeypatch.setattr(
        maintenance, "effective_or", lambda settings, key, fallback: values.get(key, fallback)
    )


def test_storage_report_counts_categories(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _write(settings.data_dir / "a.pdf", b"12345")
    _write(settings.meta_dir / "traces" / "2026-11-01.jsonl", b"trace")
    _write(settings.meta_dir / "ocr_cache" / "v1" / "key1" / "p0001.json", b"ocr-cache")
    _write(settings.meta_dir / "checkpoints.sqlite", b"sqlite")
    monkeypatch.setattr(maintenance, "_opensearch_store_bytes", lambda settings: None)
    monkeypatch.setattr(maintenance, "_mysql_store_bytes", lambda: None)

    report = maintenance.storage_report(settings)
    categories = {item["key"]: item for item in report["categories"]}

    assert categories["data"]["bytes"] == 5
    assert categories["data"]["files"] == 1
    assert categories["meta"]["bytes"] > 0
    assert categories["opensearch"]["bytes"] is None
    assert categories["mysql"]["bytes"] is None
    breakdown = {item["key"]: item for item in report["meta_breakdown"]}
    assert breakdown["traces"]["files"] == 1
    assert breakdown["ocr_cache"]["files"] == 1
    assert breakdown["checkpoints"]["bytes"] == 6
    assert report["retention"] == {
        "traces": 30,
        "ocr_cache": 30,
        "agent_runs": 90,
        "conversations": 0,
    }


def test_retention_file_targets_respect_days(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    old_trace = settings.meta_dir / "traces" / "old.jsonl"
    new_trace = settings.meta_dir / "traces" / "new.jsonl"
    old_page = settings.meta_dir / "ocr_cache" / "v1" / "old_key" / "p1.json"
    new_page = settings.meta_dir / "ocr_cache" / "v1" / "new_key" / "p1.json"
    for path in (old_trace, new_trace, old_page, new_page):
        _write(path, b"1234")
    _age(old_trace, 30)
    _age(old_page, 30)
    _retention(monkeypatch, retention_traces_days=7, retention_ocr_cache_days=7)

    result = maintenance.apply_retention(settings, db=None)

    assert result["traces"] == {"days": 7, "files": 1, "bytes": 4}
    assert result["ocr_cache"] == {"days": 7, "files": 1, "bytes": 4}
    assert not old_trace.exists() and new_trace.exists()
    assert not old_page.exists() and new_page.exists()


def test_retention_purges_tool_results_using_trace_days(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    old_file = settings.data_dir / "tool_results" / "conv_1" / "old.txt"
    new_file = settings.data_dir / "tool_results" / "conv_1" / "new.txt"
    for path in (old_file, new_file):
        _write(path, b"tool-out")
    _age(old_file, 30)
    _retention(monkeypatch, retention_traces_days=7)

    result = maintenance.apply_retention(settings, db=None)
    assert result["tool_results"] == {"days": 7, "files": 1, "bytes": 8}
    assert not old_file.exists() and new_file.exists()
    # retention_config 形状保持不变（tool_results 不是独立可调项）
    assert "tool_results" not in maintenance.retention_config(settings)

    # 关闭（0 天）时不清理
    newer = settings.data_dir / "tool_results" / "conv_2" / "old2.txt"
    _write(newer, b"tool-out")
    _age(newer, 30)
    _retention(monkeypatch, retention_traces_days=0)
    result2 = maintenance.apply_retention(settings, db=None)
    assert result2["tool_results"]["files"] == 0
    assert newer.exists()


def test_retention_disabled_keeps_files(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    old_trace = settings.meta_dir / "traces" / "old.jsonl"
    _write(old_trace, b"x")
    _age(old_trace, 365)
    _retention(
        monkeypatch,
        retention_traces_days=0,
        retention_ocr_cache_days=0,
        retention_agent_runs_days=0,
        retention_conversations_days=0,
    )

    result = maintenance.apply_retention(settings, db=None)
    assert result["traces"]["files"] == 0
    assert old_trace.exists()


def _session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_retention_db_dry_run_then_delete(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    db = _session()
    old = datetime.now() - timedelta(days=200)
    conv_old = Conversation(title="old", updated_at=old)
    conv_new = Conversation(title="new", updated_at=datetime.now())
    db.add_all([conv_old, conv_new])
    db.commit()
    db.add(Message(conversation_id=conv_old.id, role="user", content="hi"))
    db.add(AgentRun(id=1, conversation_id=conv_old.id, question="q1", created_at=old))
    db.add(
        AgentRun(id=2, conversation_id=conv_new.id, question="q2", created_at=datetime.now())
    )
    db.commit()

    _retention(
        monkeypatch,
        retention_agent_runs_days=90,
        retention_conversations_days=100,
    )

    preview = maintenance.apply_retention(settings, db=db, dry_run=True)
    assert preview["agent_runs"]["rows"] == 1
    assert preview["conversations"]["rows"] == 1
    assert db.query(AgentRun).count() == 2
    assert db.query(Conversation).count() == 2

    result = maintenance.apply_retention(settings, db=db)
    assert result["agent_runs"]["rows"] == 1
    assert result["conversations"]["rows"] == 1
    assert result["errors"] == []
    assert db.query(AgentRun).count() == 1  # 只剩新会话的运行记录
    assert db.query(Conversation).count() == 1
    assert db.query(Message).count() == 0
    db.close()

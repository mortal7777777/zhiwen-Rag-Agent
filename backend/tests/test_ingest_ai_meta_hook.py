"""入库收尾 → AI 元数据触发：候选记录、开关、错误与 rerun 分支。"""

from __future__ import annotations

from app.config import Settings
from app.rag.service import RAGService
from app.rag.service import ai_meta as ai_meta_module


def _service(tmp_path) -> RAGService:
    settings = Settings(data_dir=tmp_path / "data", meta_dir=tmp_path / "meta")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return RAGService(settings)


def test_finish_triggers_backfill_with_changed_force(tmp_path, monkeypatch):
    service = _service(tmp_path)
    calls = []
    monkeypatch.setattr(
        service,
        "start_ai_meta_backfill",
        lambda paths, **kwargs: calls.append((paths, kwargs)),
    )
    service._note_ingested_docs(["a.md", "b.md"], changed=["b.md"])
    service._ingest_state.update(running=False, error=None)
    service._finish_ingest()

    assert calls, "正常收尾应触发 AI 元数据补全"
    paths, kwargs = calls[0]
    assert paths == ["a.md", "b.md"]
    assert kwargs["only_missing"] is True
    assert kwargs["force_paths"] == {"b.md"}
    # 队列已清空，不会重复触发
    assert service._ai_meta_candidates == []


def test_finish_discards_candidates_on_error(tmp_path, monkeypatch):
    service = _service(tmp_path)
    called = {"n": 0}
    monkeypatch.setattr(
        service,
        "start_ai_meta_backfill",
        lambda paths, **kwargs: called.__setitem__("n", called["n"] + 1),
    )
    service._note_ingested_docs(["a.md"])
    service._ingest_state.update(running=False, error="解析失败")
    service._finish_ingest()

    assert called["n"] == 0
    assert service._ai_meta_candidates == []


def test_disabled_switch_skips_but_drains_candidates(tmp_path, monkeypatch):
    service = _service(tmp_path)
    called = {"n": 0}
    monkeypatch.setattr(
        service,
        "start_ai_meta_backfill",
        lambda paths, **kwargs: called.__setitem__("n", called["n"] + 1),
    )
    monkeypatch.setattr(ai_meta_module, "effective_or", lambda *a, **k: False)
    service._note_ingested_docs(["a.md"])
    service._ingest_state.update(running=False, error=None)
    service._finish_ingest()

    assert called["n"] == 0
    assert service._ai_meta_candidates == []


def test_rerun_keeps_candidates_for_next_round(tmp_path, monkeypatch):
    service = _service(tmp_path)
    calls = []
    monkeypatch.setattr(
        service,
        "start_ai_meta_backfill",
        lambda paths, **kwargs: calls.append((paths, kwargs)),
    )
    monkeypatch.setattr(
        service, "start_background_ingest", lambda reason="upload": {"started": True}
    )
    service._note_ingested_docs(["a.md"])
    service._ingest_state.update(running=False, error=None, rerun=True)
    service._finish_ingest()

    assert calls == [], "rerun 未跑完不应触发"
    assert service._ai_meta_candidates == ["a.md"]

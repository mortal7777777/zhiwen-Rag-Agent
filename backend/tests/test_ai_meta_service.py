"""AiMetaMixin：队列筛选、后台 worker、分类自动回填与失败隔离（不调真实模型/DB）。"""

from __future__ import annotations

import threading
import time
from collections import deque

from app.rag.service.ai_meta import AiMetaMixin


class _Resp:
    def __init__(self, content):
        self.content = content


class _Chat:
    def __init__(self, content: str = "", error: Exception | None = None):
        self.content = content
        self.error = error
        self.calls: list[list[str]] = []

    def invoke(self, messages):
        self.calls.append([getattr(m, "content", "") for m in messages])
        if self.error is not None:
            raise self.error
        return _Resp(self.content)


class _FakeService(AiMetaMixin):
    def __init__(self, documents, metas=None, chat=None):
        self.settings = object()
        self._ai_meta_state = {
            "running": False,
            "reason": None,
            "started_at": None,
            "finished_at": None,
            "total": 0,
            "done": 0,
            "failed": 0,
            "current": "",
            "error": None,
        }
        self._ai_meta_pending = deque()
        self._ai_meta_pending_set: set[str] = set()
        self._ai_meta_changed: set[str] = set()
        self._ai_meta_candidates: list[str] = []
        self._ai_meta_candidates_set: set[str] = set()
        self._ai_meta_lock = threading.Lock()
        self._ai_meta_thread = None
        self.documents = list(documents)
        self.metas = dict(metas or {})
        self.chat = chat or _Chat(
            '{"description": "简介", "tags": ["甲", "乙"], "category": "国考资源"}'
        )
        self.saved: list[tuple[str, dict]] = []
        self.llm_open = 0

    def list_documents(self):
        return [{"relative_path": path, "name": path} for path in self.documents]

    def _ai_meta_meta_map(self):
        return {key: dict(value) for key, value in self.metas.items()}

    def _sample_document(self, relative_path):
        return "文档正文" * 100

    def _save_ai_meta(self, relative_path, **fields):
        self.saved.append((relative_path, fields))
        if fields.get("status") == "ok":
            self.metas.setdefault(relative_path, {}).update(
                {
                    "ai_status": "ok",
                    "description": fields.get("description") or "",
                    "auto_tags": fields.get("auto_tags") or "",
                    "ai_category": fields.get("ai_category") or "",
                }
            )

    def _build_ai_meta_chat(self):
        return self.chat, "fake-model"

    def acquire_llm(self):
        self.llm_open += 1

    def release_llm(self):
        self.llm_open -= 1


def _wait_idle(service: _FakeService, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not service.ai_meta_state()["running"]:
            return
        time.sleep(0.01)
    raise AssertionError("AI 元数据 worker 未在超时内结束")


def _done_meta() -> dict:
    return {"ai_status": "ok", "description": "已有简介"}


def test_only_missing_skips_generated_documents():
    service = _FakeService(["a.md", "b.md"], {"a.md": _done_meta()})
    result = service.start_ai_meta_backfill(only_missing=True)
    assert result["started"] is True
    _wait_idle(service)

    assert [path for path, _ in service.saved] == ["b.md"]
    assert service.ai_meta_state()["done"] == 1
    assert service.ai_meta_state()["failed"] == 0


def test_changed_document_regenerates_even_if_done():
    service = _FakeService(["a.md"], {"a.md": _done_meta()})
    service.start_ai_meta_backfill(
        ["a.md"], only_missing=True, force_paths={"a.md"}
    )
    _wait_idle(service)
    assert [path for path, _ in service.saved] == ["a.md"]


def test_explicit_regenerate_ignores_only_missing():
    service = _FakeService(["a.md"], {"a.md": _done_meta()})
    service.start_ai_meta_backfill(
        ["a.md"], only_missing=False, reason="regenerate"
    )
    _wait_idle(service)
    assert len(service.saved) == 1


def test_no_targets_does_not_start_worker():
    service = _FakeService(["a.md"], {"a.md": _done_meta()})
    result = service.start_ai_meta_backfill(only_missing=True)
    assert result["started"] is False
    assert result["skip_reason"] == "no_targets"
    assert service.ai_meta_state()["running"] is False


def test_failure_marks_error_and_continues_batch():
    service = _FakeService(["a.md", "b.md"], chat=_Chat(error=RuntimeError("超时")))
    service.start_ai_meta_backfill(only_missing=True)
    _wait_idle(service)

    assert [fields["status"] for _, fields in service.saved] == ["error", "error"]
    assert service.ai_meta_state()["failed"] == 2
    assert service.ai_meta_state()["done"] == 0
    assert "超时" in service.saved[0][1]["error"]


def test_existing_category_is_auto_applied():
    service = _FakeService(
        ["a.md", "other.md"],
        {"other.md": {"category": "国考资源", **_done_meta()}},
    )
    service.start_ai_meta_backfill(only_missing=True)
    _wait_idle(service)

    fields = service.saved[0][1]
    assert fields["status"] == "ok"
    assert fields["apply_category"] == "国考资源"
    assert fields["ai_category"] == "国考资源"


def test_existing_categories_ignore_deleted_document_meta():
    chat = _Chat('{"description": "简介", "tags": ["甲"], "category": "test"}')
    service = _FakeService(
        ["a.md", "keep.md"],
        {
            "keep.md": {"category": "国考资源"},
            "deleted.md": {"category": "test"},
        },
        chat=chat,
    )
    service.start_ai_meta_backfill(["a.md"], only_missing=True)
    _wait_idle(service)

    fields = service.saved[0][1]
    assert fields["apply_category"] is None
    assert fields["ai_category"] == "test"
    user_prompt = chat.calls[0][1]
    assert "现有分类：国考资源\n" in user_prompt
    assert "test" not in user_prompt


def test_new_category_is_only_a_suggestion():
    service = _FakeService(
        ["a.md", "other.md"],
        {"other.md": {"category": "国考资源", **_done_meta()}},
        chat=_Chat(
            '{"description": "简介", "tags": ["甲"], "category": "全新分类"}'
        ),
    )
    service.start_ai_meta_backfill(only_missing=True)
    _wait_idle(service)

    fields = service.saved[0][1]
    assert fields["ai_category"] == "全新分类"
    assert fields["apply_category"] is None

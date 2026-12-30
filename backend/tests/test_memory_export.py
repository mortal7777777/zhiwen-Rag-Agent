"""只读 Markdown 快照（meta_dir/memory/）：结构 / 只读告知 / 覆盖生成 / 同步钩子。"""

from __future__ import annotations

from datetime import datetime

import pytest

import app.memory_export as mx
import app.project_memory as pm


class FakeSettings:
    def __init__(self, meta_dir):
        self.meta_dir = meta_dir


def _mem(
    mid: int,
    content: str,
    category: str,
    status: str = "active",
    created: datetime | None = None,
    source: int | None = None,
    hits: int = 0,
    last_hit: datetime | None = None,
) -> dict:
    created = created or datetime(2026, 12, 1, 10, 0)
    return {
        "id": mid,
        "content": content,
        "category": category,
        "status": status,
        "source_conversation_id": source,
        "hit_count": hits,
        "last_hit_at": last_hit,
        "created_at": created,
        "updated_at": created,
    }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    state = {
        "memories": [],
        "summary": "用户画像摘要",
        "last": "2026-12-10T09:00:00",
    }
    monkeypatch.setattr(
        mx.repo, "list_all_memories", lambda db, limit=2000: list(state["memories"])
    )
    monkeypatch.setattr(
        mx.repo,
        "get_meta",
        lambda db, key: state["summary"] if key == "memory_summary" else state["last"],
    )
    return state, FakeSettings(tmp_path)


def test_export_creates_index_and_all_category_files(env):
    state, settings = env
    state["memories"] = [
        _mem(
            1,
            "用户偏好使用 PyCharm",
            "preference",
            created=datetime(2026, 12, 2, 8, 30),
            source=7,
            hits=3,
            last_hit=datetime(2026, 12, 10, 12, 0),
        ),
        _mem(2, "旧的项目信息", "project", status="archived"),
    ]

    result = mx.export_memory_markdown(settings, None)

    assert result["ok"] is True
    assert result["count"] == 2 and result["active"] == 1 and result["archived"] == 1
    directory = settings.meta_dir / "memory"
    for name in ["index.md", *(f"{cat}.md" for cat in mx.CATEGORY_ORDER)]:
        assert (directory / name).exists(), name

    index = (directory / "index.md").read_text(encoding="utf-8")
    assert "只读快照" in index
    assert "不会**同步回记忆库" in index
    assert "共 2 条：生效 1 / 已归档 1" in index
    assert "用户画像摘要：用户画像摘要" in index
    assert "最近整合：2026-12-10 09:00" in index
    assert "- [preference|2026-12-02|#1] 用户偏好使用 PyCharm" in index
    assert "- [project|2026-12-01|#2] 旧的项目信息（已归档）" in index

    preference = (directory / "preference.md").read_text(encoding="utf-8")
    assert "## #1 · 生效" in preference
    assert "- 来源会话：#7" in preference
    assert "- 命中次数：3（最近 2026-12-10 12:00）" in preference
    assert "- 创建：2026-12-02 08:30；更新：2026-12-02 08:30" in preference
    assert "用户偏好使用 PyCharm" in preference

    assert "（暂无）" in (directory / "other.md").read_text(encoding="utf-8")


def test_export_overwrites_removed_entries(env):
    state, settings = env
    state["memories"] = [_mem(1, "会被删掉的记忆", "other")]
    mx.export_memory_markdown(settings, None)
    directory = settings.meta_dir / "memory"
    assert "会被删掉的记忆" in (directory / "other.md").read_text(encoding="utf-8")

    state["memories"] = [_mem(2, "新的记忆", "lesson")]
    result = mx.export_memory_markdown(settings, None)

    assert result["count"] == 1
    assert "会被删掉的记忆" not in (directory / "other.md").read_text(encoding="utf-8")
    assert "新的记忆" in (directory / "lesson.md").read_text(encoding="utf-8")


def test_export_info_reports_paths_and_files(env):
    state, settings = env
    info = mx.memory_export_info(settings)
    assert info["exists"] is False
    assert info["export_dir"].endswith("memory")
    assert info["audit_dir"].endswith("memory_audit")

    state["memories"] = [_mem(1, "一条记忆", "profile")]
    mx.export_memory_markdown(settings, None)
    info = mx.memory_export_info(settings)
    assert info["exists"] is True
    assert len(info["files"]) == 1 + len(mx.CATEGORY_ORDER)
    assert info["last_export_at"]


def test_write_if_changed_ignores_generated_timestamp(tmp_path):
    """跨分钟再次导出：只有生成时间变了的快照不应重写。"""
    path = tmp_path / "index.md"
    first = "# x\n\n> 生成时间：2026-12-10 09:00\n\n正文\n"
    later = "# x\n\n> 生成时间：2026-12-10 09:05\n\n正文\n"
    assert mx._write_if_changed(path, first) is True
    assert mx._write_if_changed(path, later) is False
    assert path.read_text(encoding="utf-8") == first
    changed = later.replace("正文", "正文改了")
    assert mx._write_if_changed(path, changed) is True
    assert "正文改了" in path.read_text(encoding="utf-8")


def test_sync_memory_files_runs_both_exports_and_isolates_failures(env, monkeypatch):
    state, settings = env
    calls: list[str] = []

    def fake_project(settings_arg, db):
        calls.append("project")
        return {"ok": True, "path": "AGENTS.md"}

    def boom(settings_arg, db):
        calls.append("markdown")
        raise RuntimeError("磁盘只读")

    monkeypatch.setattr(pm, "export_project_memory", fake_project)
    monkeypatch.setattr(mx, "export_memory_markdown", boom)

    result = mx.sync_memory_files(settings, None)

    assert calls == ["project", "markdown"]
    assert result["project_memory"]["ok"] is True
    assert result["memory_markdown"]["ok"] is False
    assert "磁盘只读" in result["memory_markdown"]["error"]

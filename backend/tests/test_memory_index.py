"""记忆索引渲染（app/memory_index.py）：确定性 / 配额 / token 上限 / 稳定字段。

索引常驻 D 块：同一 DB 状态必须逐字节一致（否则每轮新版本，前缀缓存持续断链）；
只允许稳定字段进入文本（category/created_at 日期/id/摘要）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import runtime_config
from app.memory_index import _estimate_tokens, _summarize, render_memory_index


@pytest.fixture()
def settings(monkeypatch):
    # 索引默认关闭（2026-12-11 评测后）；渲染测试显式开启
    monkeypatch.setattr(
        runtime_config, "_overrides", {"memory_index_enabled": True}
    )
    return SimpleNamespace(memory_enabled=True)


def _row(mid: int, category: str, content: str, created: datetime, **extra) -> dict:
    return {
        "id": mid,
        "category": category,
        "content": content,
        "status": "active",
        "created_at": created,
        **extra,
    }


def _rows_round_robin(count_per_cat: int = 5) -> list[dict]:
    categories = ["profile", "preference", "project", "decision", "lesson", "other"]
    base = datetime(2026, 11, 1, 9, 0, 0)
    rows: list[dict] = []
    mid = 0
    for index in range(count_per_cat):
        for cat_index, cat in enumerate(categories):
            mid += 1
            rows.append(
                _row(
                    mid,
                    cat,
                    f"第{mid}条记忆：这是用来测试索引配额的正文内容。",
                    base + timedelta(hours=mid),
                )
            )
    return rows


def test_same_state_renders_identical_bytes(settings):
    created = datetime(2026, 11, 3, 10, 0, 0)
    a = [
        _row(1, "profile", "用户在成都读软件工程。", created, hit_count=3),
        _row(2, "preference", "用户喜欢深色主题。", created, hit_count=9),
    ]
    b = [
        _row(1, "profile", "用户在成都读软件工程。", created, hit_count=99),
        _row(2, "preference", "用户喜欢深色主题。", created, hit_count=0),
    ]
    # 易变字段（hit_count/updated_at/last_hit_at）不得影响渲染字节
    for row in b:
        row["updated_at"] = datetime(2026, 12, 1)
        row["last_hit_at"] = datetime(2026, 12, 11)
    first = render_memory_index(settings, rows=a)
    second = render_memory_index(settings, rows=b)
    assert first["text"] == second["text"]
    assert first["version"] == second["version"]
    assert "hit" not in first["text"].lower()
    assert "2026-12-01" not in first["text"]


def test_renders_all_when_under_limit(settings):
    created = datetime(2026, 11, 3)
    rows = [
        _row(1, "profile", "用户是本科生。", created),
        _row(2, "project", "项目叫知问。", created),
        _row(3, "lesson", "教训：先查根因。", created),
    ]
    result = render_memory_index(settings, rows=rows)
    assert result["total"] == 3
    assert result["shown"] == 3
    assert result["truncated"] is False
    assert "生效 3 条，显示 3 条" in result["text"]
    assert "#1" in result["text"] and "#2" in result["text"] and "#3" in result["text"]
    # 分类顺序固定：profile 在 project 前，project 在 lesson 前
    assert result["text"].index("[profile|") < result["text"].index("[project|")
    assert result["text"].index("[project|") < result["text"].index("[lesson|")
    assert "其余" not in result["text"]


def test_quota_per_category_and_global_fill(settings, monkeypatch):
    # max_lines=20 → per_category_limit=max(4, 20//6)=4；
    # 30 条 → 先每类 4 条（24），超员按 created_at DESC 全局裁到 20
    monkeypatch.setattr(
        runtime_config,
        "_overrides",
        {"memory_index_enabled": True, "memory_index_max_lines": 20},
    )
    rows = _rows_round_robin(5)
    result = render_memory_index(settings, rows=rows)
    assert result["total"] == 30
    assert result["shown"] == 20
    assert result["truncated"] is True
    assert "其余 10 条未显示" in result["text"]
    assert 'memory_read(query="...")' in result["text"]
    # 保留的应是全局最新的 20 个 id（11..30）
    for mid in range(11, 31):
        assert f"#{mid}]" in result["text"]
    for mid in range(1, 11):
        assert f"#{mid}]" not in result["text"]


def test_token_cap_drops_tail(settings, monkeypatch):
    # max_lines=20, summary_chars=100 → cap=round(20*(100/1.5+10))=1533
    monkeypatch.setattr(
        runtime_config,
        "_overrides",
        {
            "memory_index_enabled": True,
            "memory_index_max_lines": 20,
            "memory_index_summary_chars": 100,
        },
    )
    rows = _rows_round_robin(5)
    for row in rows:
        # 无句读的长正文：摘要取满 summary_chars=100，才能顶到 token 上限
        row["content"] = "很长的记忆正文" * 80
    result = render_memory_index(settings, rows=rows)
    assert result["shown"] < 20, "token 上限应从尾部丢行"
    assert result["tokens"] <= result["max_tokens"]
    assert result["truncated"] is True


def test_disabled_returns_empty(settings, monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {"memory_index_enabled": False})
    rows = [_row(1, "profile", "用户是本科生。", datetime(2026, 11, 3))]
    result = render_memory_index(settings, rows=rows)
    assert result["enabled"] is False
    assert result["text"] == ""


def test_default_is_disabled_after_eval(monkeypatch):
    """旧 memory_index 设置键已退役（V2 由 cognition_* 取代），旧模块按关闭处理。"""
    from app.runtime_config import _SPECS

    assert "memory_index_enabled" not in _SPECS
    assert _SPECS["cognition_index_max_chars"].default == 18000
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = SimpleNamespace(memory_enabled=True)
    rows = [_row(1, "profile", "用户是本科生。", datetime(2026, 11, 3))]
    result = render_memory_index(settings, rows=rows)
    assert result["enabled"] is False
    assert result["text"] == ""


def test_memory_feature_disabled_returns_empty(settings):
    settings.memory_enabled = False
    rows = [_row(1, "profile", "用户是本科生。", datetime(2026, 11, 3))]
    result = render_memory_index(settings, rows=rows)
    assert result["enabled"] is False
    assert result["text"] == ""


def test_no_active_memories_returns_empty(settings):
    rows = [
        _row(1, "profile", "已归档。", datetime(2026, 11, 3)) | {"status": "archived"}
    ]
    result = render_memory_index(settings, rows=rows)
    assert result["total"] == 0
    assert result["text"] == ""


def test_summary_first_sentence_and_truncation():
    assert _summarize("用户喜欢深色主题。后面还有很多内容不该出现", 50).startswith(
        "用户喜欢深色主题"
    )
    # 第一句不足 30 字 → 续第二句
    text = "短句。" + "第二句内容足够长，用来补足摘要的信息量。"
    out = _summarize(text, 50)
    assert "第二句" in out
    # 超长单句截断并加省略号
    long = "很长的内容" * 30
    out = _summarize(long, 50)
    assert len(out) <= 51
    assert out.endswith("…")


def test_estimate_tokens_matches_context_estimator():
    from app.agent.context.base import estimate_tokens

    samples = ["", "hello world", "中文内容一二三", "mixed 中文 and english 123"]
    for text in samples:
        assert _estimate_tokens(text) == estimate_tokens(text)

"""项目记忆按 CLAUDE.md 语义分层加载。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app import runtime_config
from app.project_memory import load_project_memory


def test_load_memory_walks_parents_and_user_global(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".zhiwen").mkdir(parents=True)
    (home / ".zhiwen" / "AGENTS.md").write_text(
        "USER-GLOBAL", encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", lambda: home)

    root = tmp_path / "proj"
    sub = root / "a" / "b"
    sub.mkdir(parents=True)
    (root / "AGENTS.md").write_text("ROOT-MEMORY", encoding="utf-8")
    (sub / "AGENTS.md").write_text("SUB-MEMORY", encoding="utf-8")

    text = load_project_memory(object(), override_path=str(sub))
    assert text is not None
    assert text.index("SUB-MEMORY") < text.index("ROOT-MEMORY")
    assert text.endswith("USER-GLOBAL") or "USER-GLOBAL" in text


def test_load_memory_missing_user_global(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    empty = tmp_path / "empty"
    empty.mkdir()
    # 临时目录在仓库内：向上回溯会命中仓库根 AGENTS.md（符合 CLAUDE.md 语义），
    # 但用户级全局文件已被隔离，不应出现 USER-GLOBAL
    text = load_project_memory(object(), override_path=str(empty))
    assert "USER-GLOBAL" not in (text or "")


def test_load_memory_respects_total_limit_setting(tmp_path, monkeypatch):
    """project_memory_max_chars 是总注入上限（此前超过 8000 会被硬截断）。"""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(runtime_config, "_overrides", {})
    sub = tmp_path / "proj"
    sub.mkdir()
    body = "\n".join(f"第 {i} 行项目约定内容（补充说明文字）" for i in range(600))
    (sub / "AGENTS.md").write_text(body, encoding="utf-8")

    small = load_project_memory(
        SimpleNamespace(project_memory_max_chars=600), override_path=str(sub)
    )
    assert small is not None
    assert len(small) <= 600
    assert "按行截断" in small

    # 设置允许的上限（如 20000）必须真正生效，不再被 8000 硬顶
    big = load_project_memory(
        SimpleNamespace(project_memory_max_chars=20000), override_path=str(sub)
    )
    assert big is not None
    assert len(big) > 8000
    assert "第 599 行项目约定内容（补充说明文字）" in big


def test_load_memory_explicit_max_chars_overrides_setting(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(runtime_config, "_overrides", {})
    sub = tmp_path / "proj"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("\n".join(f"行{i}" for i in range(100)), encoding="utf-8")

    text = load_project_memory(
        SimpleNamespace(project_memory_max_chars=20000),
        override_path=str(sub),
        max_chars=100,
    )
    assert text is not None
    assert len(text) <= 100
    assert "按行截断" in text

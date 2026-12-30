"""P0-4 回归：同名多来源技能合并必须保留全部 sources 且主来源为最高优先级单值。

旧实现把 prev["source"] 改成 "codex + hermes" 后再查 _SOURCE_PRIORITY 得 9，
后续任意来源都判为"更优先"而整条替换，导致主文件选错、旧 sources 丢失。
"""

from __future__ import annotations

from pathlib import Path

from app import skills
from app.skills import scan as S


def _reset_cache():
    S._cache = None
    S._scanned_at = 0.0


def _mk(root: Path, category: str, name: str, body: str = "body") -> None:
    d = root / category / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} desc\n---\n\n# {name}\n{body}\n",
        encoding="utf-8",
    )


def _patch_roots(monkeypatch, tmp_path, roots):
    monkeypatch.setattr(S, "DEFAULT_ROOTS", roots)


def test_higher_priority_later_keeps_sources_and_primary(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    claude = tmp_path / "claude"
    hermes = tmp_path / "hermes"
    _mk(codex, "", "canvas-design")
    _mk(claude, "", "canvas-design")
    _mk(hermes, "design", "canvas-design")
    _patch_roots(
        monkeypatch,
        tmp_path,
        [
            ("codex", str(codex), "flat"),
            ("claude", str(claude), "flat"),
            ("hermes", str(hermes), "nested"),
        ],
    )
    _reset_cache()
    try:
        hits = {s["name"]: s for s in S.scan_skills(force=True)}
        item = hits["canvas-design"]
        # codex 优先级最高（0），后扫描到的 claude/hermes 都只并入 sources
        assert item["primary_source"] == "codex"
        assert item["source"] == "codex"
        assert set(item["sources"]) == {"codex", "claude", "hermes"}
        assert item["source_label"] == "codex + hermes + claude"
        assert "codex" in Path(item["path"]).parts
    finally:
        _reset_cache()


def test_agent_plus_hermes_shared_keeps_agent_primary(tmp_path, monkeypatch):
    agent_dir = tmp_path / "agent"
    hermes_dir = tmp_path / "hermes"
    _mk(agent_dir, "other", "my-flow", "origin: agent")
    _mk(hermes_dir, "other", "my-flow", "origin: agent")
    _patch_roots(
        monkeypatch,
        tmp_path,
        [
            ("agent", str(agent_dir), "nested"),
            ("hermes", str(hermes_dir), "nested"),
        ],
    )
    _reset_cache()
    try:
        hits = {s["name"]: s for s in S.scan_skills(force=True)}
        item = hits["my-flow"]
        assert item["primary_source"] == "agent"
        assert item["source"] == "agent"
        assert set(item["sources"]) == {"agent", "hermes"}
        assert item["source_label"] == "agent + hermes"
        assert "agent" in Path(item["path"]).parts
    finally:
        _reset_cache()


def test_same_source_duplicate_dirs_do_not_duplicate_sources(tmp_path, monkeypatch):
    first = tmp_path / "codex1"
    second = tmp_path / "codex2"
    _mk(first, "", "dup-skill")
    _mk(second, "", "dup-skill")
    _patch_roots(
        monkeypatch,
        tmp_path,
        [
            ("codex", str(first), "flat"),
            ("codex", str(second), "flat"),
        ],
    )
    _reset_cache()
    try:
        hits = {s["name"]: s for s in S.scan_skills(force=True)}
        item = hits["dup-skill"]
        assert item["sources"] == ["codex"]
        assert item["primary_source"] == "codex"
        assert item["source_label"] == "codex"
    finally:
        _reset_cache()


def test_compound_source_never_leaks_into_primary_fields(tmp_path, monkeypatch):
    """主来源字段不得出现复合串（旧 bug 的复合 source 会生成非法路径/id）。"""
    roots = []
    for name in ("codex", "claude", "hermes"):
        root = tmp_path / name
        _mk(root, "", "shared-name")
        roots.append((name, str(root), "flat" if name != "hermes" else "nested"))
    _patch_roots(monkeypatch, tmp_path, roots)
    _reset_cache()
    try:
        for s in S.scan_skills(force=True):
            assert " + " not in s["primary_source"]
            assert " + " not in s["source"]
            assert s["primary_source"] == s["source"]
            assert s["primary_source"] in S._SOURCE_PRIORITY
    finally:
        _reset_cache()


def test_priority_order_is_codex_ztw_agent_hermes_claude(tmp_path, monkeypatch):
    # 所有来源都有同名技能；codex（最低数值）必须胜出且保留全部 sources
    roots = []
    for name in ("claude", "hermes", "agent", "zhiwen", "codex"):
        root = tmp_path / name
        _mk(root, "", "all-sources") if name in ("claude", "codex") else _mk(root, "coding", "all-sources")
        roots.append((name, str(root), "flat" if name in ("claude", "codex") else "nested"))
    _patch_roots(monkeypatch, tmp_path, roots)
    _reset_cache()
    try:
        hit = next(s for s in S.scan_skills(force=True) if s["name"] == "all-sources")
        assert hit["primary_source"] == "codex"
        assert set(hit["sources"]) == {"codex", "zhiwen", "agent", "hermes", "claude"}
    finally:
        _reset_cache()

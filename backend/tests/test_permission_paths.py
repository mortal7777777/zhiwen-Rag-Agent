"""权限模型 v2 · Phase 0 §5.1/§5.2：默认工作区、真实路径保护、受保护路径分类。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.permission.paths import (
    AGENT_WORKSPACE_DIRNAME,
    classify_path,
    forbidden_workspace_root_reason,
    real_path,
    resolve_workspace,
    secret_basename_reason,
    unsafe_path_shape,
)
from app.tools_extra import _resolve_workspace, _safe_path


def _settings(tmp_path, **overrides):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    meta = tmp_path / "meta"
    meta.mkdir(exist_ok=True)
    base = dict(
        tool_workspace=str(ws),
        data_dir=data,
        meta_dir=meta,
        command_allowlist="",
        command_timeout=60,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _make_dir_link(link: Path, target: Path) -> bool:
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
            )
            return proc.returncode == 0 and link.exists()
        link.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        return False


# ---------------- 默认工作区（C5 / A1） ----------------


def test_default_workspace_is_data_dir_agent_workspace(tmp_path):
    settings = SimpleNamespace(tool_workspace="", data_dir=tmp_path / "data")
    ws = _resolve_workspace(settings)
    assert ws == real_path(tmp_path / "data" / AGENT_WORKSPACE_DIRNAME)
    assert ws.is_dir()
    # 不再落到 backend/ 源码目录
    import app

    backend_dir = real_path(Path(app.__file__).resolve().parents[1])
    assert ws != backend_dir
    assert backend_dir not in ws.parents


def test_workspace_prefers_tool_workspace_then_project_dir(tmp_path):
    settings = _settings(tmp_path)
    assert _resolve_workspace(settings) == real_path(settings.tool_workspace)
    settings2 = _settings(tmp_path, tool_workspace="")
    proj = tmp_path / "proj"
    proj.mkdir()
    assert _resolve_workspace(settings2, str(proj)) == real_path(proj)


def test_forbidden_workspace_root_falls_back(tmp_path):
    settings = _settings(tmp_path, tool_workspace=str(Path.home()))
    ws = _resolve_workspace(settings)
    assert ws == real_path(tmp_path / "data" / AGENT_WORKSPACE_DIRNAME)


@pytest.mark.skipif(os.name != "nt", reason="Windows 盘符根")
def test_windows_drive_root_rejected(tmp_path):
    assert forbidden_workspace_root_reason("C:\\")
    assert "盘根" in (forbidden_workspace_root_reason("C:\\") or "")
    assert forbidden_workspace_root_reason(str(Path.home()))
    assert forbidden_workspace_root_reason(os.environ.get("SystemRoot", r"C:\Windows"))
    settings = _settings(tmp_path, tool_workspace="C:\\")
    assert _resolve_workspace(settings) == real_path(
        tmp_path / "data" / AGENT_WORKSPACE_DIRNAME
    )


def test_normal_directory_is_allowed_workspace(tmp_path):
    ws = tmp_path / "my_project"
    ws.mkdir()
    assert forbidden_workspace_root_reason(str(ws)) is None


def test_unsafe_path_shapes():
    assert unsafe_path_shape("notes.md") is None
    assert unsafe_path_shape("..\\escape") is None  # 交给 _safe_path 判定越界
    if os.name == "nt":
        assert unsafe_path_shape("\\\\server\\share\\x")
        assert unsafe_path_shape("\\\\?\\C:\\Windows")
        assert unsafe_path_shape("C:relative")
        assert unsafe_path_shape("notes.txt:stream")
        assert unsafe_path_shape("file\x00name")


# ---------------- _safe_path 真实路径比较 ----------------


def test_safe_path_rejects_traversal_and_accepts_inside(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "sub").mkdir()
    assert _safe_path(ws, "sub/a.txt") == real_path(ws / "sub" / "a.txt")
    with pytest.raises(ValueError):
        _safe_path(ws, "../outside.txt")
    if os.name == "nt":
        with pytest.raises(ValueError):
            _safe_path(ws, "\\\\?\\C:\\Windows\\win.ini")
        with pytest.raises(ValueError):
            _safe_path(ws, "notes.txt:stream")


def test_safe_path_rejects_symlink_or_junction_escape(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")
    link = ws / "link"
    if not _make_dir_link(link, outside):
        pytest.skip("无法创建符号链接/junction（Windows 需开发者模式）")
    with pytest.raises(ValueError):
        _safe_path(ws, "link/secret.txt")


# ---------------- 受保护路径分类 ----------------


def test_secret_basenames(tmp_path):
    assert secret_basename_reason(".env")
    assert secret_basename_reason(".env.local")
    assert secret_basename_reason(".env.production")
    assert secret_basename_reason(".env.example") is None
    assert secret_basename_reason("id_rsa")
    assert secret_basename_reason("server.pem")
    assert secret_basename_reason("private.key")
    assert secret_basename_reason(".git-credentials")
    assert secret_basename_reason("notes.md") is None

    settings = _settings(tmp_path)
    ws = Path(settings.tool_workspace)
    for rel in (".env", ".env.local", "keys/server.pem", "id_rsa", ".ssh/config", ".git-credentials"):
        prot = classify_path(settings, ws / rel)
        assert prot.kind == "secret", rel
        assert prot.read_blocked and prot.write_hard_blocked
    # .env.example 不拦
    assert classify_path(settings, ws / ".env.example").kind == ""


def test_control_plane_dynamic_paths(tmp_path):
    settings = _settings(tmp_path)
    data = Path(settings.data_dir)
    meta = Path(settings.meta_dir)
    ws = Path(settings.tool_workspace)

    for path in (
        data / "zhiwen.db",
        data / "zhiwen.db-wal",
        data / "agent_skills" / "x.md",
        data / "extensions" / "e.json",
        meta / "traces" / "2026-12-22.jsonl",
        ws / ".agent_trash" / "2026-12-22" / "a.txt",
        ws / ".mcp-servers" / "x.json",
        Path.home() / ".zhiwen" / "AGENTS.md",
    ):
        prot = classify_path(settings, path)
        assert prot.kind == "control", str(path)
        assert prot.read_blocked and prot.write_hard_blocked, str(path)

    # 默认工作区本身是普通区域
    ag = data / AGENT_WORKSPACE_DIRNAME / "notes.md"
    assert classify_path(settings, ag).kind == ""
    # tool_results 保留只读 carve-out
    tr = data / "tool_results" / "conv_1" / "out.txt"
    prot = classify_path(settings, tr)
    assert prot.kind == "control" and not prot.read_blocked and prot.write_hard_blocked

    # user_tools 目录
    from app.user_tool_loader import USER_TOOLS_DIR

    prot = classify_path(settings, Path(USER_TOOLS_DIR) / "evil.py")
    assert prot.kind == "control" and prot.read_blocked


def test_project_memory_and_source_and_git_hooks(tmp_path):
    settings = _settings(tmp_path)
    ws = Path(settings.tool_workspace)

    prot = classify_path(settings, ws / "AGENTS.md")
    assert prot.kind == "memory"
    assert not prot.read_blocked and prot.write_requires_confirm

    prot = classify_path(settings, ws / ".git" / "hooks" / "pre-commit")
    assert prot.kind == "git_control" and prot.write_requires_confirm
    prot = classify_path(settings, ws / ".git" / "config")
    assert prot.kind == "git_control" and prot.write_requires_confirm
    prot = classify_path(settings, ws / "scripts" / "githooks" / "pre-commit")
    assert prot.kind == "git_control" and prot.write_requires_confirm

    from app.config import PROJECT_ROOT

    prot = classify_path(settings, PROJECT_ROOT / "backend" / "app" / "api" / "settings.py")
    assert prot.kind == "harness_source" and prot.write_requires_confirm
    assert not prot.read_blocked


def test_default_workspace_inside_repo_is_exempt(tmp_path, monkeypatch):
    from app.config import PROJECT_ROOT

    settings = SimpleNamespace(
        tool_workspace="", data_dir=PROJECT_ROOT / "data", meta_dir=tmp_path / "meta"
    )
    target = PROJECT_ROOT / "data" / AGENT_WORKSPACE_DIRNAME / "demo" / "a.txt"
    assert classify_path(settings, target).kind == ""


# ---------------- high_risk_file_operation 真实路径判定 ----------------


def test_high_risk_file_operation_with_workspace(tmp_path):
    from app.command_risk import high_risk_file_operation
    from app.config import PROJECT_ROOT

    settings = _settings(tmp_path)
    ws = Path(settings.tool_workspace)
    # 密钥
    reason = high_risk_file_operation(
        "write_file", {"path": ".env.local"}, workspace=ws, settings=settings
    )
    assert reason and "密钥" in reason
    # 项目记忆
    reason = high_risk_file_operation(
        "write_file", {"path": "AGENTS.md"}, workspace=ws, settings=settings
    )
    assert reason and "AGENTS.md" in reason
    # 控制面（data_dir 动态）
    reason = high_risk_file_operation(
        "write_file",
        {"path": str(Path(settings.data_dir) / "zhiwen.db")},
        workspace=ws,
        settings=settings,
    )
    assert reason and "控制面" in reason
    # 普通文件不命中
    assert (
        high_risk_file_operation(
            "write_file", {"path": "notes.md"}, workspace=ws, settings=settings
        )
        is None
    )
    # 知问源码（工作区=仓库根）
    reason = high_risk_file_operation(
        "write_file",
        {"path": "backend/app/main.py"},
        workspace=PROJECT_ROOT,
        settings=settings,
    )
    assert reason and "源码" in reason


# ---------------- 只读工具拒绝密钥/控制面 ----------------


def test_read_file_and_grep_reject_secrets(tmp_path):
    from app import tools_extra

    settings = _settings(tmp_path)
    ws = Path(settings.tool_workspace)
    (ws / ".env").write_text("TOPSECRET=1\n", encoding="utf-8")
    (ws / ".env.example").write_text("TOPSECRET_EXAMPLE=1\n", encoding="utf-8")
    (ws / "notes.txt").write_text("TOPSECRET=1\n", encoding="utf-8")
    (ws / ".ssh").mkdir()
    (ws / ".ssh" / "known").write_text("TOPSECRET=1\n", encoding="utf-8")

    read = tools_extra.make_read_file_tool(settings)
    out = read.invoke({"path": ".env"})
    assert "error" in out and "拒绝读取" in out["error"]
    out = read.invoke({"path": ".ssh/known"})
    assert "error" in out and "拒绝读取" in out["error"]
    # .env.example 可读
    out = read.invoke({"path": ".env.example"})
    assert "error" not in out and "TOPSECRET_EXAMPLE" in out["content"]

    grep = tools_extra.make_grep_search_tool(settings)
    res = grep.invoke({"pattern": "TOPSECRET", "path": "."})
    files = {m["file"] for m in res.get("matches") or []}
    assert "notes.txt" in files
    assert ".env" not in files
    assert not any(f.startswith(".ssh/") for f in files)
    # .env.example 不是密钥，允许检索
    assert ".env.example" in files

    # 直接搜索受保护目录被拒绝
    res = grep.invoke({"pattern": "TOPSECRET", "path": ".ssh"})
    assert "error" in res and "拒绝读取" in res["error"]


def test_write_edit_delete_file_tool_reject_secrets_and_control(tmp_path):
    from app import tools_extra

    settings = _settings(tmp_path)
    ws = Path(settings.tool_workspace)
    (ws / ".env").write_text("A=1\n", encoding="utf-8")
    data = Path(settings.data_dir)
    (data / "zhiwen.db").write_text("db", encoding="utf-8")

    write = tools_extra.make_write_file_tool(settings)
    edit = tools_extra.make_edit_file_tool(settings)
    delete = tools_extra.make_delete_file_tool(settings)
    file_tool = tools_extra.make_file_tool(settings)

    assert "拒绝修改" in write.invoke({"path": ".env", "content": "A=2"})["error"]
    assert "拒绝修改" in edit.invoke(
        {"path": ".env", "old_string": "A=1", "new_string": "A=2"}
    )["error"]
    assert "拒绝修改" in delete.invoke({"path": ".env"})["error"]
    assert "拒绝修改" in file_tool.invoke(
        {"operation": "write", "path": ".env", "content": "A=3"}
    )["error"]
    assert "拒绝读取" in file_tool.invoke(
        {"operation": "read", "path": ".env"}
    )["error"]
    # 控制面数据库：工作区包含 data_dir 时（如工作区=仓库根）直接拒绝
    settings_root = _settings(tmp_path, tool_workspace=str(tmp_path))
    write_root = tools_extra.make_write_file_tool(settings_root)
    out = write_root.invoke({"path": "data/zhiwen.db", "content": "x"})
    assert "error" in out and "拒绝修改" in out["error"]
    # 试图用 .. 穿越到工作区外也拒绝
    out = write.invoke({"path": "../outside.md", "content": "x"})
    assert "error" in out and "路径超出工作目录" in out["error"]
    # 普通文件照常写入
    ok = write.invoke({"path": "notes.md", "content": "hello"})
    assert "error" not in ok
    assert (ws / "notes.md").read_text(encoding="utf-8") == "hello"


def test_desktop_config_dir_is_control_protected(tmp_path, monkeypatch):
    """桌面端 userData（zhiwen-desktop）按控制面保护：config.json 可能存 apiToken。"""
    appdata = tmp_path / "appdata"
    (appdata / "zhiwen-desktop").mkdir(parents=True)
    cfg = appdata / "zhiwen-desktop" / "config.json"
    cfg.write_text('{"apiToken":"x"}', encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(appdata))
    settings = _settings(tmp_path)
    prot = classify_path(settings, cfg)
    assert prot.kind == "control"
    assert prot.read_blocked and prot.write_hard_blocked
    assert classify_path(settings, appdata / "zhiwen-desktop").write_hard_blocked


def test_desktop_config_dir_keeps_default_workspace_exempt(tmp_path, monkeypatch):
    """冻结核心的 data_dir/agent_workspace 可能位于桌面 userData 下：保持普通工作区。"""
    appdata = tmp_path / "appdata"
    user_data = appdata / "zhiwen-desktop"
    data_dir = user_data / "data"
    ws = data_dir / "agent_workspace"
    ws.mkdir(parents=True)
    (user_data / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(appdata))
    settings = _settings(tmp_path, data_dir=data_dir)
    assert classify_path(settings, ws / "notes.md").kind == ""
    assert classify_path(settings, user_data / "config.json").kind == "control"
    assert classify_path(settings, data_dir / "zhiwen.db").kind == "control"

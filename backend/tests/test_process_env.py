"""权限模型 v2 · Phase 0 §5.3：子进程环境变量白名单（密钥不进入子进程）。"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from app.permission.env import build_subprocess_env


def test_build_env_strips_secrets(monkeypatch):
    import tempfile

    monkeypatch.setenv("TMPDIR", tempfile.gettempdir())
    monkeypatch.setenv("MYSQL_URL", "mysql://root:pass@127.0.0.1/db")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret")
    monkeypatch.setenv("SENSENOVA_API_KEY", "sk-secret-2")
    monkeypatch.setenv("ZHIWEN_API_TOKEN", "tok-secret")
    monkeypatch.setenv("PROMPT_ADMIN_TOKEN", "tok-secret-2")
    monkeypatch.setenv("SOME_CUSTOM_TOKEN", "tok-secret-3")
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("SEARXNG_PROXY", "http://proxy")
    monkeypatch.setenv("MY_PASSTHROUGH_VAR", "visible")
    monkeypatch.delenv("ZHIWEN_SUBPROCESS_ENV_PASSTHROUGH", raising=False)

    env = build_subprocess_env()
    for name in (
        "MYSQL_URL",
        "DEEPSEEK_API_KEY",
        "SENSENOVA_API_KEY",
        "ZHIWEN_API_TOKEN",
        "PROMPT_ADMIN_TOKEN",
        "SOME_CUSTOM_TOKEN",
        "DATABASE_URL",
        "SEARXNG_PROXY",
        "MY_PASSTHROUGH_VAR",
    ):
        assert name not in env, name
    # 基础变量仍在（保证 bash/git/python 可用）
    assert "PATH" in env
    assert "TEMP" in env or "TMPDIR" in env or "TMP" in env


def test_build_env_passthrough_and_extra(monkeypatch):
    monkeypatch.setenv("ZHIWEN_SUBPROCESS_ENV_PASSTHROUGH", "MY_VAR, DEEPSEEK_API_KEY")
    monkeypatch.setenv("MY_VAR", "ok")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret")
    env = build_subprocess_env({"GIT_OPTIONAL_LOCKS": "0", "MYSQL_URL": "x"})
    assert env.get("MY_VAR") == "ok"
    assert "DEEPSEEK_API_KEY" not in env  # 密钥名即使显式声明也不透传
    assert "MYSQL_URL" not in env
    assert env["GIT_OPTIONAL_LOCKS"] == "0"


def test_bash_subprocess_does_not_inherit_secrets(tmp_path, monkeypatch):
    from app import tools_extra

    monkeypatch.setenv("MYSQL_URL", "mysql://SECRET_SENTINEL")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-SECRET_SENTINEL")
    monkeypatch.setenv("ZHIWEN_API_TOKEN", "tok-SECRET_SENTINEL")
    settings = SimpleNamespace(
        tool_workspace=str(tmp_path),
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        command_allowlist="",
        command_timeout=30,
    )
    result = tools_extra._run_command(
        settings, 'echo "M$MYSQL_URL-${DEEPSEEK_API_KEY}-$ZHIWEN_API_TOKEN"'
    )
    output = str(result.get("output") or "")
    assert result.get("exit_code") == 0, result
    assert "SECRET_SENTINEL" not in output


def test_bg_jobs_hooks_and_git_probe_use_whitelist(monkeypatch, tmp_path):
    captured: dict = {}

    class _FakePopen:
        def __init__(self, *args, **kwargs):
            captured["env"] = kwargs.get("env")
            self.pid = 1234
            self.returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setenv("MYSQL_URL", "mysql://SECRET")
    monkeypatch.setenv("ZHIWEN_API_TOKEN", "tok")
    # bg_jobs：_bg_start 的 Popen 走白名单
    from app.tools_extra import bg_jobs

    monkeypatch.setattr(bg_jobs.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(bg_jobs, "_start_watcher", lambda *a, **k: None)
    # 本测试只验证子进程环境白名单；权限判定由 test_permission_phase2 覆盖
    monkeypatch.setattr(bg_jobs, "_bg_permission_check", lambda *a, **k: None)
    monkeypatch.setattr(bg_jobs, "_proc_svc", lambda: SimpleNamespace(
        sync_bash_bg_start=lambda **k: None,
        bg_log_still_needed=lambda jid: False,
    ))
    settings = SimpleNamespace(
        tool_workspace=str(tmp_path),
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        command_sandbox="subprocess",
    )
    out = bg_jobs._bg_start(settings, "echo hi", "", None, None, 1, 5)
    assert out.get("job_id"), out
    env = captured.get("env") or {}
    assert "MYSQL_URL" not in env and "ZHIWEN_API_TOKEN" not in env
    with bg_jobs._BG_LOCK:
        bg_jobs._BG_JOBS.pop(out["job_id"], None)

    # hooks：_run_one 的 subprocess.run 走白名单
    from app import hooks

    hook_env: dict = {}

    def _fake_run(*args, **kwargs):
        hook_env.update(kwargs.get("env") or {})
        return SimpleNamespace(stdout='{"decision": "ignore"}', returncode=0)

    monkeypatch.setattr(hooks.subprocess, "run", _fake_run)
    hooks._run_one({"name": "h", "command": "python -c pass"}, "pre_tool_use", "bash", {})
    assert "MYSQL_URL" not in hook_env and "ZHIWEN_API_TOKEN" not in hook_env

    # workspace_info：git 探活的 env 走白名单
    from app import workspace_info

    git_env: dict = {}

    def _fake_git_run(*args, **kwargs):
        git_env.update(kwargs.get("env") or {})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(workspace_info.subprocess, "run", _fake_git_run)
    workspace_info._run_git(tmp_path, ["status"])
    assert "MYSQL_URL" not in git_env
    assert git_env.get("GIT_TERMINAL_PROMPT") == "0"

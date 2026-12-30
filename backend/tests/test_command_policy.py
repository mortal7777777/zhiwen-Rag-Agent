"""权限模型 v2 · Phase 0 §5.3：严格 T0 只读命令策略（评审实测绕过 + 负例语料）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.command_risk import allowlist_eligible, safe_readonly_command
from app.tools_extra import command_allowed


def _settings(tmp_path, workspace=None, **overrides):
    base = dict(
        command_allowlist="",
        tool_workspace=str(workspace) if workspace else "",
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


# 评审 2026-12-22 实测曾 allowed=(True, '') 的绕过命令
MEASURED_BYPASSES = [
    "echo $MYSQL_URL",
    "cat ~/.ssh/id_rsa",
    "cat C:/Users/demo/.ssh/id_rsa",
    "cat ../.env.local",
    "grep -r password C:/Users",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=calc.exe git status",
    "PATH=/tmp/x git status",
]

NEGATIVE_CORPUS = MEASURED_BYPASSES + [
    "IFS=: ls",
    "CDPATH=/tmp git status",
    "echo ${MYSQL_URL}",
    "echo $((1+2))",
    "cat ~root/.ssh/id_rsa",
    "ls *.py",
    "ls ?.txt",
    "ls [ab].txt",
    "echo {a,b}",
    "echo hi\r",
    "echo hi\nls",
    "cat <(cat /etc/passwd)",
    "cat .env",
    "cat .env.local",
    "cat sub/.env.production",
    "cat id_rsa",
    "cat server.pem",
    "cat .ssh/config",
    "cat .git-credentials",
    "cat data/zhiwen.db",
    "cat ../outside.txt",
    "cat /etc/passwd",
    "git -c core.pager=sh log",
    "git --exec-path=/tmp status",
    "git diff --output=out.diff",
    "git diff --ext-diff",
    "git diff --textconv",
    "git branch -d old",
    "git branch new",
    "git remote add origin x",
    "git push origin main",
    "sort -o out.txt a.txt",
    "tree -o out.txt",
    "uniq a.txt out.txt",
    "grep -f .env notes.txt",
    "grep --file=.env notes.txt",
    "wc --files0-from=list.txt",
    "file -f list.txt",
    "ls -L",
    "tree -l",
    "sudo ls",
    "env FOO=1 ls",
    "command ls",
    "nohup ls",
    "xargs ls",
    "ls | cat",
    "ls > a.txt",
    "ls; pwd",
    "/bin/ls",
    "python -c 'print(1)'",
]


@pytest.mark.parametrize("command", NEGATIVE_CORPUS)
def test_bypass_and_negative_corpus_not_auto_allowed(command, tmp_path):
    settings = _settings(tmp_path, workspace=tmp_path)
    ok, reason = command_allowed(settings, command, workspace=tmp_path)
    assert ok is False, (command, reason)
    assert safe_readonly_command(command) is not None, command


@pytest.mark.parametrize("command", NEGATIVE_CORPUS)
def test_negative_corpus_never_eligible_for_permanent_allow(command):
    if command in ("git push origin main",):
        # 普通 T2 命令可由用户显式「本工作区记住」（eligible 只排除结构上永不可匹配的形态）
        return
    assert allowlist_eligible(command) is not None, command


POSITIVE = [
    "echo hello",
    'echo "a;b"',
    'echo ">"',
    "pwd",
    "ls -la",
    "dir /b",
    "cat notes.txt",
    "head -n 5 notes.txt",
    "tail -n 5 notes.txt",
    "wc -l notes.txt",
    "grep -n foo notes.txt",
    "grep -rn foo .",
    "git status",
    "git diff --stat",
    "git log --oneline -5",
    "git branch -a",
    "git remote -v",
    "sort notes.txt",
    "uniq notes.txt",
    "ps aux",
    "whoami",
    "where python",
    "ls 2>/dev/null",
    "ls > /dev/null",
    "ls 2>&1",
    "git log --oneline 2>&1",
    "ls >/dev/null 2>&1",
]


@pytest.mark.parametrize("command", POSITIVE)
def test_positive_readonly_commands(command, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    (ws / "notes.txt").write_text("foo\n", encoding="utf-8")
    settings = _settings(tmp_path, workspace=ws)
    assert safe_readonly_command(command, workspace=ws, settings=settings) is None, command
    assert command_allowed(settings, command, workspace=ws)[0] is True, command


def test_workspace_path_checks_block_symlink_and_control_plane(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    (data / "zhiwen.db").write_text("db", encoding="utf-8")
    (ws / "notes.txt").write_text("ok", encoding="utf-8")
    settings = _settings(tmp_path, workspace=ws)

    # 同目录内的普通文件可读
    assert command_allowed(settings, "cat notes.txt", workspace=ws)[0] is True
    # 控制面数据（工作区 = 上层目录时）被拒绝
    settings_root = _settings(tmp_path, workspace=tmp_path)
    ok, reason = command_allowed(settings_root, "cat data/zhiwen.db", workspace=tmp_path)
    assert ok is False and ("受保护" in reason or "控制面" in reason)
    # 默认工作区内的文件可读（data/agent_workspace 豁免）
    agent_ws = data / "agent_workspace"
    agent_ws.mkdir()
    (agent_ws / "x.txt").write_text("x", encoding="utf-8")
    ok, _ = command_allowed(settings_root, "cat data/agent_workspace/x.txt", workspace=tmp_path)
    assert ok is True


def test_workspace_symlink_to_outside_blocked(tmp_path):
    import os
    import subprocess

    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    link = ws / "link"
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                capture_output=True,
                text=True,
            )
            ok = proc.returncode == 0 and link.exists()
        else:
            link.symlink_to(outside, target_is_directory=True)
            ok = link.exists()
    except (OSError, NotImplementedError):
        ok = False
    if not ok:
        pytest.skip("当前环境无法创建符号链接/junction")
    settings = _settings(tmp_path, workspace=ws)
    ok, reason = command_allowed(settings, "cat link/secret.txt", workspace=ws)
    assert ok is False and "工作区外" in reason


def test_user_allowlist_cannot_override_new_t0_rejections(tmp_path):
    settings = _settings(tmp_path, workspace=tmp_path, command_allowlist="echo, cat, git status, PATH=/tmp/x git status")
    for cmd in (
        "echo $MYSQL_URL",
        "cat ~/.ssh/id_rsa",
        "cat ../.env.local",
        "PATH=/tmp/x git status",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=calc.exe git status",
    ):
        ok, reason = command_allowed(settings, cmd, workspace=tmp_path)
        assert ok is False, (cmd, reason)
        assert "不能覆盖" in reason
    # 普通用户白名单仍然生效（策略性拒绝可覆盖）
    trusted = _settings(tmp_path, workspace=tmp_path, command_allowlist="pytest")
    assert command_allowed(trusted, "pytest -q", workspace=tmp_path)[0] is True
    assert command_allowed(trusted, "pytest_evil", workspace=tmp_path)[0] is False


def test_allowlist_eligible_new_rules(tmp_path):
    assert allowlist_eligible("git status") is None
    assert allowlist_eligible("pytest -q") is None
    assert allowlist_eligible("echo $MYSQL_URL") is not None
    assert allowlist_eligible("PATH=/tmp/x git status") is not None
    assert allowlist_eligible("echo `id`") is not None
    assert allowlist_eligible("cat ~/.ssh/id_rsa") is not None
    assert allowlist_eligible("sudo ls") is not None

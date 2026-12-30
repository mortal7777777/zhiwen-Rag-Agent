"""文件/命令工具的安全边界与白名单逻辑单测（临时目录，不碰真实工作区）。"""

from __future__ import annotations

import pytest

import app.tools_extra as tools_extra


class FakeSettings:
    def __init__(self, workspace, allowlist="", timeout=60):
        self.tool_workspace = workspace
        self.command_allowlist = allowlist
        self.command_timeout = timeout


def test_safe_path_relative_and_absolute(tmp_path):
    ws = tmp_path
    target = ws / "sub" / "notes.md"
    assert tools_extra._safe_path(ws, "sub/notes.md") == target.resolve()
    assert tools_extra._safe_path(ws, str(target)) == target.resolve()


def test_safe_path_rejects_escape(tmp_path):
    ws = tmp_path
    with pytest.raises(ValueError):
        tools_extra._safe_path(ws, "../outside.txt")


def test_command_allowlist():
    settings = FakeSettings(".", allowlist="python, ls, echo")
    # 解释器前缀不能自动放行：命令体不受前缀约束（python -c 可做任意事）
    ok, reason = tools_extra.command_allowed(settings, "python run.py")
    assert ok is False and "解释器" in reason
    assert tools_extra.command_allowed(settings, "ls -la") == (True, "")
    ok, reason = tools_extra.command_allowed(settings, "rm -rf x")
    assert ok is False and "白名单" in reason
    assert tools_extra.command_allowed(settings, "") == (False, "命令为空")


def test_allowlist_rejects_compound_commands():
    """前缀匹配挡不住复合命令：以白名单前缀开头但会写文件/串联破坏性操作。"""
    settings = FakeSettings(".", allowlist="python, ls, echo")

    # 重定向写文件
    for cmd in ("ls > files.txt", "ls >> log.txt", "echo hi > important.txt"):
        ok, reason = tools_extra.command_allowed(settings, cmd)
        assert ok is False, cmd
        assert "重定向" in reason, cmd

    # 管道 / 串联 / 命令替换 / 多行
    for cmd in ("ls | xargs rm -rf", "ls; rm -rf x", "echo $(rm -rf x)", "ls && rm x"):
        ok, reason = tools_extra.command_allowed(settings, cmd)
        assert ok is False, cmd
    ok, reason = tools_extra.command_allowed(settings, "ls\nrm -rf x")
    assert ok is False and "多行" in reason

    # 引号内的操作符是普通字符，不能误伤
    assert tools_extra.command_allowed(settings, 'echo "a;b"') == (True, "")
    assert tools_extra.command_allowed(settings, 'echo ">"') == (True, "")

    # 无害重定向放行（内置只读集合路径，不依赖用户白名单）
    bare = FakeSettings(".", allowlist="")
    for cmd in (
        "ls 2>/dev/null",
        "ls > /dev/null",
        "ls 2>&1",
        "git log --oneline 2>&1",
        "ls >/dev/null 2>&1",
    ):
        assert tools_extra.command_allowed(bare, cmd) == (True, ""), cmd

    # 写文件的重定向仍然拒绝；Git Bash 下 `>nul` 会创建真实文件，不是空设备
    for cmd in ("ls > out.txt", "ls >/dev/nullfoo", "dir >nul", "dir >nul 2>&1"):
        ok, reason = tools_extra.command_allowed(bare, cmd)
        assert ok is False, cmd
        assert "重定向" in reason, (cmd, reason)

    # 内置只读集合里会写文件 / 执行外部程序的参数
    for cmd in (
        "tree -o out.txt",
        "sort -o out.txt a.txt",
        "sort -ro out.txt a.txt",
        "sort --compress-program=sh a.txt",
    ):
        ok, reason = tools_extra.command_allowed(bare, cmd)
        assert ok is False, cmd


def test_user_allowlist_cannot_override_dangerous_usage():
    """白名单前缀只能覆盖「不在只读集合」，不能放行内置判定的危险用法。"""
    settings = FakeSettings(
        ".", allowlist="tree, git diff, git branch, echo, uniq, sort"
    )
    for cmd in (
        "tree -o out.txt",
        "git diff --output=out.diff",
        "git diff --ext-diff",
        "git branch -d old",
        "uniq a.txt out.txt",
        "sort -o out.txt a.txt",
        "echo `rm -rf x`",
    ):
        ok, reason = tools_extra.command_allowed(settings, cmd)
        assert ok is False, (cmd, reason)
        assert "不能覆盖" in reason, (cmd, reason)

    # 普通只读用法、以及「不在只读集合」的策略性放行不受影响
    assert tools_extra.command_allowed(settings, "git diff --stat") == (True, "")
    trusted = FakeSettings(".", allowlist="git push, pytest")
    assert tools_extra.command_allowed(trusted, "git push origin main")[0] is True
    assert tools_extra.command_allowed(trusted, "pytest -q")[0] is True


def test_atomic_write(tmp_path):
    target = tmp_path / "a" / "b.txt"
    tools_extra._atomic_write(target, "hello")
    assert target.read_text(encoding="utf-8") == "hello"
    leftovers = [p for p in target.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_diff_context():
    text = "第一行\n需要替换的旧内容\n第三行"
    before, after = tools_extra._diff_context(text, "旧内容", "新内容", False)
    assert "旧内容" in before and "新内容" in after


def test_run_command_echo(tmp_path):
    settings = FakeSettings(str(tmp_path), allowlist="echo")
    result = tools_extra._run_command(settings, "echo hello")
    assert result["exit_code"] == 0
    assert "hello" in result["output"]


def test_docker_run_cmd_isolation_flags(tmp_path):
    settings = FakeSettings(str(tmp_path))
    settings.command_sandbox = "docker"
    settings.sandbox_image = "python:3.11-slim"
    settings.sandbox_workspace_readonly = False
    cmd = tools_extra._docker_run_cmd(settings, "echo hi", tmp_path)
    assert "--read-only" in cmd
    assert "--network=none" in cmd
    assert "--cap-drop" in cmd
    assert "--pids-limit=256" in cmd
    assert f"{str(tmp_path.resolve())}:/workspace" in cmd
    assert cmd[cmd.index("-w") + 1] == "/workspace"


def test_docker_run_cmd_readonly_workspace(tmp_path):
    settings = FakeSettings(str(tmp_path))
    settings.command_sandbox = "docker"
    settings.sandbox_image = "python:3.11-slim"
    settings.sandbox_workspace_readonly = True
    cmd = tools_extra._docker_run_cmd(settings, "echo hi", tmp_path)
    assert f"{str(tmp_path.resolve())}:/workspace:ro" in cmd
    assert cmd[cmd.index("-w") + 1] == "/scratch"
    assert "/scratch:rw,size=256m" in cmd


def test_list_dir_read_grep(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def foo():\n    return 42\n", encoding="utf-8")
    settings = FakeSettings(str(tmp_path))
    ls = tools_extra.make_list_dir_tool(settings).invoke({"path": "."})
    assert any(e["name"] == "src" and e["is_dir"] for e in ls["entries"])
    read = tools_extra.make_read_file_tool(settings).invoke({"path": "src/app.py"})
    assert "def foo" in read["content"]
    grep = tools_extra.make_grep_search_tool(settings).invoke({"pattern": "foo", "path": "."})
    assert grep["matches"][0]["file"] == "src/app.py"


def test_read_file_decodes_gbk(tmp_path):
    """GBK/GB18030 老文本不能静默乱码（read_file 复用加载器的多编码探测）。"""
    (tmp_path / "gbk.txt").write_bytes("第一章 总则\n这是 GBK 编码的中文。".encode("gbk"))
    settings = FakeSettings(str(tmp_path))
    read = tools_extra.make_read_file_tool(settings).invoke({"path": "gbk.txt"})
    assert "第一章 总则" in read["content"]
    assert "GBK 编码" in read["content"]


def test_read_file_allows_tool_results_outside_workspace(tmp_path):
    """落盘的大工具输出（data_dir/tool_results）在工作区外也允许只读读取。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    data_dir = tmp_path / "data_outside"
    target = data_dir / "tool_results" / "conv_1" / "call_1.txt"
    target.parent.mkdir(parents=True)
    target.write_text("第一段\n第二段\n", encoding="utf-8")
    settings = FakeSettings(str(ws))
    settings.data_dir = data_dir
    tool = tools_extra.make_read_file_tool(settings)

    read = tool.invoke({"path": str(target)})
    assert "error" not in read
    assert "第一段" in read["content"]

    # 同目录外其他路径仍拒绝（穿越/越界保护不放宽）
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    blocked = tool.invoke({"path": str(secret)})
    assert "error" in blocked and "路径超出工作目录" in blocked["error"]
    # tool_results 内的 ../ 穿越出根目录也拒绝
    escaped = data_dir / "tool_results" / ".." / ".." / "secret.txt"
    blocked2 = tool.invoke({"path": str(escaped)})
    assert "error" in blocked2


def test_grep_missing_or_non_directory_path_errors(tmp_path):
    """路径写错要给明确 error，不能退到父目录搜出误导性结果。"""
    settings = FakeSettings(str(tmp_path))
    tool = tools_extra.make_grep_search_tool(settings)
    missing = tool.invoke({"pattern": "x", "path": "no-such-dir"})
    assert "error" in missing and "路径不存在" in missing["error"]
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    file_path = tool.invoke({"pattern": "x", "path": "a.txt"})
    assert "error" in file_path and "不是目录" in file_path["error"]


# ---------------- MCP 失败提示（mcp_manager）----------------


def test_mcp_error_hint_for_blocked_file_protocol():
    from app.mcp_manager import _append_error_hint

    blocked = 'Error: Access to "file:" protocol is blocked. Attempted URL: "file:///x.html"'
    out = _append_error_hint(blocked)
    assert "python -m http.server" in out
    assert "不要再尝试 file://" in out
    # 幂等：重复处理不叠加提示
    assert _append_error_hint(out).count("python -m http.server") == 1


def test_mcp_error_hint_for_node_require():
    from app.mcp_manager import _append_error_hint

    out = _append_error_hint("ReferenceError: require is not defined")
    assert "read_file" in out
    assert "require/import 不可用" in out


def test_mcp_error_hint_ignores_normal_output():
    from app.mcp_manager import _append_error_hint

    plain = "### Result\n- Page URL: http://127.0.0.1:8123/x.html"
    assert _append_error_hint(plain) == plain


# ---------------- bash 工具：后台子进程不得挂住整轮 ----------------


def test_bash_tool_not_blocked_by_background_child(tmp_path):
    """`cmd &` 起的后台进程会继承管道；旧实现（capture_output）等管道 EOF 永久挂住。

    2026-09-26 实测：模型按提示 `python -m http.server 8123 &` 预览页面，
    bash 工具卡死 45 分钟、整轮对话僵死（超时 kill 也救不了）。
    """
    import time

    from app import tools_extra

    settings = FakeSettings(str(tmp_path))
    settings.command_timeout = 10
    bash = tools_extra.make_bash_tool(settings)

    started = time.perf_counter()
    res = bash.invoke(
        {"command": 'python -c "import time; time.sleep(20)" & echo started'}
    )
    elapsed = time.perf_counter() - started
    assert elapsed < 5, f"后台子进程不应挂住工具（耗时 {elapsed:.1f}s）"
    assert "started" in str(res.get("output") or "")

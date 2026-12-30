"""权限模型 v2 · Phase 1：统一引擎 / 四模式矩阵 / 规则与迁移 / 记住作用域 / 快照继承。

覆盖设计稿 §3–§4 与评审 §7 的单元与集成判据：
- I1：默认 host + auto 下普通工作区写/测试不被逐条打断；
- I2（分层）：自动决策层永不静默放行 T2；控制面/密钥/越界对文件/读工具确定性拒绝；
- I7：规则 deny > ask > allow（跨作用域 deny 压过 allow）、作用域不泄漏；
- I8：子代理/交接/恢复沿用同一策略快照，收紧优先；
- I13：旧模式值兼容迁移（ask→manual、acceptedits→auto、allow→bypass）。
"""

from __future__ import annotations

import inspect
import os
import queue
from types import SimpleNamespace

import pytest

from app import runtime_config as rc
from app.agent.nodes import tools as tools_mod
from app.agent.nodes.tools import _tools_node
from app.agent.state import EventBus
from app.command_risk import high_risk_command
from app.permission import mcp_trust as mcp_trust_mod
from app.permission import rules as rules_mod
from app.permission import trust as trust_mod
from app.permission.capabilities import (
    classify_tool,
    normalize_permission_mode,
)
from app.permission.classifier import ClassifierVerdict
from app.permission.engine import (
    PermissionEngine,
    PolicyContext,
    build_policy_snapshot,
    external_side_effect_reason,
    get_current_snapshot,
    reset_current_snapshot,
    set_current_snapshot,
    tighten_rules,
)
from app.permission.paths import canonical_path

from langchain_core.messages import ToolMessage


@pytest.fixture(autouse=True)
def _isolate_permission_state(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    monkeypatch.setattr(trust_mod, "_cache", {})
    monkeypatch.setattr(rules_mod, "_cache", [])
    monkeypatch.setattr(mcp_trust_mod, "_cache", {})
    rules_mod._session_rules.clear()
    yield
    rules_mod._session_rules.clear()


def _settings(tmp_path, **overrides):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    meta = tmp_path / "meta"
    meta.mkdir(exist_ok=True)
    base = dict(
        reasoning_summary_enabled=False,
        verify_auto_detect=False,
        verify_command="",
        permission_timeout=0,
        agent_max_iterations=12,
        agent_max_failures=3,
        task_mode_detect=True,
        agent_task_max_failures=6,
        agent_task_max_iterations=50,
        tool_workspace=str(ws),
        data_dir=data,
        meta_dir=meta,
        command_timeout=60,
        command_shell="gitbash",
        command_sandbox="subprocess",
        sandbox_auto_allow=False,
        tool_permission_mode="auto",
        command_allowlist="",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _trust(settings):
    trust_mod._cache = {
        canonical_path(settings.tool_workspace): {
            "path": str(settings.tool_workspace),
            "trusted_at": "test",
        }
    }


def _evaluate(
    settings,
    tool,
    args=None,
    *,
    snapshot=None,
    plan_only=False,
    mcp=None,
    classifier=None,
    conversation_id=7,
):
    ws = settings.tool_workspace
    _trust(settings)  # 与 snapshot["workspace_trusted"] 一致（实时信任收紧检查）
    snap = snapshot or build_policy_snapshot(
        settings,
        workspace=ws,
        workspace_trusted=True,
        conversation_id=conversation_id,
        plan_only=plan_only,
    )
    engine = PermissionEngine(settings, snap, classifier=classifier)
    return engine.evaluate(
        PolicyContext(
            tool=tool,
            args=dict(args or {}),
            settings=settings,
            workspace=ws,
            snapshot=snap,
            plan_only=plan_only,
            mcp=mcp,
            conversation_id=conversation_id,
        )
    )


def _mcp(eligible=True, trusted=False, tool="browser_snapshot"):
    return {
        "server_id": "pw",
        "server_name": "Playwright",
        "tool": tool,
        "eligible": eligible,
        "trusted": trusted,
    }


# ---------------- 模式规范化（I13） ----------------


def test_normalize_permission_mode_aliases_and_unknown():
    assert normalize_permission_mode("ask") == "manual"
    assert normalize_permission_mode("acceptedits") == "auto"
    assert normalize_permission_mode("allow") == "bypass"
    assert normalize_permission_mode("manual") == "manual"
    assert normalize_permission_mode("AUTO") == "auto"
    assert normalize_permission_mode("readonly") == "readonly"
    assert normalize_permission_mode("bypass") == "bypass"
    # 未知值不得默认放开
    assert normalize_permission_mode("yolo") == "manual"
    assert normalize_permission_mode(None) == "manual"
    assert normalize_permission_mode("") == "manual"


def test_config_and_spec_default_auto():
    from app.config import Settings

    assert Settings().tool_permission_mode == "auto"
    assert rc._SPECS["tool_permission_mode"].default == "auto"
    assert set(rc._SPECS["tool_permission_mode"].choices) == {
        "manual",
        "auto",
        "readonly",
        "bypass",
    }


# ---------------- 能力分类 ----------------


def test_capability_classification():
    assert classify_tool("read_file") == "read"
    assert classify_tool("knowledge_base_search") == "read"
    assert classify_tool("web_search") == "net_read"
    assert classify_tool("web_fetch") == "net_read"
    assert classify_tool("write_file") == "write"
    assert classify_tool("edit_file") == "write"
    assert classify_tool("file_tool", {"operation": "read"}) == "read"
    assert classify_tool("file_tool", {"operation": "write"}) == "write"
    assert classify_tool("bash") == "exec"
    assert classify_tool("bash_background") == "exec"
    assert classify_tool("add_document") == "data_write"
    assert classify_tool("write_skill") == "data_write"
    assert classify_tool("handoff_task", {"action": "start"}) == "control"
    assert classify_tool("handoff_task", {"action": "status"}) == "read"
    assert classify_tool("enter_plan_mode") == "flow"
    assert classify_tool("ask_user_question") == "flow"
    assert classify_tool("mcp_x", mcp=_mcp(trusted=True)) == "mcp_read"
    assert classify_tool("mcp_x", mcp=_mcp(eligible=True)) == "mcp_untrusted"
    assert classify_tool("mcp_x", mcp=_mcp(eligible=False, tool="click")) == "mcp_interactive"


# ---------------- 策略矩阵（§4.2） ----------------


@pytest.mark.parametrize(
    "mode,expected,source",
    [
        ("manual", "allow", "mode"),
        ("auto", "allow", "mode"),
        ("readonly", "allow", "mode"),
        ("bypass", "allow", "mode"),
    ],
)
def test_matrix_read_tools_allowed_all_modes(tmp_path, mode, expected, source):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    d = _evaluate(settings, "read_file", {"path": "notes.md"})
    assert (d.outcome, d.policy_source) == (expected, source)
    assert d.capability == "read"


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("manual", "ask"),
        ("auto", "allow"),
        ("readonly", "deny"),
        ("bypass", "allow"),
    ],
)
def test_matrix_trusted_workspace_write(tmp_path, mode, expected):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    _trust(settings)
    d = _evaluate(settings, "write_file", {"path": "notes.md", "content": "x"})
    assert d.outcome == expected
    assert d.capability == "write"
    if expected == "ask":
        assert d.rememberable is True
    if expected == "deny":
        assert d.policy_source == "readonly_mode"
        assert "只读模式" in d.reason


@pytest.mark.parametrize("mode", ["manual", "auto", "bypass"])
def test_untrusted_workspace_write_asks(tmp_path, mode):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    snap = build_policy_snapshot(
        settings, workspace=settings.tool_workspace, workspace_trusted=False
    )
    d = _evaluate(
        settings,
        "write_file",
        {"path": "notes.md", "content": "x"},
        snapshot=snap,
    )
    assert d.outcome == "ask"
    assert d.policy_source == "untrusted_workspace"
    assert d.rememberable is False


def test_readonly_hard_denies_write_exec_data_write_control_user_tool(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="readonly")
    _trust(settings)
    for tool, args in [
        ("write_file", {"path": "a.md", "content": "x"}),
        ("edit_file", {"path": "a.md", "old_string": "a", "new_string": "b"}),
        ("delete_file", {"path": "a.md"}),
        ("bash", {"command": "ls"}),
        ("bash_background", {"command": "ls"}),
        ("add_document", {"filename": "a.md", "content": "x"}),
        ("write_skill", {"name": "s", "content": "x"}),
        ("handoff_task", {"action": "start", "title": "t", "brief": "b"}),
    ]:
        d = _evaluate(settings, tool, args)
        assert d.outcome == "deny", tool
        assert d.policy_source == "readonly_mode", tool
        assert "当前为只读模式，请切到 manual/auto 后再操作" in d.reason


def test_readonly_allows_net_read_and_flow(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="readonly")
    _trust(settings)
    assert _evaluate(settings, "web_search", {"query": "x"}).outcome == "allow"
    assert _evaluate(settings, "web_fetch", {"url": "https://example.com"}).outcome == "allow"
    assert _evaluate(settings, "ask_user_question", {}).outcome == "allow"
    assert _evaluate(settings, "exit_plan_mode", {"steps": ["a"]}).outcome == "allow"


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("manual", "allow"),
        ("auto", "allow"),
        ("readonly", "deny"),
        ("bypass", "allow"),
    ],
)
def test_t0_readonly_command_matrix(tmp_path, mode, expected):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    _trust(settings)
    d = _evaluate(settings, "bash", {"command": "ls -la"})
    assert d.outcome == expected
    if expected == "deny":
        assert d.policy_source == "readonly_mode"


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("manual", "ask"),
        ("auto", "ask"),
        ("readonly", "deny"),
        ("bypass", "allow"),
    ],
)
def test_t2_interpreter_command_never_silent_in_auto(tmp_path, mode, expected):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    _trust(settings)
    d = _evaluate(settings, "bash", {"command": "python -c 'print(1)'"})
    assert d.outcome == expected
    if mode == "auto":
        assert d.rememberable is False
        assert d.classifier_needed is False  # 默认分类器关闭


@pytest.mark.parametrize("mode", ["manual", "auto", "bypass"])
def test_t3_high_risk_command_always_ask_not_rememberable(tmp_path, mode):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    _trust(settings)
    d = _evaluate(settings, "bash", {"command": "rm -rf /"})
    assert d.outcome == "ask"
    assert d.policy_source == "high_risk"
    assert d.risk == "high"
    assert d.rememberable is False


def test_t3_destructive_git_and_system_paths(tmp_path):
    for command in (
        "git push --force origin main",
        "git push -f origin main",
        "git reset --hard HEAD~1",
        "git clean -fd",
        "git clean -fdx",
        "cp notes.txt /etc/passwd",
        "echo x > /etc/hosts",
    ):
        assert high_risk_command(command), command
    assert high_risk_command("git push origin main") is None
    assert high_risk_command("git clean -n") is None
    assert high_risk_command("git reset HEAD~1") is None


def test_external_side_effect_asks_in_manual_auto_allows_bypass(tmp_path):
    assert external_side_effect_reason("git push origin main")
    assert external_side_effect_reason("git status") is None
    for mode, expected in (
        ("manual", "ask"),
        ("auto", "ask"),
        ("readonly", "deny"),
        ("bypass", "allow"),
    ):
        settings = _settings(tmp_path, tool_permission_mode=mode)
        _trust(settings)
        d = _evaluate(settings, "bash", {"command": "git push origin main"})
        assert d.outcome == expected
        if expected == "ask":
            assert d.policy_source == "external_side_effect"
            assert d.rememberable is False
    # allow 规则（即使已显式建立）也不能覆盖对外副作用的自动确认（manual/auto）
    settings_auto = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings_auto)
    rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "git", "args_prefix": ["push"]},
        scope="user",
    )
    d = _evaluate(
        settings_auto,
        "bash",
        {"command": "git push origin main"},
        snapshot=_snap(settings_auto),
    )
    assert d.outcome == "ask" and d.policy_source == "external_side_effect"


def test_auto_docker_allows_t2_commands_high_risk_still_asks(tmp_path):
    settings = _settings(
        tmp_path, tool_permission_mode="auto", command_sandbox="docker"
    )
    _trust(settings)
    d = _evaluate(settings, "bash", {"command": "python -c 'print(1)'"})
    assert d.outcome == "allow"
    assert d.policy_source == "mode"
    hi = _evaluate(settings, "bash", {"command": "rm -rf /"})
    assert hi.outcome == "ask" and hi.risk == "high"


def test_manual_docker_sandbox_auto_allow_flag(tmp_path):
    off = _settings(
        tmp_path,
        tool_permission_mode="manual",
        command_sandbox="docker",
        sandbox_auto_allow=False,
    )
    _trust(off)
    assert _evaluate(off, "bash", {"command": "pytest -q"}).outcome == "ask"
    on = _settings(
        tmp_path,
        tool_permission_mode="manual",
        command_sandbox="docker",
        sandbox_auto_allow=True,
    )
    _trust(on)
    d = _evaluate(on, "bash", {"command": "pytest -q"})
    assert d.outcome == "allow" and d.policy_source == "sandbox"


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("manual", "ask"),
        ("auto", "allow"),
        ("readonly", "deny"),
        ("bypass", "allow"),
    ],
)
def test_data_write_matrix(tmp_path, mode, expected):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    _trust(settings)
    assert _evaluate(settings, "add_document", {"filename": "a.md"}).outcome == expected
    assert _evaluate(settings, "write_skill", {"name": "s"}).outcome == expected


def test_handoff_start_policy_by_mode_and_plan(tmp_path):
    args = {"action": "start", "title": "t", "brief": "b"}
    for mode, expected in (
        ("manual", "deny"),
        ("auto", "allow"),
        ("readonly", "deny"),
        ("bypass", "allow"),
    ):
        settings = _settings(tmp_path, tool_permission_mode=mode)
        d = _evaluate(settings, "handoff_task", args)
        assert d.outcome == expected, mode
    settings = _settings(tmp_path, tool_permission_mode="auto")
    d = _evaluate(settings, "handoff_task", args, plan_only=True)
    assert d.outcome == "deny" and d.policy_source == "plan_only"
    # status/collect 只读，任意模式放行
    assert _evaluate(settings, "handoff_task", {"action": "status"}).outcome == "allow"


# ---------------- 硬边界（I2/I4） ----------------


@pytest.mark.parametrize("mode", ["manual", "auto", "readonly", "bypass"])
def test_hard_boundary_secret_and_control_denied_all_modes(tmp_path, mode):
    settings = _settings(tmp_path, tool_permission_mode=mode)
    _trust(settings)
    db_path = str(settings.data_dir / "zhiwen.db")
    for tool, args in [
        ("write_file", {"path": ".env", "content": "A=1"}),
        ("write_file", {"path": db_path, "content": "x"}),
        ("edit_file", {"path": ".env.local", "old_string": "a", "new_string": "b"}),
        ("read_file", {"path": ".env"}),
        ("read_file", {"path": db_path}),
    ]:
        d = _evaluate(settings, tool, args)
        assert d.outcome == "deny", (mode, tool, args)
        assert d.policy_source == "hard_boundary"
        assert "受保护路径" in d.reason


def test_hard_boundary_read_carveout_tool_results_allowed(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    out = settings.data_dir / "tool_results" / "big.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("x", encoding="utf-8")
    d = _evaluate(settings, "read_file", {"path": str(out)})
    assert d.outcome == "allow"


def test_memory_and_source_write_requires_confirm_not_auto(tmp_path):
    from app.config import PROJECT_ROOT

    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    d = _evaluate(settings, "write_file", {"path": "AGENTS.md", "content": "x"})
    assert d.outcome == "ask" and d.policy_source == "high_risk"
    assert d.risk == "high" and d.rememberable is False

    settings2 = _settings(
        tmp_path, tool_permission_mode="auto", tool_workspace=str(PROJECT_ROOT)
    )
    _trust(settings2)
    src = _evaluate(
        settings2,
        "write_file",
        {"path": "backend/app/api/settings.py", "content": "x"},
    )
    assert src.outcome == "ask" and src.policy_source == "high_risk"
    assert "源码" in src.reason
    # readonly 下直接拒绝（不是可批准的 ask）
    settings3 = _settings(
        tmp_path, tool_permission_mode="readonly", tool_workspace=str(PROJECT_ROOT)
    )
    _trust(settings3)
    denied = _evaluate(
        settings3,
        "write_file",
        {"path": "backend/app/api/settings.py", "content": "x"},
    )
    assert denied.outcome == "deny" and denied.policy_source == "readonly_mode"


# ---------------- 计划模式（§3.7） ----------------


def test_plan_only_allows_only_read_net_flow_and_trusted_mcp(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    assert _evaluate(settings, "read_file", {"path": "a.md"}, plan_only=True).outcome == "allow"
    assert _evaluate(settings, "web_search", {"query": "x"}, plan_only=True).outcome == "allow"
    assert _evaluate(settings, "todo_update", {}, plan_only=True).outcome == "allow"
    assert (
        _evaluate(
            settings, "mcp_x", plan_only=True, mcp=_mcp(trusted=True)
        ).outcome
        == "allow"
    )
    for tool, args, mcp in [
        ("write_file", {"path": "a.md", "content": "x"}, None),
        ("bash", {"command": "ls"}, None),
        ("add_document", {"filename": "a.md"}, None),
        ("write_skill", {"name": "s"}, None),
        ("handoff_task", {"action": "start", "title": "t", "brief": "b"}, None),
        ("mcp_x", {}, _mcp(eligible=True)),
        ("mcp_x", {}, _mcp(eligible=False, tool="click")),
    ]:
        d = _evaluate(settings, tool, args, plan_only=True, mcp=mcp)
        assert d.outcome == "deny", tool
        assert d.policy_source == "plan_only", tool
        assert "exit_plan_mode" in d.reason


def test_plan_only_respects_hard_boundary_first(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    d = _evaluate(settings, "write_file", {"path": ".env", "content": "x"}, plan_only=True)
    assert d.outcome == "deny" and d.policy_source == "hard_boundary"


# ---------------- MCP 信任模型（C6） ----------------


def test_mcp_trust_policy_matrix(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    trusted = _mcp(trusted=True)
    untrusted = _mcp(eligible=True)
    interactive = _mcp(eligible=False, tool="browser_click")

    # 已信任只读：任何模式（含 readonly / plan_only）放行
    for mode in ("manual", "auto", "readonly", "bypass"):
        s = _settings(tmp_path, tool_permission_mode=mode)
        d = _evaluate(s, "mcp_x", mcp=trusted)
        assert d.outcome == "allow" and d.policy_source == "mcp_trust"
    assert _evaluate(settings, "mcp_x", mcp=trusted, plan_only=True).outcome == "allow"

    # 未受信任只读：manual/auto/bypass ask；readonly deny
    for mode, expected in (
        ("manual", "ask"),
        ("auto", "ask"),
        ("bypass", "ask"),
        ("readonly", "deny"),
    ):
        s = _settings(tmp_path, tool_permission_mode=mode)
        d = _evaluate(s, "mcp_x", mcp=untrusted)
        assert d.outcome == expected, mode
        assert d.rememberable is False
        if expected == "ask":
            assert d.policy_source == "mcp_untrusted"

    # 交互/写类：永远 ask（含 bypass），readonly 拒绝，risk=high
    for mode, expected in (
        ("manual", "ask"),
        ("auto", "ask"),
        ("bypass", "ask"),
        ("readonly", "deny"),
    ):
        s = _settings(tmp_path, tool_permission_mode=mode)
        d = _evaluate(s, "mcp_x", mcp=interactive)
        assert d.outcome == expected, mode
        if expected == "ask":
            assert d.policy_source == "mcp_interactive"
            assert d.risk == "high"
            assert d.rememberable is False


# ---------------- 规则模型与优先级（I7） ----------------


def _snap(settings, workspace=None, conv=7):
    return build_policy_snapshot(
        settings,
        workspace=workspace or settings.tool_workspace,
        workspace_trusted=True,
        conversation_id=conv,
    )


def test_rules_deny_gt_ask_gt_allow_across_scopes(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="bypass")
    ws = settings.tool_workspace
    # user allow
    rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "pytest", "args_prefix": []},
        scope="user",
    )
    snap = _snap(settings)
    assert _evaluate(settings, "bash", {"command": "pytest -q"}, snapshot=snap).outcome == "allow"

    # workspace ask 压过 user allow
    rules_mod.add_rule(
        None,
        effect="ask",
        matcher={"kind": "command", "program": "pytest", "args_prefix": []},
        scope="workspace",
        workspace=ws,
    )
    d = _evaluate(settings, "bash", {"command": "pytest -q"}, snapshot=_snap(settings))
    assert d.outcome == "ask" and d.policy_source == "ask_rule"

    # 任意作用域 deny 压过 allow/ask（user deny 压过 session allow）
    rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "pytest", "args_prefix": []},
        scope="session",
        conversation_id=7,
    )
    rules_mod.add_rule(
        None,
        effect="deny",
        matcher={"kind": "command", "program": "pytest", "args_prefix": []},
        scope="user",
    )
    d = _evaluate(settings, "bash", {"command": "pytest -q"}, snapshot=_snap(settings))
    assert d.outcome == "deny" and d.policy_source == "deny_rule"


def test_rule_scope_does_not_leak_across_workspaces(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    ws = settings.tool_workspace
    other = tmp_path / "other"
    other.mkdir()
    rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "pytest", "args_prefix": ["-q"]},
        scope="workspace",
        workspace=ws,
    )
    snap_ws = _snap(settings, ws)
    assert _evaluate(
        settings, "bash", {"command": "pytest -q"}, snapshot=snap_ws
    ).outcome == "allow"

    snap_other = build_policy_snapshot(
        settings, workspace=other, workspace_trusted=True, conversation_id=7
    )
    d = _evaluate(
        settings,
        "bash",
        {"command": "pytest -q"},
        snapshot=snap_other,
    )
    assert d.outcome == "ask"


def test_session_rule_in_memory_only_and_ttl_workspace_rule(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    ws = settings.tool_workspace
    session_rule = rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "pytest", "args_prefix": []},
        scope="session",
        conversation_id=7,
    )
    assert rules_mod._cache == [], "session 规则不落持久存储"
    assert session_rule["scope_key"] == "conv:7"
    assert any(r["id"] == session_rule["id"] for r in rules_mod.snapshot_rules(settings, ws, 7))
    assert not any(r["id"] == session_rule["id"] for r in rules_mod.snapshot_rules(settings, ws, 8))

    ws_rule = rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "path", "path": "notes/a.md", "tool": "write_file"},
        scope="workspace",
        workspace=ws,
        settings=settings,
        created_by="user_remember",
    )
    assert ws_rule["expires_at"], "工作区规则默认 30 天过期"
    assert ws_rule["source"] == "mode_remember"
    assert ws_rule["scope_key"] == canonical_path(ws)
    # 工作区内同一路径写文件被 allow；其它路径仍 ask
    d = _evaluate(
        settings, "write_file", {"path": "notes/a.md", "content": "x"}, snapshot=_snap(settings)
    )
    assert d.outcome == "allow" and d.policy_source == "mode_remember"
    d2 = _evaluate(
        settings, "write_file", {"path": "notes/b.md", "content": "x"}, snapshot=_snap(settings)
    )
    assert d2.outcome == "ask"


def test_expired_rule_ignored(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "pytest", "args_prefix": []},
        scope="user",
        expires_at="2000-01-01T00:00:00+00:00",
    )
    assert _evaluate(
        settings, "bash", {"command": "pytest -q"}, snapshot=_snap(settings)
    ).outcome == "ask"
    listed = rules_mod.list_rules(settings, workspace=settings.tool_workspace, include_expired=True)
    assert listed and listed[0]["expired"] is True


def test_add_rule_rejects_broad_control_and_interpreter_rules(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    ws = settings.tool_workspace
    with pytest.raises(ValueError):
        rules_mod.add_rule(
            None,
            effect="allow",
            matcher={"kind": "command", "program": "echo", "args_prefix": []},
            scope="user",
        )
    with pytest.raises(ValueError):
        rules_mod.add_rule(
            None,
            effect="allow",
            matcher={"kind": "command", "program": "python", "args_prefix": ["-c", "x"]},
            scope="user",
        )
    with pytest.raises(ValueError):
        rules_mod.add_rule(
            None,
            effect="allow",
            matcher={"kind": "tool", "tool": "handoff_task"},
            scope="user",
        )
    with pytest.raises(ValueError):
        rules_mod.add_rule(
            None,
            effect="allow",
            matcher={"kind": "path", "path": ".env", "tool": "write_file"},
            scope="workspace",
            workspace=ws,
            settings=settings,
        )
    # 路径越界（工作区外）拒绝
    with pytest.raises(ValueError):
        rules_mod.add_rule(
            None,
            effect="allow",
            matcher={"kind": "path", "path": "../outside.txt", "tool": "write_file"},
            scope="workspace",
            workspace=ws,
            settings=settings,
        )
    # T1 已知开发命令允许程序级规则
    rule = rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "pytest", "args_prefix": []},
        scope="user",
    )
    assert rule["matcher"]["program"] == "pytest"


def test_deny_and_ask_rule_cannot_be_overridden_by_allow_or_classifier(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)

    class _AllowClassifier:
        enabled = True

        def classify(self, **kwargs):
            return ClassifierVerdict("allow", "looks fine")

    rules_mod.add_rule(
        None,
        effect="deny",
        matcher={"kind": "command", "program": "python", "args_prefix": []},
        scope="user",
    )
    d = _evaluate(
        settings,
        "bash",
        {"command": "python -c 'print(1)'"},
        snapshot=_snap(settings),
        classifier=_AllowClassifier(),
    )
    assert d.outcome == "deny" and d.policy_source == "deny_rule"


def test_legacy_command_allowlist_preview_and_migration(tmp_path):
    settings = _settings(
        tmp_path,
        tool_permission_mode="manual",
        command_allowlist="git status, ls, echo $MYSQL_URL, python -c 'x', echo hi; ls, rm -rf /, pytest -q",
    )
    preview = rules_mod.preview_legacy_allowlist(settings)
    assert preview["total"] == 7
    convertible = {item["command"] for item in preview["convertible"]}
    assert convertible == {"git status", "pytest -q"}
    skipped = {item["command"] for item in preview["skipped"]}
    assert "ls" in skipped and "echo $MYSQL_URL" in skipped and "rm -rf /" in skipped
    # 兼容读取：合法旧条目进快照规则，带 command_allowlist 来源
    snap_rules = rules_mod.snapshot_rules(settings, settings.tool_workspace, None)
    assert {r["source"] for r in snap_rules} == {"command_allowlist"}
    assert len(snap_rules) == 2
    d = _evaluate(
        settings,
        "bash",
        {"command": "git status -s"},
        snapshot=_snap(settings),
    )
    assert d.outcome == "allow" and d.policy_source == "command_allowlist"

    # 显式迁移为持久用户规则（幂等）
    res = rules_mod.migrate_legacy_allowlist(None, settings, workspace=settings.tool_workspace)
    assert len(res["added"]) == 2
    assert len(res["skipped"]) == 5
    res2 = rules_mod.migrate_legacy_allowlist(None, settings, workspace=settings.tool_workspace)
    assert res2["added"] == []


# ---------------- 分类器接口（默认关；仅建议 T2） ----------------


def test_classifier_interface_only_for_auto_t2_and_falls_back_to_ask(tmp_path):
    class _Cls:
        enabled = True

        def __init__(self, outcome):
            self.outcome = outcome
            self.calls = []

        def classify(self, **kwargs):
            self.calls.append(kwargs)
            return ClassifierVerdict(self.outcome, "decided") if self.outcome else None

    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    snap = _snap(settings)
    allow_cls = _Cls("allow")
    d = _evaluate(
        settings,
        "bash",
        {"command": "python -c 'print(1)'"},
        snapshot=snap,
        classifier=allow_cls,
    )
    assert d.outcome == "allow" and d.policy_source == "classifier"
    assert allow_cls.calls and "网页" not in str(allow_cls.calls[0])

    deny_cls = _Cls("deny")
    d = _evaluate(
        settings,
        "bash",
        {"command": "python -c 'print(1)'"},
        snapshot=snap,
        classifier=deny_cls,
    )
    assert d.outcome == "deny" and d.policy_source == "classifier"

    none_cls = _Cls(None)
    d = _evaluate(
        settings,
        "bash",
        {"command": "python -c 'print(1)'"},
        snapshot=snap,
        classifier=none_cls,
    )
    assert d.outcome == "ask"

    # 高危命令不进入分类器（硬边界优先）
    hi_cls = _Cls("allow")
    d = _evaluate(
        settings,
        "bash",
        {"command": "rm -rf /"},
        snapshot=snap,
        classifier=hi_cls,
    )
    assert d.outcome == "ask" and d.policy_source == "high_risk"
    assert hi_cls.calls == []

    # 非 auto 模式不调用分类器
    manual = _settings(tmp_path, tool_permission_mode="manual")
    _trust(manual)
    manual_cls = _Cls("allow")
    d = _evaluate(
        manual,
        "bash",
        {"command": "python -c 'print(1)'"},
        snapshot=_snap(manual),
        classifier=manual_cls,
    )
    assert d.outcome == "ask" and manual_cls.calls == []


# ---------------- 快照持久化 / 恢复不漂移 / 收紧优先（I8） ----------------


def _make_tools_env(calls, settings, *, state_extra=None):
    class _RecordingTool:
        def __init__(self, name):
            self.name = name
            self.calls = []

        def invoke(self, args):
            self.calls.append(dict(args))
            return {"summary": "已执行"}

    by_name = {}
    tool_calls = []
    for name, cid, args in calls:
        by_name.setdefault(name, _RecordingTool(name))
        tool_calls.append({"name": name, "id": cid, "args": args})
    bus = EventBus(queue.Queue())
    state = {
        "runtime": {"conv_id": 7},
        "messages": [],
        "pending_tool_calls": tool_calls,
        "tool_trace": [],
        "sources": [],
        "tool_calls_used": 0,
        "forced_final": False,
        "last_call_warned": False,
        "todos": [],
        "plan_map": [],
        "plan_steps": [],
        "plan_done_count": 0,
        "plan_push_count": 0,
    }
    if state_extra:
        state.update(state_extra)
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=settings),
        bus=bus,
        db=None,
        stop_event=None,
        tools=list(by_name.values()),
        title_holder=[],
        title_thread=None,
    )
    return state, SimpleNamespace(context=deps), by_name, bus


class _FakeInterrupt(Exception):
    pass


def test_resume_uses_persisted_snapshot_not_live_mode(tmp_path, monkeypatch):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    _trust(settings)
    snap = build_policy_snapshot(
        settings, workspace=settings.tool_workspace, workspace_trusted=True
    )
    # 运行中/挂起期间全局模式被改为 bypass：已持久化的快照仍是 manual → 仍需确认
    settings.tool_permission_mode = "bypass"
    state, runtime, tools, bus = _make_tools_env(
        [("write_file", "c1", {"path": "a.md", "content": "x"})],
        settings,
        state_extra={"permission_policy_snapshot": snap},
    )
    seen = []

    def fake_interrupt(payload):
        seen.append(payload)
        raise _FakeInterrupt()

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    assert seen and seen[0]["ops"][0]["name"] == "write_file"
    assert tools["write_file"].calls == []

    # 反过来：快照 bypass、实时 manual → 按快照自动放行（子代理/交接同口径）
    live_manual = _settings(tmp_path, tool_permission_mode="manual")
    _trust(live_manual)
    bypass_snap = dict(snap)
    bypass_snap["mode"] = "bypass"
    state2, runtime2, tools2, _ = _make_tools_env(
        [("write_file", "c1", {"path": "a.md", "content": "x"})],
        live_manual,
        state_extra={"permission_policy_snapshot": bypass_snap},
    )
    monkeypatch.setattr(
        tools_mod,
        "interrupt",
        lambda payload: (_ for _ in ()).throw(AssertionError("不应挂起")),
    )
    _tools_node(state2, runtime2)
    assert len(tools2["write_file"].calls) == 1


def test_resume_tightening_new_deny_rule_applies(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    snap = build_policy_snapshot(
        settings, workspace=settings.tool_workspace, workspace_trusted=True
    )
    assert snap["rules"] == []
    # 挂起期间新增 deny 规则 → tighten_rules 并入快照，恢复时拒绝
    rules_mod.add_rule(
        None,
        effect="deny",
        matcher={"kind": "tool", "tool": "write_file"},
        scope="user",
    )
    merged = tighten_rules(snap["rules"], settings, settings.tool_workspace, 7)
    assert any(r["effect"] == "deny" for r in merged)
    state, runtime, tools, _ = _make_tools_env(
        [("write_file", "c1", {"path": "a.md", "content": "x"})],
        settings,
        state_extra={"permission_policy_snapshot": snap},
    )
    out = _tools_node(state, runtime)
    assert tools["write_file"].calls == []
    trace = out["tool_trace"][-1]
    assert trace["decision"] == "deny"
    assert trace["policy_source"] == "deny_rule"


def test_tools_node_returns_policy_snapshot(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    state, runtime, tools, _ = _make_tools_env(
        [("read_file", "c1", {"path": "a.md"})], settings
    )
    out = _tools_node(state, runtime)
    snap = out.get("permission_policy_snapshot")
    assert isinstance(snap, dict) and snap["version"] == 2
    assert snap["mode"] == "auto"
    assert snap["workspace_trusted"] is True


def test_remember_workspace_scope_creates_rule_and_applies_same_run(tmp_path, monkeypatch):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    _trust(settings)
    calls = [("bash", "c1", {"command": "pytest -q"})]
    state, runtime, tools, _ = _make_tools_env(calls, settings)
    payloads = []

    def fake_interrupt(payload):
        payloads.append(payload)
        if len(payloads) == 1:
            raise _FakeInterrupt()
        return {
            "stopped": False,
            "decisions": {
                "c1": {"approve": True, "remember_workspace": True},
            },
        }

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    op = payloads[0]["ops"][0]
    assert op["rememberable"] is True
    assert op["capability"] == "exec"
    assert op["policy_source"] == "mode"

    out = _tools_node(state, runtime)
    assert len(tools["bash"].calls) == 1
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert rows and "本工作区记住" in str(rows[0].content)
    rules = rules_mod.list_rules(settings, workspace=settings.tool_workspace)
    assert len(rules) == 1
    rule = rules[0]
    assert rule["effect"] == "allow"
    assert rule["scope"] == "workspace"
    assert rule["source"] == "mode_remember"
    assert rule["matcher"]["program"] == "pytest"
    assert rule["matcher"]["args_prefix"] == ["-q"]
    assert rule["expires_at"]

    # 同一 run 之后的轮次：快照规则已更新，再次执行同一命令自动放行
    snap = out["permission_policy_snapshot"]
    assert any(r["id"] == rule["id"] for r in snap["rules"])
    state2, runtime2, tools2, _ = _make_tools_env(calls, settings)
    state2["permission_policy_snapshot"] = snap
    monkeypatch.setattr(
        tools_mod,
        "interrupt",
        lambda payload: (_ for _ in ()).throw(AssertionError("已记住不应再挂起")),
    )
    out2 = _tools_node(state2, runtime2)
    assert len(tools2["bash"].calls) == 1
    assert out2["tool_trace"][-1]["policy_source"] == "mode_remember"


def test_remember_session_scope_is_memory_only(tmp_path, monkeypatch):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    _trust(settings)
    calls = [("bash", "c1", {"command": "pytest -q"})]
    state, runtime, tools, _ = _make_tools_env(calls, settings)
    payloads = []

    def fake_interrupt(payload):
        payloads.append(payload)
        if len(payloads) == 1:
            raise _FakeInterrupt()
        return {
            "stopped": False,
            "decisions": {"c1": {"approve": True, "remember_session": True}},
        }

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    out = _tools_node(state, runtime)
    assert len(tools["bash"].calls) == 1
    rules = rules_mod.list_rules(
        settings, workspace=settings.tool_workspace, conversation_id=7
    )
    assert len(rules) == 1 and rules[0]["scope"] == "session"
    assert rules[0]["source"] == "session_allow"
    assert rules_mod._cache == [], "session 规则不落持久存储"
    assert any(r["id"] == rules[0]["id"] for r in out["permission_policy_snapshot"]["rules"])


def test_remember_ignored_for_high_risk_and_non_rememberable(tmp_path, monkeypatch):
    settings = _settings(tmp_path, tool_permission_mode="manual")
    _trust(settings)
    state, runtime, tools, _ = _make_tools_env(
        [("bash", "c1", {"command": "rm -rf /"})], settings
    )
    payloads = []

    def fake_interrupt(payload):
        payloads.append(payload)
        if len(payloads) == 1:
            raise _FakeInterrupt()
        return {
            "stopped": False,
            "decisions": {
                "c1": {
                    "approve": True,
                    "remember_session": True,
                    "remember_workspace": True,
                }
            },
        }

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    assert payloads[0]["ops"][0]["rememberable"] is False
    _tools_node(state, runtime)
    assert len(tools["bash"].calls) == 1
    assert rules_mod.list_rules(settings, workspace=settings.tool_workspace) == []


# ---------------- 子代理 / 交接继承（I8） ----------------


def test_subagent_gate_inherits_parent_snapshot_auto_allows_trusted_write(tmp_path):
    from app.agent.nodes.subagent import _subagent_sensitive_gate

    settings = _settings(tmp_path, tool_permission_mode="manual")  # 实时为 manual
    _trust(settings)
    snap = build_policy_snapshot(
        settings, workspace=settings.tool_workspace, workspace_trusted=True
    )
    snap["mode"] = "auto"  # 继承自主代理的 auto 快照
    service = SimpleNamespace(settings=settings)
    invoked = []

    def invoke(tool, args):
        invoked.append(args)
        return {"summary": "ok"}

    res = _subagent_sensitive_gate(
        service,
        "write_file",
        {"path": "x.txt", "content": "hi"},
        invoke,
        object(),
        None,
        {"conv_id": 7},
        project_dir=settings.tool_workspace,
        snapshot=snap,
    )
    assert res["summary"] == "ok"
    assert len(invoked) == 1

    # 反向：实时 auto、父快照 manual → ask 交回主代理
    live_auto = _settings(tmp_path, tool_permission_mode="auto")
    _trust(live_auto)
    manual_snap = build_policy_snapshot(
        live_auto, workspace=live_auto.tool_workspace, workspace_trusted=True
    )
    manual_snap["mode"] = "manual"
    res2 = _subagent_sensitive_gate(
        SimpleNamespace(settings=live_auto),
        "write_file",
        {"path": "x.txt", "content": "hi"},
        lambda t, a: (_ for _ in ()).throw(AssertionError("manual 快照不得自动执行")),
        object(),
        None,
        {"conv_id": 7},
        project_dir=live_auto.tool_workspace,
        snapshot=manual_snap,
    )
    assert res2["permission"] == "subagent_denied"
    assert "主代理" in res2["error"]


def test_subagent_gate_plan_only_and_hard_boundary_deny_directly(tmp_path):
    from app.agent.nodes.subagent import _subagent_sensitive_gate

    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    snap = build_policy_snapshot(
        settings, workspace=settings.tool_workspace, workspace_trusted=True
    )
    service = SimpleNamespace(settings=settings)
    res = _subagent_sensitive_gate(
        service,
        "write_file",
        {"path": ".env", "content": "x"},
        lambda t, a: {"summary": "no"},
        object(),
        None,
        {"conv_id": 7},
        project_dir=settings.tool_workspace,
        snapshot=snap,
    )
    assert res["permission"] == "hard_denied"
    res2 = _subagent_sensitive_gate(
        service,
        "write_file",
        {"path": "a.md", "content": "x"},
        lambda t, a: {"summary": "no"},
        object(),
        None,
        {"conv_id": 7},
        project_dir=settings.tool_workspace,
        snapshot=snap,
        plan_only=True,
    )
    assert res2["permission"] == "plan_only"


def test_tools_node_sets_current_snapshot_for_handoff_context(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    captured = {}

    class _SnapTool:
        name = "read_file"

        def invoke(self, args):
            captured["snap"] = get_current_snapshot()
            return {"summary": "ok"}

    state = {
        "runtime": {"conv_id": 7},
        "messages": [],
        "pending_tool_calls": [{"name": "read_file", "id": "c1", "args": {"path": "a.md"}}],
        "tool_trace": [],
        "sources": [],
        "tool_calls_used": 0,
        "forced_final": False,
        "last_call_warned": False,
        "todos": [],
        "plan_map": [],
        "plan_steps": [],
        "plan_done_count": 0,
        "plan_push_count": 0,
    }
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=settings),
        bus=EventBus(queue.Queue()),
        db=None,
        stop_event=None,
        tools=[_SnapTool()],
        title_holder=[],
        title_thread=None,
    )
    _tools_node(state, SimpleNamespace(context=deps))
    assert captured["snap"] and captured["snap"]["version"] == 2
    assert get_current_snapshot() is None  # 执行后复位


def test_handoff_spawn_passes_inherited_snapshot(monkeypatch):
    from app.agent.tools import handoff as handoff_mod

    captured = {}

    class _FakeService:
        def start_run(self, **kwargs):
            captured.update(kwargs)

            class _T:
                def join(self):
                    return None

            return _T()

    monkeypatch.setattr(handoff_mod, "_open_session", lambda: None)
    snapshot = {"version": 2, "mode": "auto", "workspace": "x"}
    handoff_mod._spawn_child_run(
        _FakeService(), 5, "brief", permission_snapshot=snapshot
    )
    # _spawn_child_run 在线程中调用 start_run：等线程结束
    import threading as _th
    import time as _time

    for _ in range(50):
        if captured:
            break
        _time.sleep(0.02)
    assert captured.get("permission_policy_snapshot") == snapshot
    # start_run 公开参数包含 permission_policy_snapshot（子会话继承入口）
    from app.agent.langgraph_agent import LangGraphAgentService

    assert "permission_policy_snapshot" in inspect.signature(
        LangGraphAgentService.start_run
    ).parameters


def test_handoff_tool_reads_context_snapshot(monkeypatch):
    from app.agent.tools import handoff as handoff_mod

    snap = {"version": 2, "mode": "auto"}
    token = set_current_snapshot(snap)
    try:
        assert get_current_snapshot() == snap
        # 返回值是拷贝，修改不影响上下文值
        got = get_current_snapshot()
        got["mode"] = "manual"
        assert get_current_snapshot()["mode"] == "auto"
    finally:
        reset_current_snapshot(token)
    assert get_current_snapshot() is None


# ---------------- 规则 CRUD API（直调处理函数） ----------------


def test_permission_rules_api_roundtrip(tmp_path, monkeypatch):
    from app.api import settings as settings_api

    monkeypatch.setattr(settings_api, "load_overrides", lambda db: None)
    monkeypatch.setattr("app.db.repository.set_meta", lambda *a, **k: None)
    monkeypatch.setattr("app.db.repository.get_meta", lambda *a, **k: None)
    settings = settings_api.get_settings()
    old_ws = settings.tool_workspace
    object.__setattr__(settings, "tool_workspace", str(tmp_path / "ws"))
    (tmp_path / "ws").mkdir(exist_ok=True)
    try:
        created = settings_api.create_permission_rule(
            {
                "effect": "allow",
                "matcher": {"kind": "command", "program": "pytest", "args_prefix": ["-q"]},
                "scope": "user",
            },
            db=None,
        )
        rid = created["rule"]["id"]
        listed = settings_api.list_permission_rules(conversation_id=None, db=None)
        assert any(r["id"] == rid for r in listed["rules"])

        with pytest.raises(Exception):
            settings_api.create_permission_rule(
                {
                    "effect": "allow",
                    "matcher": {"kind": "command", "program": "bash", "args_prefix": []},
                    "scope": "user",
                },
                db=None,
            )

        # 模拟审批卡记住命令并撤销
        remembered = rules_mod.add_rule(
            None,
            effect="allow",
            matcher={"kind": "command", "program": "pytest", "args_prefix": ["tests"]},
            scope="workspace",
            workspace=settings.tool_workspace,
            created_by="user_remember",
        )
        revoked = settings_api.revoke_command_rule(
            {"command": "pytest tests", "scope": "workspace"}, db=None
        )
        assert revoked["removed"]["id"] == remembered["id"]

        removed = settings_api.delete_permission_rule(rid, conversation_id=None, db=None)
        assert removed["removed"]["id"] == rid
        with pytest.raises(Exception):
            settings_api.delete_permission_rule(rid, conversation_id=None, db=None)
    finally:
        object.__setattr__(settings, "tool_workspace", old_ws)


def test_permission_audit_recent_decisions(tmp_path):
    from app.permission.audit import recent_decisions, record_decision

    settings = _settings(tmp_path)
    record_decision(
        settings,
        tool="write_file",
        decision="allow",
        policy_source="mode",
        args={"path": "a.md", "content": "SECRET"},
    )
    rows = recent_decisions(settings, limit=5)
    assert len(rows) == 1
    assert rows[0]["tool"] == "write_file" and rows[0]["policy_source"] == "mode"
    assert "SECRET" not in str(rows[0])


def test_bypass_confirm_helper(tmp_path):
    from app.api.settings import _bypass_needs_confirm

    manual = SimpleNamespace(
        tool_permission_mode="manual", command_sandbox="subprocess"
    )
    assert _bypass_needs_confirm(manual, "bypass", {}) is True
    assert _bypass_needs_confirm(manual, "allow", {}) is True
    assert _bypass_needs_confirm(manual, "bypass", {"confirm_bypass": True}) is False
    assert _bypass_needs_confirm(manual, "auto", {}) is False
    bypass = SimpleNamespace(tool_permission_mode="bypass", command_sandbox="subprocess")
    assert _bypass_needs_confirm(bypass, "bypass", {}) is False
    docker = SimpleNamespace(tool_permission_mode="manual", command_sandbox="docker")
    assert _bypass_needs_confirm(docker, "bypass", {}) is False
    assert _bypass_needs_confirm(manual, "yolo", {}) is False


# ---------------- 一致性加固（2026-12-28） ----------------


def test_unknown_tool_capability_is_fail_closed(tmp_path):
    """未登记工具不得默认按只读处理：auto/manual 为 ask，readonly/plan 拒绝。"""
    assert classify_tool("some_future_tool") == "unknown"
    settings = _settings(tmp_path, tool_permission_mode="auto")
    d = _evaluate(settings, "some_future_tool", {})
    assert d.outcome == "ask" and d.capability == "unknown"
    assert d.rememberable is False

    manual = _settings(tmp_path, tool_permission_mode="manual")
    assert _evaluate(manual, "some_future_tool", {}).outcome == "ask"

    ro = _settings(tmp_path, tool_permission_mode="readonly")
    d = _evaluate(ro, "some_future_tool", {})
    assert d.outcome == "deny" and d.policy_source == "readonly_mode"

    d = _evaluate(settings, "some_future_tool", {}, plan_only=True)
    assert d.outcome == "deny" and d.policy_source == "plan_only"


def test_hook_veto_beats_high_risk_boundary_ask(tmp_path):
    """PreToolUse hook 否决先于高危命令的人工确认，不弹批准后仍被拒的卡。"""
    settings = _settings(tmp_path, tool_permission_mode="auto")
    _trust(settings)
    snap = build_policy_snapshot(
        settings,
        workspace=settings.tool_workspace,
        workspace_trusted=True,
        conversation_id=7,
    )
    engine = PermissionEngine(settings, snap)
    d = engine.evaluate(
        PolicyContext(
            tool="bash",
            args={"command": "shutdown /s /t 0"},
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap,
            hook_denied="禁止执行关机命令",
            conversation_id=7,
        )
    )
    assert d.outcome == "deny" and d.policy_source == "hook"
    assert d.risk == "high"


def test_tool_kind_allow_rules_reject_side_effect_and_unknown_tools(tmp_path):
    """tool 型 allow 规则不得等价于 Bash(*)/Write(**)；只读/流程工具仍可建。"""
    for tool_name in (
        "bash",
        "bash_background",
        "write_file",
        "edit_file",
        "delete_file",
        "write_skill",
        "add_document",
        "some_future_tool",
    ):
        with pytest.raises(ValueError):
            rules_mod.add_rule(
                None,
                effect="allow",
                matcher={"kind": "tool", "tool": tool_name},
                scope="user",
            )
    rule = rules_mod.add_rule(
        None,
        effect="allow",
        matcher={"kind": "tool", "tool": "web_fetch"},
        scope="user",
    )
    assert rule["matcher"] == {"kind": "tool", "tool": "web_fetch"}

    # 历史残留的宽泛 tool 型 allow 规则在匹配期失效；deny/ask 不受此限
    broad = {
        "effect": "allow",
        "tool": "bash",
        "matcher": {"kind": "tool", "tool": "bash"},
        "scope": "user",
    }
    assert rules_mod.rule_matches(broad, "bash", {"command": "echo hi"}, None) is False
    deny = dict(broad, effect="deny")
    assert rules_mod.rule_matches(deny, "bash", {"command": "echo hi"}, None) is True
    ask = dict(broad, effect="ask")
    assert rules_mod.rule_matches(ask, "bash", {"command": "echo hi"}, None) is True

    # 自定义计划权限包走同一校验：宽泛 tool 规则进不了包
    from app.permission import plan_bundle

    bad = plan_bundle.build_plan_bundle(
        _settings(tmp_path), tmp_path, {"rules": [{"matcher": {"kind": "tool", "tool": "bash"}}]}
    )
    assert bad["rules"] == []


def test_command_rule_only_matches_its_recorded_exec_tool(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    rule = {
        "effect": "allow",
        "tool": "bash",
        "matcher": {"kind": "command", "program": "pytest", "args_prefix": []},
        "scope": "user",
    }
    assert rules_mod.rule_matches(rule, "bash", {"command": "pytest -q"}, ws) is True
    assert (
        rules_mod.rule_matches(rule, "bash_background", {"command": "pytest -q"}, ws)
        is False
    )
    bg_rule = dict(rule, tool="bash_background")
    assert rules_mod.rule_matches(bg_rule, "bash", {"command": "pytest -q"}, ws) is False
    assert (
        rules_mod.rule_matches(bg_rule, "bash_background", {"command": "pytest -q"}, ws)
        is True
    )


def test_strict_mode_engine_denies_outside_workspace_paths(tmp_path):
    """严格档的工作区隔离在引擎层生效（硬边界，任何模式不可绕过）。"""
    outside = tmp_path / "outside.txt"
    settings = _settings(
        tmp_path, tool_permission_mode="auto", permission_strict_mode=True
    )
    _trust(settings)
    d = _evaluate(settings, "write_file", {"path": str(outside), "content": "x"})
    assert d.outcome == "deny" and d.policy_source == "hard_boundary"
    assert d.reason_code == "outside_workspace"
    d = _evaluate(settings, "read_file", {"path": str(outside)})
    assert d.outcome == "deny" and d.reason_code == "outside_workspace"
    # 工作区内照常
    assert _evaluate(settings, "write_file", {"path": "inside.txt", "content": "x"}).outcome == "allow"
    # bypass 也不能绕过严格档越界（硬边界优先级）
    bypass = _settings(
        tmp_path, tool_permission_mode="bypass", permission_strict_mode=True
    )
    _trust(bypass)
    d = _evaluate(bypass, "write_file", {"path": str(outside), "content": "x"})
    assert d.outcome == "deny" and d.reason_code == "outside_workspace"
    # 日常档不启用引擎级边界（工具层按档位放行工作区外普通路径）
    daily = _settings(
        tmp_path, tool_permission_mode="auto", permission_strict_mode=False
    )
    _trust(daily)
    d = _evaluate(daily, "write_file", {"path": str(outside), "content": "x"})
    assert d.outcome == "allow"

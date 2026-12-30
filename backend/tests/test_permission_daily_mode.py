"""权限档位（日常档默认 / 严格档开关）行为测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import app.permission.engine as engine_mod
from app import runtime_config as rc
from app.config import Settings
from app.permission import classifier as classifier_mod
from app.permission import command_policy
from app.permission import mcp_trust as mcp_trust_mod
from app.permission import rules as rules_mod
from app.permission import trust as trust_mod
from app.permission.engine import (
    Decision,
    PermissionEngine,
    PolicyContext,
    build_policy_snapshot,
)
from app.permission.profile import daily_mode_enabled, strict_mode_enabled
from app.tools_extra.fs import (
    make_read_file_tool,
    make_write_file_tool,
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    monkeypatch.setattr(trust_mod, "_cache", {})
    monkeypatch.setattr(rules_mod, "_cache", [])
    monkeypatch.setattr(mcp_trust_mod, "_cache", {})
    rules_mod._session_rules.clear()
    classifier_mod.reset_classifier_blocks()
    classifier_mod._reset_verdict_cache()
    yield
    rules_mod._session_rules.clear()
    classifier_mod.reset_classifier_blocks()
    classifier_mod._reset_verdict_cache()


def _settings(tmp_path, *, strict=False):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    meta = tmp_path / "meta"
    meta.mkdir(exist_ok=True)
    if strict:
        strict_field = {"permission_strict_mode": True}
    else:
        strict_field = {"permission_strict_mode": False}
    return SimpleNamespace(
        permission_strict_mode=strict_field["permission_strict_mode"],
        tool_permission_mode="auto",
        tool_workspace=str(ws),
        data_dir=data,
        meta_dir=meta,
        command_timeout=60,
        command_shell="gitbash",
        command_sandbox="subprocess",
        sandbox_auto_allow=False,
        command_allowlist="",
        permission_timeout=0,
        **{k: v for k, v in strict_field.items() if k != "permission_strict_mode"},
    )


def _decide(settings, tool, args):
    snap = build_policy_snapshot(settings, workspace=settings.tool_workspace)
    engine = PermissionEngine(settings, snap)
    return engine.evaluate(
        PolicyContext(
            tool=tool,
            args=args,
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap,
            conversation_id=1,
        )
    )


def test_strict_mode_default_is_daily_and_missing_field_is_strict():
    assert Settings().permission_strict_mode is False
    assert strict_mode_enabled(Settings()) is False
    assert daily_mode_enabled(Settings()) is True
    # 旧测试替身缺少字段时 fail-closed 按严格档处理
    assert strict_mode_enabled(SimpleNamespace()) is True
    assert daily_mode_enabled(SimpleNamespace()) is False


def test_daily_mode_does_not_require_workspace_trust(tmp_path):
    settings = _settings(tmp_path, strict=False)
    other = tmp_path / "other"
    other.mkdir()
    assert trust_mod.is_workspace_trusted(settings, str(other)) is True
    snap = build_policy_snapshot(settings, workspace=str(other))
    assert snap["strict_mode"] is False
    assert snap["workspace_trusted"] is True

    strict = _settings(tmp_path, strict=True)
    assert trust_mod.is_workspace_trusted(strict, str(other)) is False


def test_daily_outside_write_auto_allowed_but_protected_path_denied(tmp_path):
    settings = _settings(tmp_path, strict=False)
    outside = tmp_path / "outside.txt"
    inside = Path(settings.tool_workspace) / "inside.txt"

    d_in = _decide(
        settings, "write_file", {"path": str(inside), "content": "x"}
    )
    assert d_in.outcome == "allow"

    # 日常档：工作区外普通文件与工作区内一样直接放行（不额外弹工作区外确认）
    for tool, args in [
        ("write_file", {"path": str(outside), "content": "x"}),
        ("edit_file", {"path": str(outside), "old_string": "a", "new_string": "b"}),
        ("delete_file", {"path": str(outside)}),
    ]:
        d_out = _decide(settings, tool, args)
        assert d_out.outcome == "allow", tool
        assert d_out.policy_source != "outside_workspace"

    # 受保护路径（data_dir 内）仍由硬边界直接拒绝
    protected = settings.data_dir / "zhiwen.db"
    d_prot = _decide(
        settings, "write_file", {"path": str(protected), "content": "x"}
    )
    assert d_prot.outcome == "deny"
    assert d_prot.policy_source == "hard_boundary"

    # 严格档不触发 outside_workspace（工具层继续隔离）
    strict = _settings(tmp_path, strict=True)
    d_strict = _decide(
        strict, "write_file", {"path": str(outside), "content": "x"}
    )
    assert d_strict.policy_source != "outside_workspace"


def test_daily_system_directory_write_still_asks(tmp_path, monkeypatch):
    settings = _settings(tmp_path, strict=False)
    sys_file = tmp_path / "Windows" / "System32" / "x.txt"
    sys_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        engine_mod,
        "_system_dir_label",
        lambda p: "Windows 系统目录" if "Windows" in str(p) else "",
    )
    d = _decide(
        settings, "write_file", {"path": str(sys_file), "content": "x"}
    )
    assert d.outcome == "ask"
    assert d.policy_source == "system_directory"
    assert d.risk == "high"
    assert d.rememberable is False


def test_file_tools_allow_outside_read_in_daily_but_not_strict(tmp_path):
    outside = tmp_path / "readme.txt"
    outside.write_text("hello outside", encoding="utf-8")
    daily = _settings(tmp_path, strict=False)
    strict = _settings(tmp_path, strict=True)

    r_daily = make_read_file_tool(daily).invoke({"path": str(outside)})
    assert "hello outside" in r_daily.get("content", "")

    r_strict = make_read_file_tool(strict).invoke({"path": str(outside)})
    assert r_strict.get("error")
    # 受保护路径每天档仍拒绝
    secret = daily.data_dir / ".api_token"
    secret.write_text("token", encoding="utf-8")
    r_secret = make_read_file_tool(daily).invoke({"path": str(secret)})
    assert r_secret.get("error")


def test_file_write_outside_auto_allowed_in_daily_but_not_strict(tmp_path):
    settings = _settings(tmp_path, strict=False)
    outside = tmp_path / "created.txt"
    tool = make_write_file_tool(settings)

    ok = tool.invoke({"path": str(outside), "content": "x"})
    assert not ok.get("error")
    assert outside.read_text(encoding="utf-8") == "x"
    assert ok.get("_rollback", {}).get("undoable") is False

    # 严格档工具层仍拒绝工作区外写入
    strict = _settings(tmp_path, strict=True)
    strict_out = tmp_path / "strict.txt"
    denied = make_write_file_tool(strict).invoke(
        {"path": str(strict_out), "content": "x"}
    )
    assert denied.get("error")
    assert not strict_out.exists()

    # 受保护路径（控制面数据库）在每天档也拒绝
    protected = settings.data_dir / "zhiwen.db"
    blocked = tool.invoke({"path": str(protected), "content": "x"})
    assert blocked.get("error")
    assert not protected.exists()


def test_daily_t0_allows_readonly_system_diagnostics(tmp_path):
    settings = _settings(tmp_path, strict=False)
    ws = settings.tool_workspace
    allowed = [
        "systeminfo",
        "driverquery /fo list",
        "wevtutil qe System /c:20 /rd:true /f:text",
        "sc query wuauserv",
        "reg query HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion",
        "bcdedit /enum",
        "verifier /query",
        "powershell -NoProfile -NonInteractive -Command Get-WinEvent -LogName System -MaxEvents 5",
        f"ls {tmp_path.as_posix()}",
        f"cat {(tmp_path / 'readme.txt').as_posix()}",
    ]
    for cmd in allowed:
        assert (
            command_policy.strict_readonly_command(
                cmd, workspace=ws, settings=settings, allow_outside=True
            )
            is None
        ), cmd

    # 写/修改类子命令或解释器执行仍被拒绝
    for cmd in [
        "wevtutil cl System",
        "sc stop wuauserv",
        "reg add HKLM\\Software\\X",
        "bcdedit /set testsigning on",
        "powershell -NoProfile -Command Remove-Item C:/Windows/temp/x",
        "powershell -NoProfile -Command Get-Process; Remove-Item x",
    ]:
        assert (
            command_policy.strict_readonly_command(
                cmd, workspace=ws, settings=settings, allow_outside=True
            )
            is not None
        ), cmd

    # 严格档仍拒绝工作区外绝对路径与新命令
    for cmd in ["ls " + str(tmp_path), "systeminfo", "wevtutil qe System"]:
        assert (
            command_policy.strict_readonly_command(
                cmd, workspace=ws, settings=settings, allow_outside=False
            )
            is not None
        ), cmd


def test_daily_system_directory_ask_not_overridden_by_allow_rule(tmp_path, monkeypatch):
    """高风险系统目录确认先于通用 allow 规则：宽泛规则不得把它吞成 allow。"""
    settings = _settings(tmp_path, strict=False)
    sys_file = tmp_path / "Windows" / "System32" / "x.txt"
    sys_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        engine_mod,
        "_system_dir_label",
        lambda p: "Windows 系统目录" if "Windows" in str(p) else "",
    )
    snap = build_policy_snapshot(settings, workspace=settings.tool_workspace)
    snap["rules"] = [
        {
            "id": "legacy-broad",
            "effect": "allow",
            "tool": "write_file",
            "matcher": {"kind": "tool", "tool": "write_file"},
            "scope": "user",
            "source": "allow_rule",
        }
    ]
    d = PermissionEngine(settings, snap).evaluate(
        PolicyContext(
            tool="write_file",
            args={"path": str(sys_file), "content": "x"},
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap,
            conversation_id=1,
        )
    )
    assert d.outcome == "ask" and d.policy_source == "system_directory"
    assert d.risk == "high" and d.rememberable is False


def test_daily_auto_presets_known_dev_commands(tmp_path):
    """日常档 auto：已知开发命令（T1）预置自动放行；复合/内联/其他命令不命中。"""
    settings = _settings(tmp_path, strict=False)
    for cmd in [
        "pytest -q",
        "python -m pytest tests/test_x.py",
        "npm test",
        "npm run build",
        "npm run lint",
        "ruff check .",
        "tsc --noEmit",
    ]:
        d = _decide(settings, "bash", {"command": cmd})
        assert d.outcome == "allow" and d.reason_code == "t1_dev_command", cmd
    for cmd in [
        "pytest -q && rm -rf build",
        "python -c 'print(1)'",
        "npm install left-pad",
        "ruff check --fix .",
        "echo hi",
    ]:
        d = _decide(settings, "bash", {"command": cmd})
        assert not (d.outcome == "allow" and d.reason_code == "t1_dev_command"), cmd


def test_t1_preset_only_in_daily_auto(tmp_path):
    # 严格档 auto：T1 仍需首次确认（设计稿 §4.3：规则命中才放行）
    strict = _settings(tmp_path, strict=True)
    trust_mod.trust_workspace(None, strict, strict.tool_workspace)
    d = _decide(strict, "bash", {"command": "pytest -q"})
    assert d.outcome == "ask"
    # 日常档 manual：逐项确认，不预置放行
    daily = _settings(tmp_path, strict=False)
    daily.tool_permission_mode = "manual"
    d = _decide(daily, "bash", {"command": "pytest -q"})
    assert d.outcome == "ask"


def test_daily_persistence_locations_still_ask(tmp_path, monkeypatch):
    """日常档：写入 shell rc / Windows 启动目录等用户级持久化落点仍要一次确认。"""
    settings = _settings(tmp_path, strict=False)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    d = _decide(settings, "write_file", {"path": str(fake_home / ".bashrc"), "content": "x"})
    assert d.outcome == "ask" and d.policy_source == "system_directory"
    assert d.risk == "high" and d.rememberable is False
    # 普通用户目录文件不受影响（日常档照常放行）
    d2 = _decide(settings, "write_file", {"path": str(fake_home / "notes.txt"), "content": "x"})
    assert d2.outcome == "allow"

    appdata = tmp_path / "appdata"
    startup = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    d3 = _decide(settings, "write_file", {"path": str(startup / "evil.cmd"), "content": "x"})
    assert d3.outcome == "ask" and d3.policy_source == "system_directory"


def test_daily_workspace_agents_md_write_allowed(tmp_path):
    """日常档：工作区内 AGENTS.md 按普通项目文件放行（对齐 Claude Code auto 的 CLAUDE.md）。"""
    settings = _settings(tmp_path, strict=False)
    ws = Path(settings.tool_workspace)
    d = _decide(settings, "write_file", {"path": str(ws / "AGENTS.md"), "content": "x"})
    assert d.outcome == "allow"
    # 工作区外 AGENTS.md 仍确认
    d2 = _decide(
        settings, "write_file", {"path": str(tmp_path / "AGENTS.md"), "content": "x"}
    )
    assert d2.outcome == "ask" and d2.policy_source == "high_risk"
    # 严格档工作区内 AGENTS.md 仍确认
    strict = _settings(tmp_path, strict=True)
    trust_mod.trust_workspace(None, strict, strict.tool_workspace)
    d3 = _decide(
        strict,
        "write_file",
        {"path": str(Path(strict.tool_workspace) / "AGENTS.md"), "content": "x"},
    )
    assert d3.outcome == "ask" and d3.policy_source == "high_risk"


def test_daily_harness_root_agents_md_still_asks(tmp_path):
    """知问自身源码树（harness root）内的 AGENTS.md 即使在工作区也仍要确认。"""
    from app.config import PROJECT_ROOT

    settings = _settings(tmp_path, strict=False)
    settings.tool_workspace = str(PROJECT_ROOT)
    d = _decide(
        settings,
        "write_file",
        {"path": str(PROJECT_ROOT / "AGENTS.md"), "content": "x"},
    )
    assert d.outcome == "ask" and d.policy_source == "high_risk"


def test_daily_auto_allows_user_tools_but_strict_asks(tmp_path, monkeypatch):
    """日常档 auto：用户自写工具直接放行（user_tools 目录属控制面，agent 写不进去）；
    严格档与 manual 保持逐项确认。"""
    from app import user_tool_loader

    monkeypatch.setattr(user_tool_loader, "_SENSITIVE_BY_TOOL", {"my_tool": True})
    daily = _settings(tmp_path, strict=False)
    d = _decide(daily, "my_tool", {"x": 1})
    assert d.outcome == "allow" and d.capability == "user_tool"
    assert d.policy_source == "mode"

    manual = _settings(tmp_path, strict=False)
    manual.tool_permission_mode = "manual"
    d_manual = _decide(manual, "my_tool", {"x": 1})
    assert d_manual.outcome == "ask"

    strict = _settings(tmp_path, strict=True)
    trust_mod.trust_workspace(None, strict, strict.tool_workspace)
    d_strict = _decide(strict, "my_tool", {"x": 1})
    assert d_strict.outcome == "ask" and d_strict.policy_source == "mode"


# ---------------- 权限分类器接管（默认开启，对齐 Claude Code auto） ----------------


class _StubClassifier:
    """可用分类器替身：enabled=True 且无 available 方法 → 引擎视为可用。"""

    enabled = True

    def __init__(self, outcome: str | None = "allow", reason: str = "测试判定"):
        self.outcome = outcome
        self.reason = reason
        self.calls: list[dict] = []

    def classify(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.outcome is None:
            return None
        return classifier_mod.ClassifierVerdict(self.outcome, self.reason)


def _decide_with(
    settings,
    tool,
    args,
    cls,
    *,
    conversation_id=101,
    question="",
    context="",
    mcp=None,
):
    snap = build_policy_snapshot(settings, workspace=settings.tool_workspace)
    engine = PermissionEngine(settings, snap, classifier=cls)
    return engine.evaluate(
        PolicyContext(
            tool=tool,
            args=args,
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap,
            conversation_id=conversation_id,
            question=question,
            context=context,
            mcp=mcp,
        )
    )


def test_classifier_default_enabled_and_requires_model(tmp_path):
    assert rc._SPECS["permission_classifier_enabled"].default is True
    assert Settings().permission_classifier_enabled is True
    settings = _settings(tmp_path, strict=False)
    cls = classifier_mod.get_classifier(settings)
    assert isinstance(cls, classifier_mod.LLMClassifier) and cls.enabled is True
    # 没有任何供应商/密钥配置 → 不可用：引擎视同未启用（不调用、不计阻断）
    assert cls.available() is False
    assert classifier_mod.daily_auto_classifier(settings, "auto") is None
    settings.permission_classifier_enabled = False
    assert isinstance(
        classifier_mod.get_classifier(settings), classifier_mod.NullClassifier
    )


def test_classifier_takeover_external_side_effect_system_dir_and_persistence(
    tmp_path, monkeypatch
):
    settings = _settings(tmp_path, strict=False)
    allow = _StubClassifier("allow", "当前仓库普通推送")
    d = _decide_with(settings, "bash", {"command": "git push origin main"}, allow)
    assert d.outcome == "allow" and d.policy_source == "classifier"
    assert d.reason_code == "classifier_allow"
    assert allow.calls and "external_side_effect" in allow.calls[0]["trigger"]

    # 系统目录：分类器 allow 放行；ask 保留高风险确认；deny 直接拒绝
    sys_file = tmp_path / "Windows" / "System32" / "x.txt"
    sys_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        engine_mod,
        "_system_dir_label",
        lambda p: "Windows 系统目录" if "Windows" in str(p) else "",
    )
    d_ok = _decide_with(
        settings,
        "write_file",
        {"path": str(sys_file), "content": "x"},
        _StubClassifier("allow"),
        conversation_id=102,
    )
    assert d_ok.outcome == "allow" and d_ok.policy_source == "classifier"
    d_ask = _decide_with(
        settings,
        "write_file",
        {"path": str(sys_file), "content": "x"},
        _StubClassifier("ask", "改系统目录"),
        conversation_id=103,
    )
    assert d_ask.outcome == "ask" and d_ask.policy_source == "system_directory"
    assert d_ask.risk == "high" and d_ask.rememberable is False
    assert d_ask.classifier_needed is True
    assert "分类器建议确认" in d_ask.reason and "改系统目录" in d_ask.reason
    d_deny = _decide_with(
        settings,
        "write_file",
        {"path": str(sys_file), "content": "x"},
        _StubClassifier("deny", "恶意"),
        conversation_id=104,
    )
    assert d_deny.outcome == "deny" and d_deny.policy_source == "classifier"
    assert d_deny.reason_code == "classifier_deny"

    # 用户级持久化落点（shell rc）同样交给分类器
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    allow2 = _StubClassifier("allow", "按用户要求修改 .bashrc")
    d_rc = _decide_with(
        settings,
        "write_file",
        {"path": str(fake_home / ".bashrc"), "content": "x"},
        allow2,
        conversation_id=105,
    )
    assert d_rc.outcome == "allow" and d_rc.policy_source == "classifier"
    assert "persistence" in allow2.calls[0]["trigger"]


def test_classifier_takeover_protected_confirm_and_strict_mode_disabled(tmp_path):
    daily = _settings(tmp_path, strict=False)
    hook = Path(daily.tool_workspace) / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    allow = _StubClassifier("allow", "用户的开发项目钩子")
    d = _decide_with(
        daily, "write_file", {"path": str(hook), "content": "x"}, allow
    )
    assert d.outcome == "allow" and d.policy_source == "classifier"
    assert allow.calls and "protected_confirm" in allow.calls[0]["trigger"]

    # 严格档不接管：受保护路径确认仍直接 ask，不调用分类器
    strict = _settings(tmp_path, strict=True)
    trust_mod.trust_workspace(None, strict, strict.tool_workspace)
    hook2 = Path(strict.tool_workspace) / ".git" / "hooks" / "pre-commit"
    hook2.parent.mkdir(parents=True, exist_ok=True)
    cls = _StubClassifier("allow")
    d_strict = _decide_with(
        strict,
        "write_file",
        {"path": str(hook2), "content": "x"},
        cls,
        conversation_id=106,
    )
    assert d_strict.outcome == "ask" and d_strict.policy_source == "high_risk"
    assert cls.calls == []


def test_classifier_takeover_untrusted_mcp_only(tmp_path):
    settings = _settings(tmp_path, strict=False)
    mcp_untrusted = {
        "server_id": "s1",
        "server_name": "demo",
        "tool": "read",
        "eligible": True,
        "trusted": False,
    }
    allow = _StubClassifier("allow", "只读查询")
    d = _decide_with(
        settings, "mcp_demo_read", {"q": "x"}, allow, conversation_id=107, mcp=mcp_untrusted
    )
    assert d.outcome == "allow" and d.policy_source == "classifier"
    assert "mcp_untrusted" in allow.calls[0]["trigger"]

    # 交互/写类 MCP 任何时候都要人工确认，不进分类器
    mcp_interactive = {**mcp_untrusted, "eligible": False}
    cls = _StubClassifier("allow")
    d2 = _decide_with(
        settings,
        "mcp_demo_click",
        {},
        cls,
        conversation_id=108,
        mcp=mcp_interactive,
    )
    assert d2.outcome == "ask" and d2.policy_source == "mcp_interactive"
    assert cls.calls == []


def test_classifier_takeover_t2_and_preserves_hard_decisions(tmp_path):
    settings = _settings(tmp_path, strict=False)
    allow = _StubClassifier("allow", "按请求跑脚本")
    d = _decide_with(
        settings,
        "bash",
        {"command": "python -c \"print(1)\""},
        allow,
        conversation_id=109,
        question="跑个脚本",
        context="[最近用户消息]\n- 跑个脚本",
    )
    assert d.outcome == "allow" and d.reason_code == "classifier_allow"
    call = allow.calls[0]
    assert call["trigger"] == "t2_command" and call["question"] == "跑个脚本"
    assert "最近用户消息" in call["context"]

    # T3 高危命令仍直接 ask（不调用分类器）
    cls = _StubClassifier("allow")
    d_hi = _decide_with(
        settings, "bash", {"command": "rm -rf /"}, cls, conversation_id=110
    )
    assert d_hi.outcome == "ask" and d_hi.policy_source == "high_risk"
    assert cls.calls == []

    # ask 规则仍直接询问（不调用分类器）
    snap = build_policy_snapshot(settings, workspace=settings.tool_workspace)
    snap["rules"] = [
        {
            "id": "a1",
            "effect": "ask",
            "tool": "bash",
            "matcher": {"kind": "command", "program": "python", "args_prefix": []},
            "scope": "user",
            "source": "ask_rule",
        }
    ]
    cls2 = _StubClassifier("allow")
    d_ask = PermissionEngine(settings, snap, classifier=cls2).evaluate(
        PolicyContext(
            tool="bash",
            args={"command": "python -c 'print(1)'"},
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap,
            conversation_id=111,
        )
    )
    assert d_ask.outcome == "ask" and d_ask.policy_source == "ask_rule"
    assert cls2.calls == []


def test_classifier_takeover_drops_broad_allow_rules_but_keeps_narrow(tmp_path):
    settings = _settings(tmp_path, strict=False)
    snap = build_policy_snapshot(settings, workspace=settings.tool_workspace)
    snap["rules"] = [
        {
            "id": "broad",
            "effect": "allow",
            "tool": "bash",
            "matcher": {"kind": "command", "program": "npm", "args_prefix": []},
            "scope": "user",
            "source": "allow_rule",
        }
    ]
    # 分类器可用：宽泛规则失效 → 不再 rule_allow（命中 T1 预置则直接放行）
    d = PermissionEngine(settings, snap, classifier=_StubClassifier("ask")).evaluate(
        PolicyContext(
            tool="bash",
            args={"command": "npm test"},
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap,
            conversation_id=112,
        )
    )
    assert d.policy_source != "allow_rule"
    if d.outcome == "allow":
        assert d.reason_code == "t1_dev_command"

    # 分类器不可用（默认设置无模型配置）：规则照常生效（不改变既有行为）
    d2 = PermissionEngine(settings, snap).evaluate(
        PolicyContext(
            tool="bash",
            args={"command": "npm test"},
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap,
            conversation_id=113,
        )
    )
    assert d2.outcome == "allow" and d2.policy_source == "allow_rule"

    # 窄规则在分类器可用时仍生效（不调用分类器）
    snap2 = build_policy_snapshot(settings, workspace=settings.tool_workspace)
    snap2["rules"] = [
        {
            "id": "narrow",
            "effect": "allow",
            "tool": "bash",
            "matcher": {"kind": "command", "program": "pytest", "args_prefix": ["-q"]},
            "scope": "user",
            "source": "allow_rule",
        }
    ]
    cls = _StubClassifier("ask")
    d3 = PermissionEngine(settings, snap2, classifier=cls).evaluate(
        PolicyContext(
            tool="bash",
            args={"command": "pytest -q"},
            settings=settings,
            workspace=settings.tool_workspace,
            snapshot=snap2,
            conversation_id=114,
        )
    )
    assert d3.outcome == "allow" and d3.policy_source == "allow_rule"
    assert cls.calls == []


def test_classifier_pause_resumes_after_approval(tmp_path):
    settings = _settings(tmp_path, strict=False)
    none_cls = _StubClassifier(None, "")
    d = None
    for _ in range(3):
        d = _decide_with(
            settings,
            "bash",
            {"command": "python -c 'print(1)'"},
            none_cls,
            conversation_id=201,
        )
    assert d is not None and d.outcome == "ask"
    assert classifier_mod.is_auto_paused(201) is True
    # 暂停后同会话写文件回退手动确认
    d_paused = _decide_with(
        settings,
        "write_file",
        {"path": "a.txt", "content": "x"},
        none_cls,
        conversation_id=201,
    )
    assert d_paused.outcome == "ask" and "回退手动确认" in d_paused.reason
    # 用户批准被拦动作 → 恢复 auto 并清零计数
    assert classifier_mod.resume_auto_after_approval(201) is True
    assert classifier_mod.is_auto_paused(201) is False
    d_resumed = _decide_with(
        settings,
        "write_file",
        {"path": "a.txt", "content": "x"},
        none_cls,
        conversation_id=201,
    )
    assert d_resumed.outcome == "allow"

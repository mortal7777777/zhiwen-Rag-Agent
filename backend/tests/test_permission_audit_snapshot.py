"""权限模型 v2 · Phase 0 §5.7/5.8：权限审计、工作区 pre-image 快照、hook 前置 veto。"""

from __future__ import annotations

import hashlib
import json
import os
import queue
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import SystemMessage, ToolMessage

from app import maintenance
from app.agent.nodes import tools as tools_mod
from app.agent.nodes.tools import _tools_node
from app.agent.state import EventBus
from app.permission import audit as audit_mod
from app.permission import snapshot as snapshot_mod
from app.permission.audit import purge_audit, record_decision, sanitize_args
from app.permission.snapshot import (
    MAX_SNAPSHOT_BYTES,
    _enforce_quota,
    backup_before_write,
    purge_workspace_backups,
    workspace_backup_root,
)
from app.tools_extra.fs import (
    make_delete_file_tool,
    make_edit_file_tool,
    make_file_tool,
    make_write_file_tool,
)


class _FakeInterrupt(Exception):
    def __init__(self, payload):
        super().__init__("interrupted")
        self.payload = payload


class _RecordingTool:
    def __init__(self, name):
        self.name = name
        self.calls: list[dict] = []

    def invoke(self, args):
        self.calls.append(dict(args))
        return {"summary": "已执行", "path": args.get("path", "")}


def _settings(tmp_path, **overrides):
    ws = tmp_path / "ws"
    data = tmp_path / "data"
    meta = tmp_path / "meta"
    ws.mkdir(exist_ok=True)
    data.mkdir(exist_ok=True)
    meta.mkdir(exist_ok=True)
    base = dict(
        reasoning_summary_enabled=False,
        verify_auto_detect=False,
        verify_command="",
        tool_permission_mode="acceptedits",
        permission_timeout=0,
        command_allowlist="",
        agent_max_iterations=12,
        agent_max_failures=3,
        task_mode_detect=True,
        agent_task_max_failures=6,
        agent_task_max_iterations=50,
        tool_workspace=str(ws),
        data_dir=data,
        meta_dir=meta,
        command_timeout=60,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _trust(trust_mod, settings):
    trust_mod.trust_workspace(None, settings, str(settings.tool_workspace))


@pytest.fixture(autouse=True)
def _trust_cache(monkeypatch):
    from app.permission import trust

    monkeypatch.setattr(trust, "_cache", {})
    return trust


def _make_env(calls, settings, *, db=None, runtime=None, plan_only=False):
    by_name: dict[str, _RecordingTool] = {}
    tool_calls = []
    for name, call_id, args in calls:
        if name not in by_name:
            by_name[name] = _RecordingTool(name)
        tool_calls.append({"name": name, "id": call_id, "args": args})
    bus = EventBus(queue.Queue())
    state = {
        "runtime": runtime if runtime is not None else {"conv_id": None},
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
        "plan_only": plan_only,
    }
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=settings),
        bus=bus,
        db=db,
        stop_event=None,
        tools=list(by_name.values()),
        title_holder=[],
        title_thread=None,
    )
    return state, SimpleNamespace(context=deps), by_name, bus


def _drain_events(bus: EventBus) -> list[dict]:
    events = []
    while True:
        try:
            events.append(bus._queue.get_nowait())
        except queue.Empty:
            return events


def _pre_calls(hook_calls) -> list:
    return [c for c in hook_calls if c[0] == "pre_tool_use"]


def _audit_lines(settings) -> list[dict]:
    directory = audit_mod.audit_dir(settings)
    if directory is None or not directory.is_dir():
        return []
    lines: list[dict] = []
    for path in sorted(directory.glob("*.jsonl")):
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                lines.append(json.loads(raw))
    return lines


def _fake_hooks(monkeypatch, results, *, events=None):
    """让 tools 节点的 hook 读取返回快照，并按事件返回预设结果（不启动子进程）。"""
    calls: list[tuple[str, str, dict]] = []
    snapshot = [{"name": "h", "command": "noop", "events": events or ["pre_tool_use"]}]

    def fake_load(db):
        return snapshot

    def fake_run(hooks, event, tool_name, payload):
        calls.append((event, tool_name, dict(payload or {})))
        if event == "pre_tool_use":
            return [dict(r) for r in results]
        return []

    monkeypatch.setattr("app.hooks.load_hooks", fake_load)
    monkeypatch.setattr("app.hooks.run_hooks_from", fake_run)
    return calls


# ---------------- 审计脱敏与落盘 ----------------


def test_audit_record_and_sanitize_never_store_write_file_content(tmp_path):
    settings = _settings(tmp_path)
    record_decision(
        settings,
        tool="write_file",
        decision="allow",
        policy_source="mode",
        risk="normal",
        call_id="c1",
        conversation_id=7,
        args={"path": "a.txt", "content": "TOPSECRET-CONTENT"},
    )
    lines = _audit_lines(settings)
    assert len(lines) == 1
    entry = lines[0]
    assert entry["tool"] == "write_file"
    assert entry["decision"] == "allow"
    assert entry["policy_source"] == "mode"
    assert entry["call_id"] == "c1"
    assert entry["conversation_id"] == 7
    assert entry["args"]["path"] == "a.txt"
    assert entry["args"]["content_len"] == len("TOPSECRET-CONTENT")
    assert (
        entry["args"]["content_sha256"]
        == hashlib.sha256(b"TOPSECRET-CONTENT").hexdigest()
    )
    raw = next(audit_mod.audit_dir(settings).glob("*.jsonl")).read_text(
        encoding="utf-8"
    )
    assert "TOPSECRET-CONTENT" not in raw


def test_audit_sanitize_edit_bash_and_other_args():
    edit = sanitize_args(
        "edit_file",
        {"path": "a.py", "old_string": "old", "new_string": "new", "replace_all": True},
    )
    assert edit["old_len"] == 3 and edit["new_len"] == 3
    assert "old_string" not in edit and "new_string" not in edit
    assert edit["replace_all"] is True

    bash = sanitize_args("bash", {"command": "echo hi", "cwd": "/tmp", "extra": 1})
    assert bash == {"command": "echo hi", "cwd": "/tmp"}

    other = sanitize_args("mcp_x", {"query": "q" * 400, "content": "SECRET", "n": 1})
    assert len(other["query"]) == 300
    assert other["n"] == 1
    assert "content" not in other and other["content_len"] == len("SECRET")


def test_purge_audit_removes_old_and_keeps_recent(tmp_path):
    settings = _settings(tmp_path)
    directory = audit_mod.audit_dir(settings)
    directory.mkdir(parents=True, exist_ok=True)
    old = directory / "2020-01-01.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    new = directory / (
        datetime.now().strftime("%Y-%m-%d") + ".jsonl"
    )
    new.write_text("{}\n", encoding="utf-8")

    preview = purge_audit(settings, 30, dry_run=True)
    assert preview["files"] == 1 and old.exists()

    result = purge_audit(settings, 30)
    assert result["files"] == 1
    assert not old.exists() and new.exists()
    assert purge_audit(settings, 0)["files"] == 0


# ---------------- 工作区 pre-image 快照 ----------------


def test_write_file_overwrite_creates_preimage_backup(tmp_path):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    target = ws / "notes.md"
    target.write_text("OLD CONTENT", encoding="utf-8")

    tool = make_write_file_tool(settings)
    result = tool.invoke({"path": "notes.md", "content": "NEW CONTENT"})

    assert "error" not in result
    assert target.read_text(encoding="utf-8") == "NEW CONTENT"
    backup = result["backup"]
    assert backup["attempted"] is True
    backup_path = workspace_backup_root(settings, ws) / "notes.md"
    assert backup_path.read_text(encoding="utf-8") == "OLD CONTENT"
    assert backup["sha256"] == hashlib.sha256(b"OLD CONTENT").hexdigest()
    manifest = (workspace_backup_root(settings, ws) / "manifest.jsonl").read_text(
        encoding="utf-8"
    )
    row = json.loads(manifest.splitlines()[0])
    assert row["rel_path"] == "notes.md"
    assert row["backup_path"] == str(backup_path)


def test_write_file_new_file_has_no_preimage(tmp_path):
    settings = _settings(tmp_path)
    tool = make_write_file_tool(settings)
    result = tool.invoke({"path": "fresh.md", "content": "NEW"})
    assert "error" not in result
    assert "backup" not in result
    assert not workspace_backup_root(settings, tmp_path / "ws").exists()


def test_edit_file_and_file_tool_backup_before_overwrite(tmp_path):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    target = ws / "code.py"
    target.write_text("a = 1\n", encoding="utf-8")

    edit = make_edit_file_tool(settings)
    result = edit.invoke(
        {"path": "code.py", "old_string": "a = 1", "new_string": "a = 2"}
    )
    assert "error" not in result
    assert result["backup"]["attempted"] is True
    assert target.read_text(encoding="utf-8") == "a = 2\n"
    backup_path = workspace_backup_root(settings, ws) / "code.py"
    assert backup_path.read_text(encoding="utf-8") == "a = 1\n"

    ft = make_file_tool(settings)
    appended = ft.invoke({"operation": "append", "path": "code.py", "content": "b = 3\n"})
    assert "error" not in appended
    assert appended["backup"]["attempted"] is True
    # Phase 2：同一路径再次覆盖时快照另存（带内容哈希后缀），保留历史 pre-image
    # 以支持多次写入的逆序回滚；首次快照路径保持不变。
    second_backup = Path(appended["backup"]["backup_path"])
    assert second_backup != backup_path
    assert second_backup.read_text(encoding="utf-8") == "a = 2\n"
    assert backup_path.read_text(encoding="utf-8") == "a = 1\n"


def test_snapshot_skips_node_modules_and_vcs_dirs(tmp_path):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    for rel in ("node_modules/pkg/a.js", ".git/config", ".venv/x.py", "__pycache__/a.pyc"):
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("old", encoding="utf-8")
        rec = backup_before_write(settings, ws, target)
        assert rec["attempted"] is False and rec.get("skipped") is True
        assert rec["reason"] == "skip_dir"
    assert not workspace_backup_root(settings, ws).exists()


def test_snapshot_large_file_records_hash_only(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    target = ws / "big.bin"
    payload = b"x" * (MAX_SNAPSHOT_BYTES + 10)
    target.write_bytes(payload)

    rec = backup_before_write(settings, ws, target)
    assert rec["attempted"] is False and rec["skipped"] is True
    assert rec["sha256"] == hashlib.sha256(payload).hexdigest()
    assert rec["size"] == len(payload)
    assert "上限" in rec["reason"]
    root = workspace_backup_root(settings, ws)
    assert not (root / "big.bin").exists()


def test_snapshot_quota_evicts_oldest_files(tmp_path):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    root = workspace_backup_root(settings, ws)
    old = root / "old.txt"
    new = root / "new.txt"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"o" * 50)
    new.write_bytes(b"n" * 50)
    (root / "manifest.jsonl").write_text("{}\n", encoding="utf-8")
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))

    _enforce_quota(root, max_total_bytes=60)

    assert not old.exists()
    assert new.exists()
    assert (root / "manifest.jsonl").exists()


def test_purge_workspace_backups_by_age_and_manifest(tmp_path):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    root = workspace_backup_root(settings, ws)
    old_backup = root / "old.md"
    new_backup = root / "new.md"
    old_backup.parent.mkdir(parents=True, exist_ok=True)
    old_backup.write_text("old", encoding="utf-8")
    new_backup.write_text("new", encoding="utf-8")
    now = datetime.now()
    old_ts = (now - timedelta(days=40)).timestamp()
    os.utime(old_backup, (old_ts, old_ts))
    manifest = root / "manifest.jsonl"
    manifest.write_text(
        "\n".join(
            [
                json.dumps({"rel_path": "old.md", "created_at": (now - timedelta(days=40)).astimezone().isoformat(timespec="seconds")}),
                json.dumps({"rel_path": "new.md", "created_at": now.astimezone().isoformat(timespec="seconds")}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    preview = purge_workspace_backups(settings, 30, now=now, dry_run=True)
    assert preview["files"] == 1 and old_backup.exists()

    result = purge_workspace_backups(settings, 30, now=now)
    assert result["files"] == 1
    assert not old_backup.exists() and new_backup.exists()
    kept = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines() if line]
    assert [row["rel_path"] for row in kept] == ["new.md"]


def test_delete_file_moves_to_agent_trash(tmp_path):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    target = ws / "victim.txt"
    target.write_text("data", encoding="utf-8")

    result = make_delete_file_tool(settings).invoke({"path": "victim.txt"})
    assert "error" not in result
    assert not target.exists()
    trash = Path(result["trash_path"])
    assert trash.is_file() and trash.read_text(encoding="utf-8") == "data"
    assert ws / ".agent_trash" in trash.parents


def test_apply_retention_cleans_audit_and_workspace_backups(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    audit_dir = audit_mod.audit_dir(settings)
    audit_dir.mkdir(parents=True, exist_ok=True)
    old_audit = audit_dir / "2020-01-01.jsonl"
    old_audit.write_text("{}\n", encoding="utf-8")

    ws = tmp_path / "ws"
    root = workspace_backup_root(settings, ws)
    backup = root / "old.md"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text("old", encoding="utf-8")
    old_ts = (datetime.now() - timedelta(days=40)).timestamp()
    os.utime(backup, (old_ts, old_ts))

    monkeypatch.setattr(
        maintenance,
        "effective_or",
        lambda s, key, fallback: 7 if key == "retention_traces_days" else fallback,
    )
    result = maintenance.apply_retention(settings, db=None)
    assert result["errors"] == []
    assert result["audit"]["files"] == 1
    assert result["workspace_backup"]["files"] == 1
    assert not old_audit.exists() and not backup.exists()

    # 0 天 = 不自动清理
    monkeypatch.setattr(
        maintenance,
        "effective_or",
        lambda s, key, fallback: 0 if key == "retention_traces_days" else fallback,
    )
    old_audit.write_text("{}\n", encoding="utf-8")
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text("old", encoding="utf-8")
    os.utime(backup, (old_ts, old_ts))
    result2 = maintenance.apply_retention(settings, db=None)
    assert result2["audit"]["days"] == 0 and result2["workspace_backup"]["days"] == 0
    assert old_audit.exists() and backup.exists()


# ---------------- tools 节点：审计字段与 hook 前置 ----------------


def test_tool_decision_audited_and_trace_fields_no_content_leak(tmp_path, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="acceptedits")
    _trust(_trust_cache, settings)
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "notes.md", "content": "TOPSECRET"})], settings
    )

    out = _tools_node(state, runtime)

    assert len(tools["write_file"].calls) == 1
    trace = out["tool_trace"][-1]
    assert trace["decision"] == "allow"
    assert trace["policy_source"] == "mode"
    assert trace["risk"] == "normal"
    lines = _audit_lines(settings)
    assert len(lines) == 1
    assert lines[0]["decision"] == "allow"
    assert lines[0]["policy_source"] == "mode"
    assert lines[0]["tool"] == "write_file"
    assert "TOPSECRET" not in json.dumps(lines[0], ensure_ascii=False)
    # 内部 _decision 不进入 ToolMessage
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert rows and "_decision" not in str(rows[0].content)
    # tool_start 载荷附决策摘要（不新增事件）
    starts = [e for e in _drain_events(bus) if e.get("event") == "tool_start"]
    assert starts and starts[0]["data"]["decision"] == "allow"
    assert starts[0]["data"]["policy_source"] == "mode"


def test_ask_approve_and_deny_audited(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="ask")
    _trust(_trust_cache, settings)
    seen: list[dict] = []

    def fake_interrupt(payload):
        seen.append(payload)
        if len(seen) == 1:
            raise _FakeInterrupt(payload)
        return {
            "stopped": False,
            "decisions": {
                "c1": {"approve": True},
                "c2": {"approve": False, "reason": "不要写"},
            },
        }

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)
    state, runtime, tools, bus = _make_env(
        [
            ("write_file", "c1", {"path": "a.md", "content": "x"}),
            ("write_file", "c2", {"path": "b.md", "content": "y"}),
        ],
        settings,
    )
    with pytest.raises(_FakeInterrupt):
        _tools_node(state, runtime)
    assert tools["write_file"].calls == []
    assert not _audit_lines(settings), "挂起阶段只收集决定，不产生审计写入"

    state2, runtime2, tools2, bus2 = _make_env(
        [
            ("write_file", "c1", {"path": "a.md", "content": "x"}),
            ("write_file", "c2", {"path": "b.md", "content": "y"}),
        ],
        settings,
    )
    out = _tools_node(state2, runtime2)
    assert [c["path"] for c in tools2["write_file"].calls] == ["a.md"]
    by_id = {e["call_id"]: e for e in _audit_lines(settings)}
    assert by_id["c1"]["decision"] == "allow"
    assert by_id["c1"]["policy_source"] == "user_approved"
    assert by_id["c2"]["decision"] == "deny"
    assert by_id["c2"]["reason"] == "不要写"
    traces = {t["summary"]: t for t in out["tool_trace"]}
    assert any(
        t.get("decision") == "allow" and t.get("policy_source") == "user_approved"
        for t in traces.values()
    )
    assert any(
        t.get("decision") == "deny" and t.get("decision_reason") == "不要写"
        for t in traces.values()
    )


def test_plan_only_block_audited(tmp_path, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="allow")
    _trust(_trust_cache, settings)
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "a.md", "content": "x"})], settings, plan_only=True
    )
    out = _tools_node(state, runtime)
    assert tools["write_file"].calls == []
    trace = out["tool_trace"][-1]
    assert trace["permission"] == "plan_only"
    assert trace["decision"] == "deny"
    assert trace["policy_source"] == "plan_only"
    lines = _audit_lines(settings)
    assert lines and lines[0]["decision"] == "deny"
    assert lines[0]["policy_source"] == "plan_only"


def test_pre_hook_deny_vetoes_before_interrupt(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="ask")
    _trust(_trust_cache, settings)
    hook_calls = _fake_hooks(
        monkeypatch,
        [{"name": "blocker", "decision": "deny", "reason": "blocked-by-hook", "additional_context": ""}],
    )
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": "a.md", "content": "x"})],
        settings,
        db=object(),
    )
    interrupted: list[dict] = []

    def fake_interrupt(payload):
        interrupted.append(payload)
        raise _FakeInterrupt(payload)

    monkeypatch.setattr(tools_mod, "interrupt", fake_interrupt)
    out = _tools_node(state, runtime)

    # 在提问前被 veto：不挂起、不进审批卡、不执行
    assert interrupted == []
    assert tools["write_file"].calls == []
    assert hook_calls and hook_calls[0][0] == "pre_tool_use"
    trace = out["tool_trace"][-1]
    assert trace["permission"] == "hook_denied"
    assert trace["decision"] == "deny"
    assert trace["policy_source"] == "hook"
    lines = _audit_lines(settings)
    assert lines and lines[0]["decision"] == "deny" and lines[0]["policy_source"] == "hook"
    events = _drain_events(bus)
    assert any(
        e.get("event") == "hook" and e.get("data", {}).get("decision") == "deny"
        for e in events
    )
    rows = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    assert rows and "_decision" not in str(rows[0].content)
    assert "hook" in str(rows[0].content)


def test_pre_hook_approve_does_not_bypass_hard_boundary(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="allow")
    _trust(_trust_cache, settings)
    hook_calls = _fake_hooks(
        monkeypatch,
        [{"name": "allowhook", "decision": "approve", "reason": "", "additional_context": ""}],
    )
    state, runtime, tools, bus = _make_env(
        [("write_file", "c1", {"path": ".env", "content": "A=1"})],
        settings,
        db=object(),
    )
    out = _tools_node(state, runtime)
    assert tools["write_file"].calls == []
    assert _pre_calls(hook_calls) == [], "硬边界拒绝的工具不运行 PreToolUse hook"
    trace = out["tool_trace"][-1]
    assert trace["permission"] == "hard_denied"
    assert trace["decision"] == "deny"
    assert trace["policy_source"] == "hard_boundary"
    assert trace["risk"] == "high"


def test_pre_hook_additional_context_and_cache_hit_still_runs_hook(
    tmp_path, monkeypatch, _trust_cache
):
    settings = _settings(tmp_path, tool_permission_mode="acceptedits")
    _trust(_trust_cache, settings)
    hook_calls = _fake_hooks(
        monkeypatch,
        [{"name": "ctx", "decision": "ignore", "reason": "", "additional_context": "记住项目规范"}],
    )
    runtime = {"conv_id": None}

    state1, rt1, tools1, bus1 = _make_env(
        [("read_file", "c1", {"path": "a.txt"})], settings, db=object(), runtime=runtime
    )
    out1 = _tools_node(state1, rt1)
    assert len(_pre_calls(hook_calls)) == 1
    sys_msgs = [m for m in out1["messages"] if isinstance(m, SystemMessage)]
    assert any("记住项目规范" in str(m.content) for m in sys_msgs)

    state2, rt2, tools2, bus2 = _make_env(
        [("read_file", "c2", {"path": "a.txt"})], settings, db=object(), runtime=runtime
    )
    out2 = _tools_node(state2, rt2)
    # 查询缓存命中仍运行 PreToolUse hook（不跳过）
    assert len(_pre_calls(hook_calls)) == 2
    rows2 = [m for m in out2["messages"] if isinstance(m, ToolMessage)]
    assert rows2 and "缓存命中" in str(rows2[0].content)
    assert out2["tool_trace"][-1]["decision"] == "allow"
    assert len(_audit_lines(settings)) == 2


def test_pre_hook_deny_on_cacheable_tool_bypasses_cache(tmp_path, monkeypatch, _trust_cache):
    settings = _settings(tmp_path, tool_permission_mode="acceptedits")
    _trust(_trust_cache, settings)
    runtime = {"conv_id": None}
    # 先无 hook 正常执行并写入查询缓存
    state1, rt1, tools1, bus1 = _make_env(
        [("read_file", "c1", {"path": "a.txt"})], settings, runtime=runtime
    )
    _tools_node(state1, rt1)
    assert len(tools1["read_file"].calls) == 1

    monkeypatch.setattr("app.hooks.load_hooks", lambda db: [{"name": "h", "command": "x", "events": ["pre_tool_use"]}])
    monkeypatch.setattr(
        "app.hooks.run_hooks_from",
        lambda hooks, event, tool_name, payload: []
        if event != "pre_tool_use"
        else [{"name": "h", "decision": "deny", "reason": "nope", "additional_context": ""}],
    )
    state2, rt2, tools2, bus2 = _make_env(
        [("read_file", "c2", {"path": "a.txt"})], settings, db=object(), runtime=runtime
    )
    out2 = _tools_node(state2, rt2)
    rows2 = [m for m in out2["messages"] if isinstance(m, ToolMessage)]
    assert rows2 and "hook" in str(rows2[0].content)
    assert out2["tool_trace"][-1]["permission"] == "hook_denied"
    assert len(tools2["read_file"].calls) == 0


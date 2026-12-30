"""2026-12-18 体验改进后端：只读权限档 / 归档与批量 / 每轮运行摘要 / 质量反馈 / 撤销白名单。

SQLite 内存库 + repo/API 直调，不依赖 MySQL/GPU/网络。
"""

from __future__ import annotations

import queue
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config as rc
from app.agent.nodes import tools as tools_mod
from app.agent.nodes.tools import _tools_node
from app.agent.state import EventBus
from app.api import conversations as conv_api
from app.api import settings as settings_api
from app.api.conversations import router as conv_router
from app.api.deps import get_agent_service
from app.db import get_db, models  # noqa: F401
from app.db import repository as repo
from app.db.database import Base
from app.permissions import (
    READONLY_SAFE_TOOLS,
    is_readonly_safe_tool,
    permission_summary,
)


def _db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


# ---------------- 只读权限档 ----------------


def test_readonly_safe_tool_classification():
    assert "read_file" in READONLY_SAFE_TOOLS
    for name in ("knowledge_base_search", "read_file", "list_dir", "grep_search", "skill_view", "memory_read"):
        assert is_readonly_safe_tool(name) is True, name
    for name in ("web_search", "write_file", "edit_file", "delete_file", "bash", "add_document", "write_skill", "mcp_fetch"):
        assert is_readonly_safe_tool(name) is False, name
    assert is_readonly_safe_tool("file_tool", {"operation": "read"}) is True
    assert is_readonly_safe_tool("file_tool", {"operation": "write"}) is False
    assert is_readonly_safe_tool("file_tool", {}) is False


def test_readonly_mode_accepted_by_spec_and_saver(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    monkeypatch.setattr(repo, "set_meta", lambda *args, **kwargs: None)
    assert "readonly" in rc._ENUM_KEYS["tool_permission_mode"]
    merged = rc.save_overrides(
        None, {"tool_permission_mode": "readonly"}, settings=None
    )
    assert merged["tool_permission_mode"] == "readonly"
    # 非法值被忽略，不会覆盖已保存的合法值
    merged2 = rc.save_overrides(
        None, {"tool_permission_mode": "yolo"}, settings=None
    )
    assert merged2["tool_permission_mode"] == "readonly"


def test_switch_permission_mode_accepts_readonly(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    monkeypatch.setattr(repo, "set_meta", lambda *args, **kwargs: None)
    res = settings_api.switch_tool_permission_mode({"mode": "readonly"}, db=object())
    assert res["tool_permission_mode"] == "readonly"


def test_permission_summary_counts(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    from app.permission import rules as permission_rules

    monkeypatch.setattr(permission_rules, "_cache", [])
    settings = SimpleNamespace(
        tool_permission_mode="ask",
        command_allowlist="git status, ls",
        sandbox_auto_allow=False,
        command_sandbox="subprocess",
    )
    summary = permission_summary(settings)
    # 旧值 ask 读取层映射为 manual；旧白名单按规则结构统计（git status 可迁移，ls 过宽跳过）
    assert summary["mode"] == "manual"
    assert summary["execution_env"] == "host"
    assert summary["allowlist_count"] == 2
    assert summary["legacy_allowlist_rules"] == 1
    assert summary["builtin_readonly_commands"] >= 30
    assert summary["readonly_safe_tools"] == len(READONLY_SAFE_TOOLS)
    assert summary["sandbox_auto_allow"] is False
    assert summary["bypass_host_warning"] is False
    # 沙箱免确认只在 docker 执行环境生效
    docker = SimpleNamespace(
        tool_permission_mode="ask",
        command_allowlist="",
        sandbox_auto_allow=True,
        command_sandbox="docker",
    )
    assert permission_summary(docker)["sandbox_auto_allow"] is True


class _FakeInterrupt(Exception):
    pass


class _RecordingTool:
    def __init__(self, name):
        self.name = name
        self.calls = []

    def invoke(self, args):
        self.calls.append(dict(args))
        return {"summary": "已执行"}


def _readonly_env(tool_calls, mode="readonly"):
    by_name = {}
    calls = []
    for name, call_id, args in tool_calls:
        by_name.setdefault(name, _RecordingTool(name))
        calls.append({"name": name, "id": call_id, "args": args})
    bus = EventBus(queue.Queue())
    state = {
        "runtime": {},
        "messages": [],
        "pending_tool_calls": calls,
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
    settings = SimpleNamespace(
        reasoning_summary_enabled=False,
        verify_auto_detect=False,
        verify_command="",
        tool_permission_mode=mode,
        permission_timeout=0,
        command_allowlist="ls, git status",
        agent_max_iterations=12,
        agent_max_failures=3,
        task_mode_detect=True,
        agent_task_max_failures=6,
        agent_task_max_iterations=50,
        agent_answer_lint=False,
        command_sandbox="subprocess",
        sandbox_auto_allow=False,
    )
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=settings),
        bus=bus,
        db=None,
        stop_event=None,
        tools=list(by_name.values()),
        title_holder=[],
        title_thread=None,
    )
    return state, SimpleNamespace(context=deps), by_name


def test_readonly_auto_approves_read_tools(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    state, runtime, tools = _readonly_env(
        [("read_file", "c1", {"path": "a.txt"})]
    )
    monkeypatch.setattr(
        tools_mod, "interrupt", lambda payload: (_ for _ in ()).throw(AssertionError("不应挂起"))
    )
    _tools_node(state, runtime)
    assert tools["read_file"].calls, "只读工具应自动执行"
    assert state.get("permission_denied") is None


@pytest.mark.parametrize(
    "name,args",
    [
        ("write_file", {"path": "a.txt", "content": "x"}),
        ("bash", {"command": "ls"}),
        ("add_document", {"filename": "a.md", "content": "x"}),
    ],
)
def test_readonly_hard_denies_write_exec_data_write(monkeypatch, name, args):
    """C2：readonly 下写/命令/外部副作用直接 deny（不进审批卡、不可批准）。"""
    monkeypatch.setattr(rc, "_overrides", {})
    state, runtime, tools = _readonly_env([(name, "c1", args)])
    monkeypatch.setattr(
        tools_mod,
        "interrupt",
        lambda payload: (_ for _ in ()).throw(AssertionError("readonly 不应挂起")),
    )
    out = _tools_node(state, runtime)
    assert tools[name].calls == []
    rows = [m for m in out["messages"] if getattr(m, "type", "") == "tool"]
    assert rows and "只读模式" in str(rows[0].content)
    assert out["tool_trace"][-1]["policy_source"] == "readonly_mode"


def test_readonly_allows_net_read_but_denies_interactive(monkeypatch):
    """readonly 放行 net_read（web_search/web_fetch）；写/命令/数据写入硬拒绝。"""
    monkeypatch.setattr(rc, "_overrides", {})
    state, runtime, tools = _readonly_env([("web_search", "c1", {"query": "news"})])
    monkeypatch.setattr(
        tools_mod,
        "interrupt",
        lambda payload: (_ for _ in ()).throw(AssertionError("readonly 不应挂起")),
    )
    out = _tools_node(state, runtime)
    assert len(tools["web_search"].calls) == 1
    assert out["tool_trace"][-1]["decision"] == "allow"


def test_readonly_denies_remembered_command_even_with_allow_rule(monkeypatch):
    """C2：readonly 是硬只读——即使显式 allow 规则也不放行写/命令。"""
    monkeypatch.setattr(rc, "_overrides", {})
    from app.permission import rules as permission_rules

    monkeypatch.setattr(permission_rules, "_cache", [])
    permission_rules.add_rule(
        None,
        effect="allow",
        matcher={"kind": "command", "program": "ls", "args_prefix": ["-la"]},
        scope="user",
    )
    try:
        state, runtime, tools = _readonly_env(
            [("bash", "c1", {"command": "ls -la"})]
        )
        out = _tools_node(state, runtime)
        assert tools["bash"].calls == []
        assert out["tool_trace"][-1]["decision"] == "deny"
        assert out["tool_trace"][-1]["policy_source"] == "readonly_mode"
    finally:
        permission_rules.reset_rules_cache()


# ---------------- 会话归档 / 批量 ----------------


def test_archive_repo_and_patch_api():
    db = _db()
    a = repo.create_conversation(db, title="A")
    b = repo.create_conversation(db, title="B")
    db.commit()
    assert {c["id"] for c in repo.list_conversations(db)} == {a.id, b.id}

    # archived=True 后从默认列表消失、归档列表可见
    repo.update_conversation(db, a.id, archived=True)
    active_ids = {c["id"] for c in repo.list_conversations(db)}
    archived = repo.list_conversations(db, archived=True)
    assert active_ids == {b.id}
    assert [c["id"] for c in archived] == [a.id]
    assert archived[0]["archived"] is True and archived[0]["archived_at"] is not None
    # 搜索默认不含归档会话
    assert repo.search_conversations(db, "A") == []
    assert {c["id"] for c in repo.search_conversations(db, "A", include_archived=True)} == {a.id}

    app = FastAPI()
    app.include_router(conv_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service] = lambda: object()
    client = TestClient(app)

    # 归档列表端点
    assert [c["id"] for c in client.get("/conversations?archived=1").json()] == [a.id]
    assert [c["id"] for c in client.get("/conversations").json()] == [b.id]
    # PATCH 恢复归档
    resp = client.patch(f"/conversations/{a.id}", json={"archived": False})
    assert resp.status_code == 200
    assert resp.json()["archived"] is False and resp.json()["archived_at"] is None
    assert {c["id"] for c in repo.list_conversations(db)} == {a.id, b.id}


def test_batch_archive_and_delete():
    db = _db()
    a = repo.create_conversation(db, title="批量1")
    b = repo.create_conversation(db, title="批量2")
    c = repo.create_conversation(db, title="批量3")
    db.commit()
    app = FastAPI()
    app.include_router(conv_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service] = lambda: object()
    client = TestClient(app)

    resp = client.post(
        "/conversations/batch",
        json={"ids": [a.id, b.id, 9999], "action": "archive"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["action"] == "archive"
    archived_ids = {c["id"] for c in repo.list_conversations(db, archived=True)}
    assert archived_ids == {a.id, b.id}
    assert any(not r["ok"] for r in body["results"] if r["id"] == 9999)

    resp = client.post(
        "/conversations/batch",
        json={"ids": [a.id], "action": "unarchive"},
    )
    assert resp.json()["ok"] is True
    assert {x["id"] for x in repo.list_conversations(db)} == {a.id, c.id}

    resp = client.post(
        "/conversations/batch",
        json={"ids": [b.id, c.id], "action": "delete"},
    )
    body = resp.json()
    assert body["deleted"] == [b.id, c.id]
    assert repo.get_conversation(db, b.id) is None
    assert repo.get_conversation(db, c.id) is None


def test_batch_delete_skips_active(monkeypatch):
    db = _db()
    conv = repo.create_conversation(db, title="运行中")
    db.commit()
    monkeypatch.setattr(conv_api, "is_conversation_active", lambda cid: cid == conv.id)
    res = conv_api.batch_conversations(
        conv_api.ConversationBatchIn(ids=[conv.id], action="delete"), db=db, agent=object()
    )
    assert res["skipped_active"] == [conv.id]
    assert repo.get_conversation(db, conv.id) is not None


# ---------------- 每轮运行摘要 / 消息反馈 ----------------


def test_messages_attach_run_summary_and_feedback():
    db = _db()
    conv = repo.create_conversation(db, title="用量")
    db.commit()
    repo.add_message(db, conv.id, "user", "问题")
    ans = repo.add_message(db, conv.id, "assistant", "回答")
    run = repo.create_agent_run(
        db,
        conversation_id=conv.id,
        question="问题",
        plan=[],
        tool_trace=[],
        answer_len=2,
        latency_ms=1200,
        status="ok",
        error=None,
        token_usage={
            "llm_calls": 2,
            "prompt_tokens": 500,
            "completion_tokens": 80,
            "cache_hit_tokens": 300,
            "cache_miss_tokens": 200,
            "model": "m1",
        },
        message_id=ans.id,
    )
    assert run.message_id == ans.id
    summary = repo.run_summaries_by_message(db, [ans.id])[ans.id]
    assert summary["latency_ms"] == 1200 and summary["token_usage"]["llm_calls"] == 2

    repo.save_message_feedback(
        db, conversation_id=conv.id, message_id=ans.id, rating=1, reason="准确", run_id=run.id
    )
    app = FastAPI()
    app.include_router(conv_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service] = lambda: object()
    client = TestClient(app)

    msgs = client.get(f"/conversations/{conv.id}/messages").json()
    last = msgs[-1]
    assert last["run"]["id"] == run.id
    assert last["run"]["latency_ms"] == 1200
    assert last["feedback"]["rating"] == 1 and last["feedback"]["reason"] == "准确"

    # 更新为 👎（可带原因），再撤销（rating=0）
    resp = client.put(f"/messages/{ans.id}/feedback", json={"rating": -1, "reason": "答非所问"})
    assert resp.status_code == 200
    assert resp.json()["feedback"]["rating"] == -1
    resp = client.put(f"/messages/{ans.id}/feedback", json={"rating": 0})
    assert resp.status_code == 200 and resp.json()["feedback"] is None
    assert repo.get_message_feedback(db, ans.id) is None


def test_feedback_rejects_non_assistant_and_missing():
    db = _db()
    conv = repo.create_conversation(db, title="反馈")
    user_msg = repo.add_message(db, conv.id, "user", "问")
    app = FastAPI()
    app.include_router(conv_router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service] = lambda: object()
    client = TestClient(app)
    assert client.put(f"/messages/{user_msg.id}/feedback", json={"rating": 1}).status_code == 400
    assert client.put("/messages/99999/feedback", json={"rating": 1}).status_code == 404
    assert client.put(f"/messages/{user_msg.id}/feedback", json={"rating": 5}).status_code == 422


# ---------------- 撤销永久白名单 ----------------


def test_remove_command_allowlist(monkeypatch):
    import json

    db = _db()
    repo.set_meta(db, "runtime_overrides", json.dumps({"command_allowlist": "git status, pytest"}))
    monkeypatch.setattr(rc, "_overrides", {})
    res = settings_api.remove_command_allowlist({"command": "pytest"}, db=db)
    assert res["removed"] is True
    assert res["command_allowlist"] == "git status"
    assert "pytest" not in {
        p.strip() for p in rc.get_overrides()["command_allowlist"].split(",")
    }
    # 再删不存在的条目不报错
    res2 = settings_api.remove_command_allowlist({"command": "pytest"}, db=db)
    assert res2["removed"] is False
    with pytest.raises(HTTPException) as exc:
        settings_api.remove_command_allowlist({"command": "  "}, db=db)
    assert exc.value.status_code == 422


# ---------------- 工作区文件接口（撤销改动 / @ 工作区文件） ----------------


def test_workspace_file_read_write_delete_list(tmp_path, monkeypatch):
    from app.api import workspace as ws_api
    from app.permission.paths import canonical_path

    root = tmp_path / "ws"
    root.mkdir()
    # C3：/api/workspace/* 只接受已登记（当前/已信任）的工作区
    monkeypatch.setattr(ws_api, "_registered_workspace_keys", lambda: {canonical_path(root)})
    (root / "a.txt").write_text("hello", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("skip", encoding="utf-8")
    (root / ".hidden").write_text("skip", encoding="utf-8")
    sub = root / "src"
    sub.mkdir()
    (sub / "b.py").write_text("print(1)", encoding="utf-8")

    listed = ws_api.list_workspace_files(request=None, workspace=str(root), limit=50)
    paths = [f["path"] for f in listed["files"]]
    assert "a.txt" in paths and "src/b.py" in paths
    assert "node_modules/x.js" not in paths and ".hidden" not in paths

    read = ws_api.read_workspace_file(
        request=None, workspace=str(root), path="a.txt"
    )
    assert read["exists"] is True and read["content"] == "hello"

    written = ws_api.write_workspace_file(
        ws_api.WorkspaceFileWrite(workspace=str(root), path="a.txt", content="changed"),
        request=None,
    )
    assert written["ok"] is True
    assert (root / "a.txt").read_text(encoding="utf-8") == "changed"

    # 新建文件后删除（撤销「新建」）
    ws_api.write_workspace_file(
        ws_api.WorkspaceFileWrite(workspace=str(root), path="notes/new.md", content="n"),
        request=None,
    )
    assert (root / "notes" / "new.md").exists()
    removed = ws_api.delete_workspace_file(
        ws_api.WorkspaceFileDelete(workspace=str(root), path="notes/new.md"),
        request=None,
    )
    assert removed["removed"] is True and not (root / "notes" / "new.md").exists()

    # 不存在文件读取返回 exists=False
    missing = ws_api.read_workspace_file(
        request=None, workspace=str(root), path="nope.txt"
    )
    assert missing["exists"] is False

    # 路径穿越 / 工作区外路径拒绝
    with pytest.raises(HTTPException) as exc:
        ws_api.read_workspace_file(
            request=None, workspace=str(root), path="../outside.txt"
        )
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        ws_api.write_workspace_file(
            ws_api.WorkspaceFileWrite(
                workspace=str(root), path=str(tmp_path / "elsewhere.txt"), content="x"
            ),
            request=None,
        )
    assert exc.value.status_code == 400
    # 空/不存在的工作区
    with pytest.raises(HTTPException) as exc:
        ws_api.list_workspace_files(request=None, workspace="", limit=10)
    assert exc.value.status_code == 400

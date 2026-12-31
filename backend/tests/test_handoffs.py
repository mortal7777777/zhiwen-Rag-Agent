"""会话交接 v1：仓储 / 限额 / 无深度限制 / recap 截断 / 工具 start·collect。

设计定稿：docs/SESSION_HANDOFF_PLAN.md（每父活跃 ≤3、每根活跃 ≤8、不设深度上限）。
工具测试用 fake service 记录 `start_run` 参数，不真的跑图。
"""

from __future__ import annotations

import threading
import types

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.agent import agent_types
from app.agent.nodes.prepare import _handoff_status_lines
from app.agent.tools import handoff as handoff_module
from app.agent.tools.handoff import HANDOFF_COLLECT_CHARS, make_handoff_tool
from app.db import models  # noqa: F401 - 注册全部表
from app.db import repository as repo
from app.db.database import Base


@pytest.fixture(autouse=True)
def _no_db_overrides(monkeypatch):
    """隔离全局运行时覆盖（设置页写 DB 的键），保证限额/开关读默认值。"""
    monkeypatch.setattr(runtime_config, "_overrides", {})


def _factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _session(factory=None):
    return (factory or _factory())()


class _FakeThread:
    def join(self, timeout=None):
        return None


class _FakeService:
    """记录 start_run 参数；返回立即结束的假线程（hold 可用于模拟长跑）。"""

    def __init__(self, settings=None, error: Exception | None = None, hold=None):
        self.settings = settings
        self.error = error
        self.hold = hold
        self.calls: list[dict] = []
        self.called = threading.Event()

    def start_run(self, **kwargs):
        self.calls.append(kwargs)
        self.called.set()
        if self.error is not None:
            raise self.error
        if self.hold is not None:
            self.hold.wait(5)
        return _FakeThread()


# ---------------- 仓储：创建 / 计数 / 上溯 ----------------


def test_create_handoff_child_inherits_parent_context():
    db = _session()
    parent = repo.create_conversation(db, title="父会话", template_id=9)
    parent.project_dir = "D:/work"
    parent.prompt_bundle = '{"template_version_no": 3}'
    parent.prompt_bundle_hash = "hash-x"
    db.commit()

    child = repo.create_handoff_child(db, parent, "写评测脚本", "目标/约束/产出/验收" * 3)

    assert child.parent_conversation_id == parent.id
    assert child.handoff_kind == "task"
    assert child.handoff_status == "queued"
    assert child.handoff_depth == 1
    assert child.handoff_brief.startswith("目标")
    # 继承模板/工作区/提示词锁（子会话与父会话同一套提示词）
    assert child.template_id == 9
    assert child.project_dir == "D:/work"
    assert child.prompt_bundle == parent.prompt_bundle
    assert child.prompt_bundle_hash == "hash-x"
    # 不复制消息
    assert repo.list_messages_with_id(db, child.id) == []


def test_attach_handoff_marks_forked_conversation_as_task():
    db = _session()
    parent = repo.create_conversation(db, title="父会话")
    msg = repo.add_message(db, parent.id, "user", "历史问题")
    forked = repo.fork_conversation(db, parent.id, msg.id)["conversation"]
    assert forked.handoff_kind == "fork"

    child = repo.attach_handoff_to_conversation(
        db, forked.id, parent, "带着历史去执行" * 3
    )
    assert child is not None
    assert child.handoff_kind == "task"
    assert child.handoff_status == "queued"
    assert child.parent_conversation_id == parent.id
    # carry_history 路径历史仍在
    assert [r["content"] for r in repo.list_messages_with_id(db, child.id)] == [
        "历史问题"
    ]


def test_active_counts_and_root_traversal():
    db = _session()
    root = repo.create_conversation(db, title="根")
    c1 = repo.create_handoff_child(db, root, "子1", "brief" * 5)
    c2 = repo.create_handoff_child(db, root, "子2", "brief" * 5)
    g1 = repo.create_handoff_child(db, c1, "孙1", "brief" * 5)

    assert repo.count_active_children(db, root.id) == 2
    assert repo.root_conversation_id(db, g1.id) == root.id
    assert repo.count_active_in_root(db, root.id) == 3

    # 终态不计数；fork（非 task）不计数
    repo.set_handoff_status(db, c2.id, "done")
    assert repo.count_active_children(db, root.id) == 1
    assert repo.count_active_in_root(db, root.id) == 2
    fork_src = repo.add_message(db, root.id, "user", "q")
    forked = repo.fork_conversation(db, root.id, fork_src.id)["conversation"]
    assert forked.handoff_kind == "fork"
    assert repo.count_active_in_root(db, root.id) == 2


def test_no_depth_limit_chain_of_five():
    """不设深度上限：第 5 层仍能创建（递归交接是允许的）。"""
    db = _session()
    root = repo.create_conversation(db, title="root")
    current = root
    for level in range(1, 6):
        current = repo.create_handoff_child(
            db, current, f"第{level}层", "brief" * 5
        )
        assert current.handoff_depth == level
    assert repo.root_conversation_id(db, current.id) == root.id
    assert repo.count_active_in_root(db, root.id) == 5


def test_status_transitions_and_recap_truncation():
    db = _session()
    parent = repo.create_conversation(db, title="父")
    child = repo.create_handoff_child(db, parent, "子", "brief" * 5)

    assert repo.set_handoff_status(db, child.id, "running") is True
    db.refresh(child)
    assert child.handoff_status == "running"
    assert child.handoff_completed_at is None

    long_recap = "长" * 5000
    repo.set_handoff_status(db, child.id, "done", recap=long_recap, run_id=42)
    db.refresh(child)
    assert child.handoff_status == "done"
    assert len(child.handoff_recap) == repo.HANDOFF_RECAP_LIMIT == 4000
    assert child.handoff_run_id == 42
    assert child.handoff_completed_at is not None
    assert child.handoff_collected_at is None

    assert repo.mark_handoff_collected(db, child.id) is True
    db.refresh(child)
    assert child.handoff_collected_at is not None

    # 非交接会话：状态 helper 一律返回 False（不误伤普通会话）
    normal = repo.create_conversation(db, title="普通")
    assert repo.set_handoff_status(db, normal.id, "done") is False
    assert repo.mark_handoff_collected(db, normal.id) is False
    assert repo.get_handoff_child(db, normal.id) is None


def test_latest_message_id():
    db = _session()
    conv = repo.create_conversation(db, title="会话")
    assert repo.latest_message_id(db, conv.id) is None
    repo.add_message(db, conv.id, "user", "一")
    last = repo.add_message(db, conv.id, "assistant", "二")
    assert repo.latest_message_id(db, conv.id) == last.id


# ---------------- 工具：start 限额 / 开关 / 创建 ----------------


def _patch_tool_io(monkeypatch, factory, spawned):
    """工具内部：短会话指向测试库；后台 run 只记录、不真的跑图。"""
    monkeypatch.setattr(handoff_module, "_open_session", lambda: factory())
    monkeypatch.setattr(
        handoff_module,
        "_spawn_child_run",
        lambda svc, child_id, brief: spawned.append((child_id, brief)),
    )


def test_tool_start_creates_fresh_child_and_spawns(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父会话")
    parent_id = parent.id
    db.close()

    spawned: list[tuple[int, str]] = []
    tool = make_handoff_tool(_FakeService(), conv_id=parent_id)
    monkeypatch.setattr(handoff_module, "_open_session", lambda: factory())
    monkeypatch.setattr(
        handoff_module,
        "_spawn_child_run",
        lambda svc, child_id, brief: spawned.append((child_id, brief)),
    )

    result = tool.invoke(
        {
            "action": "start",
            "title": "写评测脚本",
            "brief": "目标：产出评测脚本；约束：只用标准库；产出：scripts/eval/x.py；验收：能跑通。",
        }
    )
    assert result["status"] == "running"
    child_id = result["child_conversation_id"]
    check = factory()
    child = repo.get_conversation(check, child_id)
    assert child.handoff_kind == "task"
    assert child.parent_conversation_id == parent_id
    assert "目标：产出评测脚本" in child.handoff_brief
    assert spawned and spawned[0][0] == child_id
    assert spawned[0][1].startswith("目标")


def test_tool_start_rejects_when_disabled(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    db.close()

    svc = _FakeService(settings=types.SimpleNamespace(handoff_enabled=False))
    tool = make_handoff_tool(svc, conv_id=parent.id)
    monkeypatch.setattr(handoff_module, "_open_session", lambda: factory())
    monkeypatch.setattr(handoff_module, "_spawn_child_run", lambda *a: None)

    result = tool.invoke({"action": "start", "title": "t", "brief": "brief " * 5})
    assert result["error"] == "disabled"
    assert not svc.calls


def test_tool_start_rejects_over_parent_limit(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    parent_id = parent.id
    for i in range(3):
        child = repo.create_handoff_child(db, parent, f"子{i}", "brief" * 5)
        repo.set_handoff_status(db, child.id, "running")
    db.close()

    spawned: list = []
    tool = make_handoff_tool(_FakeService(), conv_id=parent_id)
    _patch_tool_io(monkeypatch, factory, spawned)

    result = tool.invoke({"action": "start", "title": "t", "brief": "brief " * 5})
    assert result["error"] == "too_many_children"
    assert not spawned


def test_tool_start_rejects_over_root_limit(monkeypatch):
    """每根活跃 ≤8：跨层统计（3 个直接子 + 孙辈），第 9 个被拒。"""
    factory = _factory()
    db = factory()
    root = repo.create_conversation(db, title="根")
    direct = [repo.create_handoff_child(db, root, f"子{i}", "brief" * 5) for i in range(3)]
    direct_ids = [conv.id for conv in direct]
    for conv_id in direct_ids:
        repo.set_handoff_status(db, conv_id, "running")
    for idx, parent_id in enumerate(direct_ids[:2]):
        for i in range(3 if idx == 0 else 2):
            grand = repo.create_handoff_child(
                db, repo.get_conversation(db, parent_id), f"孙{i}", "brief" * 5
            )
            repo.set_handoff_status(db, grand.id, "running")
    assert repo.count_active_in_root(db, root.id) == 8
    target_id = direct_ids[2]  # 它自己没有子会话，但根上已满
    db.close()

    spawned: list = []
    tool = make_handoff_tool(_FakeService(), conv_id=target_id)
    _patch_tool_io(monkeypatch, factory, spawned)

    result = tool.invoke({"action": "start", "title": "t", "brief": "brief " * 5})
    assert result["error"] == "too_many_in_root"
    assert not spawned


def test_tool_start_requires_self_contained_brief(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    db.close()
    tool = make_handoff_tool(_FakeService(), conv_id=parent.id)
    monkeypatch.setattr(handoff_module, "_open_session", lambda: factory())
    monkeypatch.setattr(handoff_module, "_spawn_child_run", lambda *a: None)

    short = tool.invoke({"action": "start", "title": "t", "brief": "太短"})
    assert short["error"] == "brief_too_short"
    bad = tool.invoke({"action": "explode"})
    assert bad["error"] == "bad_action"


def test_tool_start_carry_history_copies_forked_messages(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    parent_id = parent.id
    repo.add_message(db, parent.id, "user", "前面的讨论")
    repo.add_message(db, parent.id, "assistant", "前面的答复")
    db.close()

    spawned: list = []
    tool = make_handoff_tool(_FakeService(), conv_id=parent_id)
    _patch_tool_io(monkeypatch, factory, spawned)

    result = tool.invoke(
        {
            "action": "start",
            "title": "带历史任务",
            "brief": "目标：在已有讨论基础上继续；约束：不改旧文件；产出：结论；验收：无回归。",
            "carry_history": True,
        }
    )
    assert result["status"] == "running"
    child = repo.get_conversation(factory(), result["child_conversation_id"])
    assert child.handoff_kind == "task"
    assert child.title == "带历史任务"
    assert [r["content"] for r in repo.list_messages_with_id(factory(), child.id)] == [
        "前面的讨论",
        "前面的答复",
    ]


# ---------------- 工具：status / collect ----------------


def _child_with_recap(factory, parent, recap: str, status="done"):
    db = factory()
    child = repo.create_handoff_child(db, parent, "子任务", "brief" * 5)
    repo.set_handoff_status(db, child.id, status, recap=recap, run_id=7)
    return child.id


def test_tool_status_lists_children(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    db.close()
    running_id = _child_with_recap(factory, parent, "", status="running")
    done_id = _child_with_recap(factory, parent, "结论")

    tool = make_handoff_tool(_FakeService(), conv_id=parent.id)
    monkeypatch.setattr(handoff_module, "_open_session", lambda: factory())

    result = tool.invoke({"action": "status"})
    by_id = {c["child_conversation_id"]: c for c in result["children"]}
    assert by_id[running_id]["status"] == "running"
    assert by_id[done_id]["status"] == "done"
    assert by_id[done_id]["collected"] is False


def test_tool_collect_truncates_recap_and_marks_collected(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    db.close()
    long_recap = "结" * 4000
    child_id = _child_with_recap(factory, parent, long_recap)

    tool = make_handoff_tool(_FakeService(), conv_id=parent.id)
    monkeypatch.setattr(handoff_module, "_open_session", lambda: factory())

    result = tool.invoke({"action": "collect"})
    assert len(result["handoffs"]) == 1
    item = result["handoffs"][0]
    assert item["child_conversation_id"] == child_id
    assert item["status"] == "done"
    assert len(item["recap"]) <= HANDOFF_COLLECT_CHARS + 20
    assert item["recap"].endswith("…（已截断，完整内容见该子会话）")

    check = factory()
    row = repo.get_conversation(check, child_id)
    assert row.handoff_collected_at is not None
    # 已收取的不会再出现在默认 collect 里
    assert tool.invoke({"action": "collect"})["handoffs"] == []


def test_tool_collect_reports_failed_child_and_marks_collected(monkeypatch):
    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    db.close()
    child_id = _child_with_recap(factory, parent, "", status="failed")

    tool = make_handoff_tool(_FakeService(), conv_id=parent.id)
    monkeypatch.setattr(handoff_module, "_open_session", lambda: factory())

    result = tool.invoke({"action": "collect", "child_conversation_id": child_id})
    assert result["handoffs"][0]["status"] == "failed"
    assert result["handoffs"][0]["recap"] == ""
    assert repo.get_conversation(factory(), child_id).handoff_collected_at is not None

    missing = tool.invoke({"action": "collect", "child_conversation_id": 999999})
    assert missing["error"] == "not_found"


# ---------------- 后台 run：fake service 记录 start_run ----------------


def test_spawn_child_run_starts_run_with_child_and_brief(monkeypatch):
    recorded: list[tuple] = []
    monkeypatch.setattr(
        "app.handoffs.mark_handoff_status",
        lambda cid, status, **kw: recorded.append((cid, status, kw)),
    )
    monkeypatch.setattr(handoff_module, "_mark_failed_if_active", lambda *a: None)

    svc = _FakeService()
    handoff_module._spawn_child_run(svc, 77, "brief 内容")
    assert svc.called.wait(3), "后台线程未在时限内启动 start_run"
    assert svc.calls[0]["conversation_id"] == 77
    assert svc.calls[0]["question"] == "brief 内容"
    assert svc.calls[0]["db"] is None  # 后台线程自建 SessionLocal，不复用请求会话
    assert callable(svc.calls[0]["event_sink"])
    assert recorded[0][:2] == (77, "running")


def test_spawn_child_run_guards_conversation_while_running(monkeypatch):
    """后台 run 期间登记为无人值守运行：API 闸门据此拒绝往子会话发新消息。"""
    from app.agent.service.run import is_auto_running

    monkeypatch.setattr("app.handoffs.mark_handoff_status", lambda *a, **k: True)
    monkeypatch.setattr(handoff_module, "_mark_failed_if_active", lambda *a: None)

    hold = threading.Event()
    svc = _FakeService(hold=hold)
    handoff_module._spawn_child_run(svc, 99, "brief")
    assert svc.called.wait(3)
    assert is_auto_running(99) is True
    hold.set()
    for _ in range(200):
        if not is_auto_running(99):
            break
        threading.Event().wait(0.01)
    assert is_auto_running(99) is False


def test_spawn_child_run_marks_failed_on_start_error(monkeypatch):
    recorded: list[tuple] = []

    def _mark(cid, status, **kw):
        recorded.append((cid, status, kw))
        return True

    monkeypatch.setattr("app.handoffs.mark_handoff_status", _mark)
    monkeypatch.setattr(handoff_module, "_mark_failed_if_active", lambda *a: None)

    svc = _FakeService(error=RuntimeError("boom"))
    handoff_module._spawn_child_run(svc, 88, "brief")
    assert svc.called.wait(3)
    # 等待后台线程把 failed 写下去
    for _ in range(100):
        if any(item[:2] == (88, "failed") for item in recorded):
            break
        threading.Event().wait(0.02)
    assert (88, "running") in [item[:2] for item in recorded]
    assert (88, "failed") in [item[:2] for item in recorded]
    # 失败路径也必须解除无人值守运行登记（否则会话永远被闸门挡住）
    from app.agent.service.run import is_auto_running

    for _ in range(200):
        if not is_auto_running(88):
            break
        threading.Event().wait(0.01)
    assert is_auto_running(88) is False


# ---------------- 状态回写（handoffs.mark_handoff_status） ----------------


def test_mark_handoff_status_uses_independent_session(monkeypatch):
    from app.db import database
    from app.handoffs import mark_handoff_status

    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    child = repo.create_handoff_child(db, parent, "子", "brief" * 5)
    child_id = child.id
    normal = repo.create_conversation(db, title="普通")
    normal_id = normal.id
    db.close()

    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "db_ready", True)

    assert mark_handoff_status(child_id, "done", recap="简短结论", run_id=5) is True
    row = repo.get_conversation(factory(), child_id)
    assert row.handoff_status == "done"
    assert row.handoff_recap == "简短结论"
    assert row.handoff_run_id == 5
    # 普通会话是空操作
    assert mark_handoff_status(normal_id, "done") is False
    assert mark_handoff_status(None, "done") is False


def test_handoff_status_write_uses_request_session(tmp_path):
    """回归（2026-12-31）：finalize 用请求级会话写交接状态。

    SQLite 单写者：请求会话此时常持有未提交写事务（学习闭环 flush-only），
    旧实现另开 SessionLocal 写会等满 busy_timeout 后 database is locked，
    交接被兜底误标 failed。同会话写（repo.set_handoff_status 自带 commit）
    既不受锁等待影响，也把待提交写入一并落盘。
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    db_file = tmp_path / "handoff_lock.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 0.05},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    try:
        parent = repo.create_conversation(db, title="父")
        child = repo.create_handoff_child(db, parent, "子", "brief" * 5)
        child_id = child.id
        # 模拟 finalize 中请求会话持有未提交写入（如 learning_on_finalize 的 flush）
        db.add(models.AppMeta(key="pending_marker", value="1"))
        db.flush()

        assert (
            repo.set_handoff_status(
                db, child_id, "done", recap="真实结论", run_id=7
            )
            is True
        )

        other = factory()
        try:
            row = repo.get_conversation(other, child_id)
            assert row.handoff_status == "done"
            assert row.handoff_recap == "真实结论"
            assert row.handoff_run_id == 7
            assert row.handoff_completed_at is not None
            assert repo.get_meta(other, "pending_marker") == "1"
        finally:
            other.close()
    finally:
        db.close()
        engine.dispose()


# ---------------- D 块行渲染 ----------------


def test_handoff_status_lines_filter_and_cap():
    rows = [
        {"conversation_id": 1, "title": "进行中", "status": "running", "collected_at": None},
        {"conversation_id": 2, "title": "等审批", "status": "waiting_approval", "collected_at": None},
        {"conversation_id": 3, "title": "完成未收", "status": "done", "collected_at": None},
        {"conversation_id": 4, "title": "完成已收", "status": "done", "collected_at": object()},
    ]
    lines = _handoff_status_lines(rows)
    assert lines == [
        "- #1 进行中（running）",
        "- #2 等审批（waiting_approval）",
        "- #3 完成未收（done）",
    ]
    # 上限 8 行：再多也只取前 8
    many = [
        {"conversation_id": i, "title": f"t{i}", "status": "running", "collected_at": None}
        for i in range(20)
    ]
    assert len(_handoff_status_lines(many)) == 8


# ---------------- 工具面注册 ----------------


def test_conversations_api_exposes_handoff_fields():
    """ConversationOut 必须带交接字段：response_model 会静默丢弃未声明字段，
    漏一个前端会话列表就拿不到「交接自 #N」的数据。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.conversations import router
    from app.api.deps import get_agent_service
    from app.db import get_db

    factory = _factory()
    db = factory()
    parent = repo.create_conversation(db, title="父")
    child = repo.create_handoff_child(db, parent, "子任务", "brief" * 5)
    child_id, parent_id = child.id, parent.id

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service] = lambda: object()
    client = TestClient(app)

    rows = client.get("/conversations").json()
    row = next(r for r in rows if r["id"] == child_id)
    assert row["handoff_kind"] == "task"
    assert row["handoff_status"] == "queued"
    assert row["parent_conversation_id"] == parent_id
    assert row["handoff_depth"] == 1
    parent_row = next(r for r in rows if r["id"] == parent_id)
    assert parent_row["handoff_kind"] is None


def test_handoff_tool_registered_only_with_conversation(monkeypatch):
    from app import runtime_config as rc
    from app.agent.langgraph_agent import LangGraphAgentService
    from app.config import Settings

    class _FakeRag:
        def __init__(self, settings):
            self.settings = settings

        def acquire_gpu(self):
            return None

        def release_gpu(self):
            return None

        def retrieve(self, question, history=None):
            return []

    monkeypatch.setattr(rc, "_overrides", {})
    monkeypatch.setattr("app.skills.scan_skills", lambda *a, **k: [])
    monkeypatch.setattr("app.user_tool_loader.load_user_tools", lambda: [])
    settings = Settings()
    svc = LangGraphAgentService(settings, _FakeRag(settings))
    factory = _factory()

    no_conv_tools = svc.build_tool_list(
        factory(),
        use_web_search=True,
        use_knowledge_base=True,
        conv_id=None,
        project_dir=None,
        command_sandbox=None,
    )
    assert "handoff_task" not in {t.name for t in no_conv_tools}

    conv_tools = svc.build_tool_list(
        factory(),
        use_web_search=True,
        use_knowledge_base=True,
        conv_id=1,
        project_dir=None,
        command_sandbox=None,
    )
    assert "handoff_task" in {t.name for t in conv_tools}
    # 真实会话工具面（核心 + todo + 后台三件套 + 交接）仍在会话内预算 9,500 内
    # （2026-12-11：无条件注册 memory_read 后由 9,000 上调 500）
    from app.agent.utils import _tools_prefix_size

    assert _tools_prefix_size(conv_tools) <= 11000  # V2 新工具基线（save_memory + memory_read 扩参）
    # 子代理工具集不含交接（并行分支不能挂起，也不能再派生子会话）
    assert "handoff_task" not in agent_types.ALL_SUBAGENT_TOOLS

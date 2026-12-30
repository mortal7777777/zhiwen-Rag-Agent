"""会话级进程管理：登记/输出/幂等终态/对账/通知渲染/后台任务落表/D 块注入。"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import SystemMessage
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import session_processes as svc
from app.api import session_processes as api_module
from app.api.session_processes import router
from app.agent.nodes import finalize as finalize_module
from app.agent.nodes import prepare as prepare_module
from app.agent.utils import _DBLOCK_PREFIXES
from app.db import database
from app.db import get_db
from app.db import models  # noqa: F401 - 注册全部表
from app.db import repository as repo
from app.db.database import Base
from app.prompt_safety import UNTRUSTED_NOTE
from app.tools_extra import _BG_JOBS
from app.tools_extra.bg_jobs import _bg_kill, _bg_read, _bg_start
from _node_rt import runtime_from_state


def _setup_db(monkeypatch, tmp_path=None):
    if tmp_path is not None:
        # 文件库（每连接独立）：后台任务用例有 watcher/终止线程并发落表，
        # 不能共用 StaticPool 的单个 SQLite 连接（会触发 InterfaceError/StaleDataError 假失败）
        engine = create_engine(
            f"sqlite:///{(tmp_path / 'session_processes.sqlite').as_posix()}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
    else:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(database, "db_ready", True)
    monkeypatch.setattr(database, "SessionLocal", factory)
    return factory


def _make_client(factory, tmp_path, monkeypatch):
    monkeypatch.setattr(
        api_module, "get_settings", lambda: SimpleNamespace(meta_dir=str(tmp_path))
    )
    app = FastAPI()
    app.include_router(router, prefix="/api")

    def _override():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override
    return TestClient(app)


def _conversation(factory, title="测试会话"):
    db = factory()
    try:
        conv = repo.create_conversation(db, title=title)
        db.commit()
        return conv.id
    finally:
        db.close()


def test_process_id_registry_api_lifecycle(tmp_path, monkeypatch):
    factory = _setup_db(monkeypatch)
    conv_id = _conversation(factory)
    client = _make_client(factory, tmp_path, monkeypatch)

    resp = client.post(
        "/api/session-processes",
        json={
            "id": "lt_test001",
            "conv_id": conv_id,
            "origin": "manual",
            "command": "echo hello",
            "cwd": str(tmp_path),
            "pid": 1234,
            "tab_id": "tab_1",
            "owner_instance": "inst-a",
        },
    )
    assert resp.status_code == 200, resp.text
    item = resp.json()
    assert item["status"] == "running"
    assert item["kind"] == "terminal"
    log_path = tmp_path / "session_processes" / str(conv_id) / "lt_test001.log"
    assert log_path.is_file()

    out = client.post(
        "/api/session-processes/lt_test001/output", json={"chunk": "hello\nworld\n"}
    )
    assert out.status_code == 200
    assert out.json()["output_bytes"] == 12
    assert "hello" in log_path.read_text(encoding="utf-8")

    too_big = client.post(
        "/api/session-processes/lt_test001/output", json={"chunk": "x" * 33000}
    )
    assert too_big.status_code == 413

    # 手动终端失败：不进待通知队列（界面按钮触发），但仍记录终态
    fin = client.post(
        "/api/session-processes/lt_test001/finish",
        json={"status": "failed", "exit_code": 2, "reason": "nonzero_exit"},
    )
    assert fin.status_code == 200
    assert fin.json()["applied"] is True
    assert fin.json()["item"]["notify_status"] == "none"

    # 幂等：已有终态不被后续 finish 覆盖
    again = client.post(
        "/api/session-processes/lt_test001/finish",
        json={"status": "exited", "exit_code": 0},
    )
    assert again.json()["applied"] is False
    assert again.json()["item"]["status"] == "failed"
    assert again.json()["item"]["exit_code"] == 2


def test_interrupted_notice_pending_and_dismiss(tmp_path, monkeypatch):
    factory = _setup_db(monkeypatch)
    conv_id = _conversation(factory)
    client = _make_client(factory, tmp_path, monkeypatch)

    assert (
        client.post(
            "/api/session-processes",
            json={
                "id": "lt_int001",
                "conv_id": conv_id,
                "origin": "manual",
                "command": "npm run dev",
                "cwd": str(tmp_path),
                "owner_instance": "inst-a",
            },
        ).status_code
        == 200
    )
    client.post(
        "/api/session-processes/lt_int001/output",
        json={"chunk": "Vite ready in 1.2s\n"},
    )
    fin = client.post(
        "/api/session-processes/lt_int001/finish",
        json={"status": "interrupted", "reason": "app_quit", "duration_ms": 500},
    )
    assert fin.json()["item"]["notify_status"] == "pending"

    pending = client.get(
        f"/api/session-processes?conv_id={conv_id}&pending=1"
    ).json()
    assert pending["total"] == 1
    item = pending["items"][0]
    assert item["id"] == "lt_int001"
    assert "Vite ready" in item["output_tail"]
    assert item["meta"]["duration_ms"] == 500

    dismissed = client.post("/api/session-processes/lt_int001/dismiss")
    assert dismissed.status_code == 200
    assert dismissed.json()["item"]["notify_status"] == "dismissed"
    assert (
        client.get(f"/api/session-processes?conv_id={conv_id}&pending=1").json()[
            "total"
        ]
        == 0
    )


def test_reconcile_marks_stale_terminal_rows(tmp_path, monkeypatch):
    factory = _setup_db(monkeypatch)
    conv_id = _conversation(factory)
    client = _make_client(factory, tmp_path, monkeypatch)
    for pid, owner in (
        ("lt_old", "inst-old"),
        ("lt_alive", "inst-new"),
        ("lt_dead", "inst-new"),
    ):
        assert (
            client.post(
                "/api/session-processes",
                json={
                    "id": pid,
                    "conv_id": conv_id,
                    "origin": "assistant",
                    "command": "sleep 10",
                    "owner_instance": owner,
                },
            ).status_code
            == 200
        )

    resp = client.post(
        "/api/session-processes/reconcile",
        json={"instance_id": "inst-new", "alive_ids": ["lt_alive"]},
    )
    assert resp.status_code == 200
    marked = {item["id"]: item for item in resp.json()["marked"]}
    assert set(marked) == {"lt_old", "lt_dead"}
    for item in marked.values():
        assert item["status"] == "interrupted"
        assert item["reason"] == "unexpected_exit"
        assert item["notify_status"] == "pending"

    db = factory()
    try:
        assert repo.get_process(db, "lt_alive").status == "running"
        # 同实例存活任务再次登记可恢复；再次 reconcile 且 alive 保持 running
        again = client.post(
            "/api/session-processes/reconcile",
            json={"instance_id": "inst-new", "alive_ids": ["lt_alive"]},
        )
        assert again.json()["marked"] == []
    finally:
        db.close()


def test_running_groups_and_limit(tmp_path, monkeypatch):
    factory = _setup_db(monkeypatch)
    conv_a = _conversation(factory, "会话A")
    conv_b = _conversation(factory, "会话B")
    client = _make_client(factory, tmp_path, monkeypatch)
    for i in range(5):
        r = client.post(
            "/api/session-processes",
            json={
                "id": f"lt_a{i}",
                "conv_id": conv_a,
                "command": f"sleep {i}",
                "owner_instance": "inst-a",
            },
        )
        assert r.status_code == 200, r.text
    blocked = client.post(
        "/api/session-processes",
        json={
            "id": "lt_a5",
            "conv_id": conv_a,
            "command": "sleep 5",
            "owner_instance": "inst-a",
        },
    )
    assert blocked.status_code == 409
    assert (
        client.post(
            "/api/session-processes",
            json={
                "id": "lt_b0",
                "conv_id": conv_b,
                "command": "pytest",
                "owner_instance": "inst-a",
            },
        ).status_code
        == 200
    )
    # 不存在的会话拒绝登记
    assert (
        client.post(
            "/api/session-processes",
            json={"conv_id": 99999, "command": "echo x"},
        ).status_code
        == 404
    )

    running = client.get("/api/session-processes/running").json()
    assert running["total"] == 6
    by_conv = {g["conv_id"]: g for g in running["groups"]}
    assert by_conv[conv_a]["title"] == "会话A"
    assert len(by_conv[conv_a]["commands"]) == 5
    assert by_conv[conv_b]["commands"][0]["command"] == "pytest"


def test_notify_policy_matrix():
    assert svc.notify_policy("terminal", "manual", "interrupted") == "pending"
    assert svc.notify_policy("terminal", "assistant", "interrupted") == "pending"
    assert svc.notify_policy("terminal", "manual", "failed") == "none"
    assert svc.notify_policy("terminal", "manual", "exited") == "none"
    assert svc.notify_policy("terminal", "assistant", "failed") == "pending"
    assert svc.notify_policy("terminal", "assistant", "exited") == "pending"
    assert svc.notify_policy("terminal", "assistant", "killed") == "none"
    assert svc.notify_policy("bash_bg", "assistant", "exited") == "pending"
    assert svc.notify_policy("bash_bg", "assistant", "timeout") == "pending"


def test_log_append_truncates_keeps_tail(tmp_path):
    log = tmp_path / "a.log"
    svc.append_to_log(log, "a" * 300, max_bytes=220)
    info = svc.append_to_log(log, "TAIL-MARK", max_bytes=220)
    assert info["truncated"] is True
    assert log.stat().st_size <= 220
    text = log.read_text(encoding="utf-8", errors="replace")
    assert text.startswith(svc.CLEANUP_MARKER.strip())
    assert "TAIL-MARK" in text
    assert svc.read_tail(log, 8) == "TAIL-MARK"[-8:]


def test_render_process_notices_includes_tail_and_untrusted_note():
    events = [
        {
            "id": "lt_1",
            "kind": "terminal",
            "origin": "manual",
            "command": "npm run dev",
            "cwd": "D:\\proj",
            "status": "interrupted",
            "reason": "app_quit",
            "started_at": "2026-12-21T10:02:00",
            "finished_at": "2026-12-21T10:03:00",
            "output_tail": "Vite ready\n" * 300,
            "meta": {},
        },
        {
            "id": "abcdef123456",
            "kind": "bash_bg",
            "origin": "assistant",
            "command": "pytest -q",
            "cwd": "D:\\proj",
            "status": "failed",
            "reason": "nonzero_exit",
            "exit_code": 1,
            "started_at": "2026-12-21T09:00:00",
            "finished_at": "2026-12-21T09:00:42",
            "output_tail": "1 failed",
            "meta": {"duration_ms": 42000},
        },
    ]
    text = svc.render_process_notices(events)
    assert text.startswith("会话进程通知")
    assert "npm run dev" in text
    assert "应用退出" in text
    assert "job_id=abcdef123456" in text
    assert "后台任务" in text
    assert "exit=1" in text
    assert UNTRUSTED_NOTE in text
    assert len(text) <= 5200
    assert svc.render_process_notices([]) == ""


def test_dblock_process_events_registered():
    # P1-8：副本上限已移除（仅保留固定前缀供无状态判定与遥测识别）
    from app.agent import utils as utils_mod

    assert not hasattr(utils_mod, "DBLOCK_WINDOW_COPY_LIMITS")
    assert _DBLOCK_PREFIXES["process_events"] == "会话进程通知"


def test_bg_jobs_mirrored_and_delivered_on_read(tmp_path, monkeypatch):
    factory = _setup_db(monkeypatch, tmp_path)
    conv_id = _conversation(factory, "后台任务会话")
    # 本测试只验证后台任务落表/投递；权限判定由 test_permission_phase2 覆盖
    from app.tools_extra import bg_jobs

    monkeypatch.setattr(bg_jobs, "_bg_permission_check", lambda *a, **k: None)
    settings = SimpleNamespace(
        meta_dir=tmp_path, tool_workspace="", command_sandbox="subprocess"
    )
    # 1) 模型通过 bash_output 读到终态 → delivered
    started = _bg_start(settings, "echo bg-ok; sleep 0.1", "", None, None, conv_id)
    assert started.get("job_id"), started
    jid = started["job_id"]
    last = {"status": "running"}
    deadline = time.time() + 10
    while time.time() < deadline:
        last = _bg_read(conv_id, jid, wait_ms=300)
        if last.get("status") != "running":
            break
    assert last["status"] == "exited"
    db = factory()
    try:
        row = repo.get_process(db, jid)
        assert row is not None
        assert row.kind == "bash_bg" and row.origin == "assistant"
        assert row.status == "exited"
        assert row.notify_status == "delivered"
        assert row.notified_at is not None
        assert row.conv_id == conv_id
    finally:
        db.close()

    # 2) 未被读取就结束：watcher 写 pending，之后读取转 delivered
    started2 = _bg_start(settings, "echo done-quiet", "", None, None, conv_id)
    jid2 = started2["job_id"]
    deadline = time.time() + 10
    row2 = None
    while time.time() < deadline:
        db = factory()
        try:
            row2 = repo.get_process(db, jid2)
            if row2 is not None and row2.status != "running":
                break
        finally:
            db.close()
        time.sleep(0.1)
    assert row2 is not None and row2.status == "exited"
    assert row2.notify_status == "pending"
    last2 = {"status": "running"}
    deadline = time.time() + 5
    while time.time() < deadline:
        last2 = _bg_read(conv_id, jid2, wait_ms=200)
        if last2.get("status") != "running":
            break
    db = factory()
    try:
        row2 = repo.get_process(db, jid2)
        assert row2.notify_status == "delivered"
    finally:
        db.close()

    # 3) bash_kill：终态 killed / user_kill，pending；读取后 delivered 不改状态
    started3 = _bg_start(settings, "sleep 10", "", None, None, conv_id)
    jid3 = started3["job_id"]
    killed = _bg_kill(conv_id, jid3)
    assert killed.get("status") in ("killed", "exited")
    time.sleep(0.2)
    db = factory()
    try:
        row3 = repo.get_process(db, jid3)
        assert row3.status in ("killed", "exited")
        if killed.get("status") == "killed":
            assert row3.status == "killed"
            assert row3.reason == "user_kill"
        assert row3.notify_status == "pending"
    finally:
        db.close()
    last3 = {"status": "running"}
    deadline = time.time() + 5
    while time.time() < deadline:
        last3 = _bg_read(conv_id, jid3, wait_ms=200)
        if last3.get("status") != "running":
            break
    db = factory()
    try:
        row3 = repo.get_process(db, jid3)
        assert row3.notify_status == "delivered"
        assert row3.status in ("killed", "exited")
    finally:
        db.close()
    for jid_x in (jid, jid2, jid3):
        _BG_JOBS.pop(jid_x, None)


def test_mark_stale_bash_bg_after_restart(monkeypatch):
    factory = _setup_db(monkeypatch)
    conv_id = _conversation(factory)
    db = factory()
    try:
        repo.upsert_process(
            db,
            id="stale1234567",
            conv_id=conv_id,
            kind="bash_bg",
            origin="assistant",
            command="pytest -q",
            log_path=None,
            status="running",
            notify_status="none",
        )
        # 桌面终端不归启动对账管（由渲染层 reconcile）
        repo.upsert_process(
            db,
            id="lt_term0001",
            conv_id=conv_id,
            kind="terminal",
            origin="manual",
            command="sleep 10",
            status="running",
            owner_instance="inst-x",
            notify_status="none",
        )
        delivered = svc.mark_stale_bash_bg_db()
        assert delivered == 1
        stale = repo.get_process(db, "stale1234567")
        assert stale.status == "interrupted"
        assert stale.reason == "backend_restart"
        assert stale.notify_status == "pending"
        assert repo.get_process(db, "lt_term0001").status == "running"
        assert repo.mark_processes_delivered(db, ["stale1234567"]) == 1
        db.refresh(stale)
        assert stale.notify_status == "delivered"
        assert repo.mark_processes_delivered(db, ["stale1234567"]) == 0
    finally:
        db.close()


# ---------------- D 块注入 ----------------


class _FakeBus:
    def __init__(self):
        self.events = []

    def emit(self, event, data):
        self.events.append((event, data))


class _FakeSettings:
    task_mode_detect = True
    advanced_tools_enabled = True
    skills_enabled = False
    project_memory_file = ""
    vision_auto_describe = False
    main_model_vision = False
    vision_max_images = 6


class _FakeContext:
    def __init__(self, window_rows):
        self._window_rows = window_rows

    def compact_conversation(self, db, conversation_id):
        return None, list(self._window_rows)

    def history_budget_for(self, db, conversation_id):
        return 64_000

    def retrieve_memories(self, db, embeddings, question):
        return []

    def get_memory_summary(self, db):
        return None


class _FakeRepo:
    def get_conversation(self, db, conversation_id):
        return SimpleNamespace(id=1, template_id=None, title="测试会话")

    def list_agent_runs(self, db, limit=1, conversation_id=None):
        return []

    def list_document_meta(self, db):
        return {}

    def get_meta(self, db, key):
        return None


class _FakeRag:
    embeddings = None

    def list_documents(self):
        return []

    def acquire_gpu(self):
        pass

    def release_gpu(self):
        pass


class _FakeService:
    def __init__(self, window_rows, settings):
        self.settings = settings
        self.rag = _FakeRag()
        self.context = _FakeContext(window_rows)

    def build_tool_list(self, db, **kwargs):
        return []

    def mcp_hints(self, db):
        return ""


def _prepare_state(window_rows, ledger=None):
    from app.agent.prompts import default_fragments  # noqa: F401
    from app.prompting import PromptResolution  # noqa: F401

    state = {
        "runtime": {},
        "question": "测试问题",
        "images": [],
        "use_web_search": False,
        "use_knowledge_base": False,
        "conversation_id": 1,
        "template_id": None,
        "system_prompt": None,
        "tool_mode": "auto",
        "plan_only": False,
        "project_dir": None,
        "messages": [],
        "pending_tool_calls": [],
        "pending_subtasks": [],
        "sources": [],
        "tool_trace": [],
        "counter": [0],
        "tool_calls_used": 0,
        "failure_count": 0,
        "forced_final": False,
        "last_call_warned": False,
        "plan_steps": [],
        "plan_map": [],
        "kb_documents": [],
        "memory_hits": [],
        "memory_summary": None,
        "vision_descriptions": [],
        "summary_text": None,
        "todos": [],
        "plan_done_count": 0,
        "force_continue": False,
        "plan_push_count": 0,
        "xml_retry_count": 0,
        "empty_retry_count": 0,
        "dispatch_rounds": 0,
        "task_mode": False,
        "subagent_results": [],
        "sub_task": {},
        "persist_start": 0,
        "db": SimpleNamespace(),
        "service": _FakeService(window_rows, _FakeSettings()),
        "bus": _FakeBus(),
    }
    return state


def _run_prepare(monkeypatch, window_rows, ledger=None, events=None):
    from app.agent.prompts import default_fragments
    from app.prompting import PromptResolution

    monkeypatch.setattr(prepare_module, "repo", _FakeRepo())
    monkeypatch.setattr(
        prepare_module,
        "resolve_conversation_prompt",
        lambda *a, **k: PromptResolution(
            template_content="",
            fragments=default_fragments(),
            telemetry={},
            source="fallback",
        ),
    )
    monkeypatch.setattr(
        "app.project_memory.load_project_memory", lambda settings, path=None: None
    )
    monkeypatch.setattr(
        "app.session_processes.pending_process_notices",
        lambda db, conv_id, settings=None, **kw: list(events),
    )
    monkeypatch.setattr(
        "app.session_processes.render_process_notices",
        lambda evs: "会话进程通知（测试）：\n" + "\n".join(e["id"] for e in evs),
    )
    state = _prepare_state(window_rows, ledger)
    result = prepare_module._prepare_node(state, runtime_from_state(state))
    return state, result


def _notice_events():
    return [
        {
            "id": "lt_1",
            "kind": "terminal",
            "origin": "manual",
            "command": "npm run dev",
            "status": "interrupted",
            "reason": "app_quit",
            "output_tail": "Vite ready",
        }
    ]


def test_prepare_injects_process_notice_once_and_marks_ids(monkeypatch):
    state, result = _run_prepare(monkeypatch, [], {}, _notice_events())
    notices = [
        m
        for m in result["messages"]
        if isinstance(m, SystemMessage) and str(m.content).startswith("会话进程通知")
    ]
    assert len(notices) == 1
    assert "lt_1" in notices[0].content
    assert state["runtime"]["process_notice_ids"] == ["lt_1"]
    # 同内容且已是窗口内该键最后一条 → 不重复注入（依然回执 ids 让 finalize 补投递）
    content = str(notices[0].content)
    window_rows = [{"role": "system", "content": content}]
    state2, result2 = _run_prepare(monkeypatch, window_rows, None, _notice_events())
    notices2 = [
        m
        for m in result2["messages"]
        if isinstance(m, SystemMessage) and str(m.content).startswith("会话进程通知")
    ]
    assert notices2 == []
    assert state2["runtime"]["process_notice_ids"] == ["lt_1"]


def test_prepare_process_notice_not_starved_by_old_copies(monkeypatch):
    """P1-8：不再因窗口已有 3 份旧副本而跳过——最新的进程通知必须可见。"""
    window_rows = [
        {"role": "system", "content": f"会话进程通知（旧副本 {i}）"}
        for i in range(3)
    ]
    state, result = _run_prepare(monkeypatch, window_rows, None, _notice_events())
    notices = [
        m
        for m in result["messages"]
        if isinstance(m, SystemMessage) and str(m.content).startswith("会话进程通知")
    ]
    assert len(notices) == 1
    assert "lt_1" in str(notices[0].content)
    assert state["runtime"]["process_notice_ids"] == ["lt_1"]


def test_finalize_delivers_process_notices(monkeypatch):
    delivered: list[list[str]] = []
    order: list[str] = []

    class _Repo:
        def add_message(self, *args, **kwargs):
            return SimpleNamespace(id=1)

        def create_agent_run(self, *args, **kwargs):
            return SimpleNamespace(id=1)

        def run_summary(self, run):
            return {"id": 1}

    service = SimpleNamespace(
        settings=SimpleNamespace(
            trajectory_compress_enabled=False,
            checkpoint_keep_per_thread=20,
        ),
        context=SimpleNamespace(_invoke=lambda *a, **k: None),
        rag=SimpleNamespace(acquire_llm=lambda: None, release_llm=lambda: None),
        checkpoint_saver=None,
        _pending_prefix={},
    )
    monkeypatch.setattr(finalize_module, "repo", _Repo())
    monkeypatch.setattr(finalize_module, "write_trace", lambda *a, **k: None)
    monkeypatch.setattr(
        "app.session_processes.deliver_process_notices",
        lambda db, ids: order.append("deliver") or delivered.append(list(ids)) or 1,
    )
    state = {
        "service": service,
        "bus": SimpleNamespace(emit=lambda *a, **k: None),
        "db": SimpleNamespace(rollback=lambda: None),
        "runtime": {
            "started": time.perf_counter(),
            "final_text": "收到",
            "status": "ok",
            "conv_id": 1,
            "calls": [{"input": 10}],
            "process_notice_ids": ["lt_1", "lt_2"],
        },
        "sources": [],
        "tool_trace": [],
        "question": "测试",
        "messages": [],
        "plan_steps": [],
        "todos": [],
        "plan_done_count": 0,
        "memory_hits": [],
        "subagent_round_count": 0,
        "persist_start": 0,
    }
    finalize_module._finalize_node(state, runtime_from_state(state))
    assert delivered == [["lt_1", "lt_2"]]

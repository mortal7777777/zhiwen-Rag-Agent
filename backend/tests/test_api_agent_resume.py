"""resume 端点与挂起闸门：409 校验、决定透传、停止语义（无真实网络）。"""

from __future__ import annotations

import json
import threading

import anyio
import pytest
from fastapi import HTTPException

from app.agent.service.run import _AUTO_LOCK, _AUTO_RUNNING, is_auto_running
from app.api.agent import (
    _reject_if_busy,
    _service_source,
    agent_pending_approval,
    agent_resume,
    agent_stream,
    is_conversation_active,
    try_register_active_run,
    unregister_active_run,
)
from app.schemas import (
    AgentAnswer,
    AgentAnswerItem,
    AgentApprovalDecision,
    AgentChatRequest,
    AgentPlanDecision,
    AgentResumeRequest,
)


PENDING_PAYLOAD = {
    "kind": "approval",
    "created_at": 1.0,
    "ops": [
        {
            "call_id": "c1",
            "also_covers": [],
            "name": "delete_file",
            "arguments": {"path": "a.txt"},
            "summary": "删除文件 a.txt",
        }
    ],
}


class ResumeService:
    def __init__(
        self,
        pending: bool = True,
        payload: dict | None = None,
        interrupted: bool = False,
    ):
        self.pending = pending
        self.payload = payload or PENDING_PAYLOAD
        self.interrupted = interrupted
        self.got: dict | None = None
        self.continued: int | None = None
        self.abandoned: int | None = None

    def has_pending_approval(self, conversation_id):
        return self.pending

    def pending_state(self, conversation_id):
        payload = self.payload if self.pending else None
        return {
            "pending": self.pending,
            "interrupted": self.interrupted,
            "ops": (payload or {}).get("ops") or [],
            "plan": (payload or {}).get("plan"),
            "questions": (payload or {}).get("questions") or [],
            "_payload": payload,
        }

    def pending_approval_payload(self, conversation_id):
        return self.payload if self.pending else None

    def resume(
        self,
        conversation_id,
        decisions,
        stopped=False,
        plan=None,
        db=None,
        stop_event=None,
        answers=None,
        mcp_trust=None,
    ):
        self.got = {
            "conversation_id": conversation_id,
            "decisions": decisions,
            "stopped": stopped,
            "plan": plan,
            "answers": answers,
            "mcp_trust": mcp_trust,
        }
        yield {"event": "session", "data": {"conversation_id": conversation_id}}
        yield {"event": "done", "data": {"ok": True}}

    def continue_run(self, conversation_id, db=None, stop_event=None):
        self.continued = conversation_id
        yield {"event": "session", "data": {"conversation_id": conversation_id}}
        yield {"event": "done", "data": {"ok": True}}

    def abandon_run(self, conversation_id):
        self.abandoned = conversation_id
        return True

    def run(self, **kwargs):
        yield {"event": "session", "data": {}}
        yield {"event": "done", "data": {}}


async def _drain(response) -> list[dict]:
    frames = []
    async for frame in response.body_iterator:
        text = frame if isinstance(frame, str) else frame.decode("utf-8")
        if text.startswith("data: "):
            frames.append(json.loads(text.strip()[6:]))
    return frames


def test_service_source_prefers_sink_starter():
    """真实服务走 start_* sink 直连，不再回退生成器桥接线程。"""
    calls = {}

    class SinkService:
        def start_run(self, **kwargs):
            calls["sink"] = kwargs["event_sink"]
            calls["stop_event"] = kwargs["stop_event"]
            return None

        def run(self, **kwargs):
            raise AssertionError("有 start_run 时不应回退生成器")

    stop = threading.Event()
    emitted: list[dict] = []
    source = _service_source(
        SinkService(), "run", question="q", db=None
    )
    source(emitted.append, stop)

    assert calls["sink"] == emitted.append
    assert calls["stop_event"] is stop


def test_resume_without_pending_raises_409():
    with pytest.raises(HTTPException) as exc:
        anyio.run(
            agent_resume,
            AgentResumeRequest(conversation_id=1),
            ResumeService(pending=False),
        )
    assert exc.value.status_code == 409


def test_resume_passes_decisions_and_streams_done():
    service = ResumeService()

    async def scenario():
        response = await agent_resume(
            AgentResumeRequest(
                conversation_id=5,
                decisions=[
                    AgentApprovalDecision(
                        call_id="c1", approve=False, reason="不允许"
                    )
                ],
            ),
            service,
        )
        return await _drain(response)

    frames = anyio.run(scenario)
    assert service.got["conversation_id"] == 5
    assert service.got["decisions"]["c1"]["approve"] is False
    assert service.got["decisions"]["c1"]["reason"] == "不允许"
    assert service.got["stopped"] is False
    assert any(f["event"] == "done" for f in frames)
    # session 帧带上 run_id（客户端可取消）
    session = next(f for f in frames if f["event"] == "session")
    assert session["data"].get("run_id")


def test_resume_stop_fills_denies():
    service = ResumeService()

    async def scenario():
        response = await agent_resume(
            AgentResumeRequest(conversation_id=5, stopped=True),
            service,
        )
        return await _drain(response)

    anyio.run(scenario)
    assert service.got["stopped"] is True
    decision = service.got["decisions"]["c1"]
    assert decision["approve"] is False
    assert decision["reason"] == "用户停止了回答"


def test_stream_rejected_while_pending():
    service = ResumeService(pending=True)
    with pytest.raises(HTTPException) as exc:
        anyio.run(
            agent_stream,
            AgentChatRequest(question="你好", conversation_id=3),
            service,
        )
    assert exc.value.status_code == 409


def test_continue_endpoint_requires_interrupted():
    from app.api.agent import agent_continue

    # 无未完成任务 → 409
    with pytest.raises(HTTPException) as exc:
        anyio.run(agent_continue, 7, ResumeService(pending=False))
    assert exc.value.status_code == 409

    # 有挂起 → 提示走 resume
    with pytest.raises(HTTPException) as exc:
        anyio.run(agent_continue, 7, ResumeService(pending=True))
    assert exc.value.status_code == 409
    assert "resume" in exc.value.detail

    service = ResumeService(pending=False, interrupted=True)

    async def scenario():
        response = await agent_continue(7, service)
        return await _drain(response)

    frames = anyio.run(scenario)
    assert service.continued == 7
    assert any(f["event"] == "done" for f in frames)


def test_stream_rejected_while_interrupted():
    with pytest.raises(HTTPException) as exc:
        anyio.run(
            agent_stream,
            AgentChatRequest(question="你好", conversation_id=8),
            ResumeService(pending=False, interrupted=True),
        )
    assert exc.value.status_code == 409
    assert "中断" in exc.value.detail


def test_abandon_endpoint():
    from app.api.agent import agent_abandon

    service = ResumeService(pending=False, interrupted=True)
    res = agent_abandon(11, service)
    assert res["ok"] is True
    assert service.abandoned == 11


def test_pending_endpoint_reports_interrupted():
    from app.api.agent import agent_pending_approval

    res = agent_pending_approval(12, ResumeService(pending=False, interrupted=True))
    assert res["interrupted"] is True
    assert res["pending"] is False


def test_pending_endpoint_hides_interrupted_while_auto_running():
    """交接子会话后台 run 期间：检查点有未完成节点，但那不是"中断"。

    前端据此决定显示「后台生成中」占位还是「上一轮被中断」提示条；误报会让
    用户以为子会话已经死了（2026-11-27 实测）。
    """
    conv = 991234
    with _AUTO_LOCK:
        _AUTO_RUNNING.add(conv)
    try:
        res = agent_pending_approval(
            conv, ResumeService(pending=False, interrupted=True)
        )
        assert res["active"] is True
        assert res["interrupted"] is False
    finally:
        with _AUTO_LOCK:
            _AUTO_RUNNING.discard(conv)


def test_reject_if_busy_prefers_busy_over_interrupted():
    """运行中优先报 conversation_busy：否则后台 run 期间会被误判成中断。"""
    conv = 991235
    with _AUTO_LOCK:
        _AUTO_RUNNING.add(conv)
    try:
        with pytest.raises(HTTPException) as exc:
            _reject_if_busy(conv, ResumeService(pending=False, interrupted=True))
        assert exc.value.status_code == 409
        assert exc.value.headers.get("X-Zhiwen-Code") == "conversation_busy"
    finally:
        with _AUTO_LOCK:
            _AUTO_RUNNING.discard(conv)


def test_stream_rejected_while_conversation_active():
    stop = threading.Event()
    run_id = try_register_active_run(stop, conversation_id=42)
    assert run_id is not None
    try:
        with pytest.raises(HTTPException) as exc:
            anyio.run(
                agent_stream,
                AgentChatRequest(question="你好", conversation_id=42),
                ResumeService(pending=False),
            )
        assert exc.value.status_code == 409
    finally:
        unregister_active_run(run_id)


def test_pending_endpoint_returns_ops_or_empty():
    from app.api.agent import agent_pending_approval

    res = agent_pending_approval(5, ResumeService(pending=True))
    assert res["pending"] is True
    assert res["ops"][0]["call_id"] == "c1"
    assert res["conversation_id"] == 5
    assert res["plan"] is None

    res2 = agent_pending_approval(5, ResumeService(pending=False))
    assert res2["pending"] is False
    assert res2["ops"] == []
    assert res2["plan"] is None


PLAN_PAYLOAD = {
    "kind": "approval",
    "created_at": 2.0,
    "ops": [],
    "plan": {
        "call_id": "p1",
        "steps": ["看代码", "写文件"],
        "summary": "两步行事",
    },
}


def test_plan_suspension_payload_exposed():
    from app.api.agent import agent_pending_approval

    res = agent_pending_approval(9, ResumeService(payload=PLAN_PAYLOAD))
    assert res["pending"] is True
    assert res["plan"]["steps"] == ["看代码", "写文件"]


def test_resume_passes_plan_decision_and_defaults_to_reject():
    service = ResumeService(payload=PLAN_PAYLOAD)

    async def scenario():
        response = await agent_resume(
            AgentResumeRequest(
                conversation_id=9,
                plan=AgentPlanDecision(approved=True, steps=["看代码", "写文件（改）"]),
            ),
            service,
        )
        return await _drain(response)

    anyio.run(scenario)
    assert service.got["plan"]["approved"] is True
    assert service.got["plan"]["steps"] == ["看代码", "写文件（改）"]

    # 停止且未提交计划决定 → 服务端补"拒绝"
    service2 = ResumeService(payload=PLAN_PAYLOAD)

    async def scenario2():
        response = await agent_resume(
            AgentResumeRequest(conversation_id=9, stopped=True), service2
        )
        return await _drain(response)

    frames = anyio.run(scenario2)
    assert service2.got["plan"]["approved"] is False
    assert service2.got["plan"]["reason"] == "用户停止了回答"
    assert any(f["event"] == "done" for f in frames)


def test_pending_endpoint_exposes_created_at_and_active():
    service = ResumeService(pending=True)
    result = agent_pending_approval(9, service)
    assert result["pending"] is True
    assert result["created_at"] == 1.0
    assert result["active"] is False


QUESTIONS_PAYLOAD = {
    "kind": "approval",
    "created_at": 3.0,
    "ops": [],
    "questions": [
        {
            "call_id": "q1",
            "questions": [
                {
                    "question": "选哪个方案？",
                    "header": "方案",
                    "options": [{"label": "A"}, {"label": "B"}],
                    "multi_select": False,
                }
            ],
        }
    ],
}


def test_pending_endpoint_exposes_questions():
    res = agent_pending_approval(9, ResumeService(payload=QUESTIONS_PAYLOAD))
    assert res["pending"] is True
    assert res["questions"][0]["call_id"] == "q1"
    assert res["questions"][0]["questions"][0]["question"] == "选哪个方案？"


def test_resume_passes_answers():
    service = ResumeService(payload=QUESTIONS_PAYLOAD)

    async def scenario():
        response = await agent_resume(
            AgentResumeRequest(
                conversation_id=9,
                answers=[
                    AgentAnswer(
                        call_id="q1",
                        items=[
                            AgentAnswerItem(
                                index=0, selected=["A"], other="补充说明"
                            )
                        ],
                    )
                ],
            ),
            service,
        )
        return await _drain(response)

    anyio.run(scenario)
    item = service.got["answers"]["q1"]["items"][0]
    assert item["index"] == 0
    assert item["selected"] == ["A"]
    assert item["other"] == "补充说明"


def test_auto_running_marks_conversation_active():
    conv = 424242
    with _AUTO_LOCK:
        _AUTO_RUNNING.add(conv)
    try:
        assert is_auto_running(conv) is True
        assert is_conversation_active(conv) is True
    finally:
        with _AUTO_LOCK:
            _AUTO_RUNNING.discard(conv)
    assert is_conversation_active(conv) is False

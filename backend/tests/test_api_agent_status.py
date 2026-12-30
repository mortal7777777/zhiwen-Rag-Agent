"""批量会话状态接口 + 事件流到注册表的接线。"""

from __future__ import annotations

import json

import anyio

from app.agent import runtime_status as rs
from app.api import agent as agent_api
from app.api.agent import agent_status, agent_stream
from app.schemas import AgentChatRequest


def _parse(frame: str) -> dict:
    return json.loads(frame.strip()[6:])


async def _drain(resp) -> list[dict]:
    out: list[dict] = []
    async for frame in resp.body_iterator:
        text = frame if isinstance(frame, str) else frame.decode()
        if text.startswith(": keepalive"):
            continue
        out.append(_parse(text))
    return out


def test_status_endpoint_parses_dedupes_and_caps(monkeypatch):
    captured: dict = {}

    def fake_snapshot(ids):
        captured["ids"] = ids
        return {}

    monkeypatch.setattr(agent_api.runtime_status, "snapshot", fake_snapshot)
    monkeypatch.setattr(agent_api, "is_conversation_active", lambda cid: False)

    out = agent_status("1, 2,1, xx,3")
    assert captured["ids"] == [1, 2, 3]
    assert out == {"statuses": {}}

    raw = ",".join(str(i) for i in range(250)) + ",bad"
    agent_status(raw)
    assert len(captured["ids"]) == 200


def test_status_endpoint_forces_running_for_active(monkeypatch):
    cid = 921
    rs.mark_chat_result(cid, True)
    monkeypatch.setattr(
        agent_api, "is_conversation_active", lambda c: c == cid
    )
    out = agent_status(str(cid))
    assert out["statuses"][str(cid)]["state"] == "running"
    rs.clear(cid)


class _SuspendService:
    """桥接模式假服务：挂起收流。"""

    def run(self, **kwargs):
        yield {"event": "session", "data": {"conversation_id": 922}}
        yield {
            "event": "run_suspended",
            "data": {
                "created_at": "2026-12-10T00:00:00Z",
                "ops": [{"call_id": "c1", "summary": "需要确认"}],
                "plan": None,
                "questions": [],
            },
        }


class _DoneService:
    def run(self, **kwargs):
        yield {"event": "session", "data": {"conversation_id": 923}}
        yield {"event": "done", "data": {"ok": True, "stopped": False}}


def test_sse_suspend_updates_status_registry():
    cid = 922

    async def scenario():
        resp = await agent_stream(
            AgentChatRequest(question="挂起状态灯", conversation_id=cid),
            _SuspendService(),
        )
        events = await _drain(resp)
        assert [e["event"] for e in events] == ["session", "run_suspended"]

    anyio.run(scenario)
    entry = rs.snapshot([cid])[str(cid)]
    assert entry["state"] == "waiting"
    assert entry["waiting"]["kind"] == "approval"
    rs.clear(cid)


def test_sse_done_updates_status_registry():
    cid = 923

    async def scenario():
        resp = await agent_stream(
            AgentChatRequest(question="完成状态灯", conversation_id=cid),
            _DoneService(),
        )
        events = await _drain(resp)
        assert [e["event"] for e in events] == ["session", "done"]

    anyio.run(scenario)
    entry = rs.snapshot([cid])[str(cid)]
    assert entry["state"] == "completed"
    rs.clear(cid)

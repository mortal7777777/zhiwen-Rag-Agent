"""运行态注册表：状态灯的数据源语义。"""

from __future__ import annotations

import time

from app.agent import runtime_status as rs


def _clear(cid: int) -> None:
    rs.clear(cid)


def test_running_then_completed():
    cid = 901
    rs.mark_running(cid, "run-1")
    snap = rs.snapshot([cid])
    assert snap[str(cid)]["state"] == "running"
    assert "updated_ts" not in snap[str(cid)]

    rs.observe_event(cid, {"event": "done", "data": {"ok": True, "stopped": False}})
    snap = rs.snapshot([cid])
    assert snap[str(cid)]["state"] == "completed"
    assert snap[str(cid)]["completed_at"]
    _clear(cid)


def test_stopped_clears_light():
    cid = 902
    rs.mark_running(cid)
    rs.observe_event(cid, {"event": "done", "data": {"ok": True, "stopped": True}})
    assert str(cid) not in rs.snapshot([cid])


def test_suspended_payload_is_compact():
    cid = 903
    rs.mark_running(cid)
    rs.observe_event(
        cid,
        {
            "event": "run_suspended",
            "data": {
                "created_at": "2026-12-10T00:00:00Z",
                "ops": [
                    {
                        "call_id": "c1",
                        "name": "bash",
                        "summary": "s" * 500,
                        "arguments": {"command": "rm -rf x"},
                        "risk": "high",
                        "risk_reason": "危险",
                        "rememberable": True,
                    }
                ],
                "plan": None,
                "questions": [],
            },
        },
    )
    entry = rs.snapshot([cid])[str(cid)]
    assert entry["state"] == "waiting"
    waiting = entry["waiting"]
    assert waiting["kind"] == "approval"
    assert len(waiting["ops"][0]["summary"]) == 200
    assert "arguments" not in waiting["ops"][0]
    _clear(cid)


def test_waiting_kind_priority_and_question_shape():
    cid = 904
    rs.mark_running(cid)
    rs.observe_event(
        cid,
        {
            "event": "run_suspended",
            "data": {
                "ops": [],
                "plan": {"call_id": "p1", "summary": "执行计划", "steps": ["a", "b"]},
                "questions": [
                    {
                        "call_id": "q1",
                        "questions": [
                            {
                                "question": "选哪个？",
                                "header": "选择",
                                "multi_select": True,
                                "options": [{"label": "A", "description": "甲"}],
                            }
                        ],
                    }
                ],
            },
        },
    )
    waiting = rs.snapshot([cid])[str(cid)]["waiting"]
    assert waiting["kind"] == "plan"
    assert waiting["plan"]["steps"] == ["a", "b"]
    assert waiting["questions"][0]["questions"][0]["multi_select"] is True
    _clear(cid)


def test_error_then_finalize_done_stays_failed():
    cid = 905
    rs.mark_running(cid)
    rs.observe_event(cid, {"event": "error", "data": {"message": "boom"}})
    # 异常兜底 finalize 仍会发 done(ok=True)：不能覆盖失败
    rs.observe_event(cid, {"event": "done", "data": {"ok": True, "stopped": False}})
    entry = rs.snapshot([cid])[str(cid)]
    assert entry["state"] == "failed"
    assert entry["error"] == "boom"
    _clear(cid)


def test_none_sentinel_fails_only_running():
    cid = 906
    rs.mark_running(cid)
    rs.observe_event(cid, None)
    assert rs.snapshot([cid])[str(cid)]["state"] == "failed"

    cid2 = 907
    rs.mark_running(cid2)
    rs.observe_event(cid2, {"event": "run_suspended", "data": {"ops": [{"call_id": "c"}]}})
    rs.observe_event(cid2, None)
    # 挂起后的哨兵是正常收流，不能把等待态判失败
    assert rs.snapshot([cid2])[str(cid2)]["state"] == "waiting"
    _clear(cid)
    _clear(cid2)


def test_mark_chat_result_and_clear():
    rs.mark_chat_result(908, True)
    assert rs.snapshot([908])["908"]["state"] == "completed"
    rs.mark_chat_result(909, False, "bad")
    entry = rs.snapshot([909])["909"]
    assert entry["state"] == "failed" and entry["error"] == "bad"
    rs.clear(908)
    assert "908" not in rs.snapshot([908])
    rs.clear(909)


def test_terminal_entries_pruned_after_ttl():
    cid = 910
    rs.mark_running(cid)
    rs.observe_event(cid, {"event": "done", "data": {"ok": True}})
    # 直接把时间戳调到 TTL 之外（模拟长期运行）
    with rs._LOCK:
        rs._STATUS[cid]["updated_ts"] = time.time() - rs._TERMINAL_TTL_S - 5
    assert str(cid) not in rs.snapshot([cid])


def test_snapshot_ignores_unknown_and_preserves_waiting_through_done_missing():
    rs.mark_running(911)
    rs.observe_event(911, {"event": "run_suspended", "data": {"questions": []}})
    snap = rs.snapshot([911, 99999])
    assert set(snap.keys()) == {"911"}
    assert snap["911"]["state"] == "waiting"
    rs.clear(911)

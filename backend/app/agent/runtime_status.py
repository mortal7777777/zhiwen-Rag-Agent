"""会话运行态注册表（内存）：供侧栏状态灯批量查询。

与 api/agent.py 的 _ACTIVE_RUNS 平行：登记/释放仍由那里负责，这里只记
「会话最近一次运行的可见状态」，供 `GET /api/agent/status` 批量读取。

生命周期：
- `mark_running`      try_register_active_run 成功后
- `observe_event`     `_sse_response._enqueue` 收到 done / run_suspended / error / None
- `mark_chat_result`  非流式 /agent/chat 结束（没有 done 事件）
- `clear`             abandon / 删除会话

后端重启会丢（可接受）：挂起态仍由 `/agent/pending` 的 checkpoint 恢复。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

_LOCK = threading.RLock()
_STATUS: dict[int, dict] = {}

# 终态条目保留 24h；总量上限兜底，避免长期运行的进程只增不减
_TERMINAL_TTL_S = 24 * 3600
_MAX_ENTRIES = 2000


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value, limit: int = 200) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _compact_ops(ops) -> list[dict]:
    out: list[dict] = []
    for op in list(ops or [])[:10]:
        if not isinstance(op, dict):
            continue
        out.append(
            {
                "call_id": op.get("call_id"),
                "name": _text(op.get("name"), 80),
                "summary": _text(op.get("summary")),
                "risk": _text(op.get("risk"), 20),
                "risk_reason": _text(op.get("risk_reason")),
                "rememberable": bool(op.get("rememberable")),
            }
        )
    return out


def _compact_plan(plan) -> dict | None:
    if not isinstance(plan, dict):
        return None
    steps = [_text(s, 300) for s in (plan.get("steps") or [])[:8]]
    if not steps and not plan.get("summary"):
        return None
    return {
        "call_id": plan.get("call_id"),
        "summary": _text(plan.get("summary")),
        "steps": steps,
    }


def _compact_questions(groups) -> list[dict]:
    out: list[dict] = []
    for group in list(groups or [])[:4]:
        if not isinstance(group, dict):
            continue
        questions = []
        for q in (group.get("questions") or [])[:4]:
            if not isinstance(q, dict):
                continue
            questions.append(
                {
                    "question": _text(q.get("question"), 300),
                    "header": _text(q.get("header"), 12),
                    "multi_select": bool(q.get("multi_select")),
                    "options": [
                        {
                            "label": _text(o.get("label"), 24),
                            "description": _text(o.get("description"), 120),
                        }
                        for o in (q.get("options") or [])[:4]
                        if isinstance(o, dict)
                    ],
                }
            )
        out.append({"call_id": group.get("call_id"), "questions": questions})
    return out


def _compact_waiting(data: dict) -> dict:
    ops = _compact_ops(data.get("ops"))
    plan = _compact_plan(data.get("plan"))
    questions = _compact_questions(data.get("questions"))
    kind = "approval" if ops else "plan" if plan else "question" if questions else ""
    return {
        "kind": kind,
        "created_at": data.get("created_at"),
        "ops": ops,
        "plan": plan,
        "questions": questions,
    }


def _prune_locked(now: float) -> None:
    if len(_STATUS) > _MAX_ENTRIES:
        ordered = sorted(
            _STATUS.items(), key=lambda kv: float(kv[1].get("updated_ts") or 0)
        )
        for cid, _ in ordered[: len(_STATUS) - _MAX_ENTRIES]:
            _STATUS.pop(cid, None)
    stale = [
        cid
        for cid, entry in _STATUS.items()
        if entry.get("state") in ("completed", "failed")
        and now - float(entry.get("updated_ts") or 0) > _TERMINAL_TTL_S
    ]
    for cid in stale:
        _STATUS.pop(cid, None)


def mark_running(conversation_id: int | None, run_id: str | None = None) -> None:
    """注册一次新运行（覆盖旧的挂起/完成/失败态）。"""
    if conversation_id is None:
        return
    now = time.time()
    with _LOCK:
        _STATUS[int(conversation_id)] = {
            "state": "running",
            "run_id": run_id,
            "updated_at": _now_iso(),
            "updated_ts": now,
        }
        _prune_locked(now)


def observe_event(conversation_id: int | None, event: dict | None) -> None:
    """消费事件流的权威终止信号（worker 线程路径，客户端断开也生效）。"""
    if conversation_id is None:
        return
    cid = int(conversation_id)
    now = time.time()
    iso = _now_iso()
    with _LOCK:
        current = _STATUS.get(cid) or {}
        if event is None:
            # None 哨兵：worker 必发。running 却没见过终态 = 异常退出
            if current.get("state") == "running":
                current.update(
                    state="failed",
                    error=current.get("error") or "未收到终结事件",
                    updated_at=iso,
                    updated_ts=now,
                )
                _STATUS[cid] = current
            _prune_locked(now)
            return

        name = event.get("event")
        data = event.get("data") or {}
        if name == "run_suspended":
            waiting = _compact_waiting(data if isinstance(data, dict) else {})
            _STATUS[cid] = {
                "state": "waiting",
                "waiting": waiting,
                "updated_at": iso,
                "updated_ts": now,
            }
        elif name == "error":
            # error 是异常兜底路径（随后可能仍发 done），失败态以这里为准
            current.update(
                state="failed",
                error=_text((data or {}).get("message"), 500),
                saw_error=True,
                updated_at=iso,
                updated_ts=now,
            )
            _STATUS[cid] = current
        elif name == "done":
            if current.get("saw_error"):
                # 异常兜底：finalize 的 done(ok=True) 不能覆盖已发生的失败
                current.update(updated_at=iso, updated_ts=now)
                _STATUS[cid] = current
            elif data.get("stopped"):
                # 用户主动停止：不留灯
                _STATUS.pop(cid, None)
            else:
                _STATUS[cid] = {
                    "state": "completed",
                    "completed_at": iso,
                    "updated_at": iso,
                    "updated_ts": now,
                }
        _prune_locked(now)


def mark_chat_result(
    conversation_id: int | None, ok: bool, error: str = ""
) -> None:
    """非流式 /agent/chat 收尾（无 done 事件可观察）。"""
    if conversation_id is None:
        return
    now = time.time()
    iso = _now_iso()
    with _LOCK:
        if ok:
            _STATUS[int(conversation_id)] = {
                "state": "completed",
                "completed_at": iso,
                "updated_at": iso,
                "updated_ts": now,
            }
        else:
            _STATUS[int(conversation_id)] = {
                "state": "failed",
                "error": _text(error, 500) or "运行失败",
                "updated_at": iso,
                "updated_ts": now,
            }
        _prune_locked(now)


def clear(conversation_id: int | None) -> None:
    if conversation_id is None:
        return
    with _LOCK:
        _STATUS.pop(int(conversation_id), None)


def snapshot(ids: list[int]) -> dict[str, dict]:
    """批量读取（浅拷贝；不含内部 updated_ts）。"""
    out: dict[str, dict] = {}
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        for cid in ids:
            entry = _STATUS.get(cid)
            if not entry:
                continue
            out[str(cid)] = {
                k: v for k, v in entry.items() if k != "updated_ts"
            }
    return out

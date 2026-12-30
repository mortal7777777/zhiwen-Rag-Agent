"""检索次数预算（2026-12-04）：knowledge_base_search + web_search 的每 run 上限。

覆盖：
- 档位：普通 agent_search_max_calls（默认 16）/ 任务态取 agent_task_search_max_calls
  与普通档较大值（默认 24）；0 = 不限制；research 子任务每个追加 4 次；
- Deps 共享计数（主 tools 节点与并行子代理分支共用，线程安全）；
- tools 节点超限返回**正常** ToolMessage（无 error、不记失败），失败检索退回名额。
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from app import runtime_config
from app.agent import search_budget
from app.agent.nodes import tools as tools_node_module
from app.agent.state import Deps


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []

    def emit(self, event: str, data) -> None:
        self.events.append((event, data))


class _FakeSearchTool:
    """假检索工具：记录调用参数；可配置为返回 error。"""

    def __init__(self, name: str, error: str = "") -> None:
        self.name = name
        self.description = name
        self.args_schema = None
        self.calls: list[dict] = []
        self._error = error

    def invoke(self, args):
        self.calls.append(dict(args))
        if self._error:
            return {"query": args.get("query", ""), "results": [], "summary": "失败", "error": self._error}
        return {
            "query": args.get("query", ""),
            "results": [
                {"title": "结果", "url": "https://example.test/a", "snippet": "摘要"}
            ],
            "summary": "检索到 1 条结果",
        }


def _settings(**attrs):
    return SimpleNamespace(**attrs)


def _deps(tools: list, settings=None, limit: int = 0) -> Deps:
    deps = Deps(
        service=SimpleNamespace(settings=settings or _settings()),
        bus=_RecordingBus(),
        tools=tools,
    )
    deps.search_limit = limit
    return deps


def _state(calls: list[dict]) -> dict:
    return {
        "runtime": {"conv_id": None},
        "messages": [],
        "pending_tool_calls": calls,
        "plan_only": False,
        "tool_trace": [],
        "sources": [],
        "tool_calls_used": 0,
        "search_calls_used": 0,
        "failure_count": 0,
        "forced_final": False,
        "last_call_warned": False,
        "todos": [],
        "plan_steps": [],
        "plan_map": [],
    }


def _run_node(deps: Deps, calls: list[dict]) -> tuple[dict, dict]:
    state = _state(calls)
    result = tools_node_module._tools_node(state, SimpleNamespace(context=deps))
    return state, result


# ---------------- 档位读取 ----------------


def test_search_call_limit_defaults_and_task_mode(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _settings()
    assert search_budget.search_call_limit(False, settings) == 16
    assert search_budget.search_call_limit(True, settings) == 24


def test_search_call_limit_db_overrides_and_zero_means_unlimited(monkeypatch):
    settings = _settings()
    monkeypatch.setattr(
        runtime_config,
        "_overrides",
        {"agent_search_max_calls": 3, "agent_task_search_max_calls": 5},
    )
    assert search_budget.search_call_limit(False, settings) == 3
    assert search_budget.search_call_limit(True, settings) == 5
    # 任务档低于普通档时不能把任务态预算压低（与 _iteration_limit 同口径）
    monkeypatch.setattr(
        runtime_config,
        "_overrides",
        {"agent_search_max_calls": 10, "agent_task_search_max_calls": 4},
    )
    assert search_budget.search_call_limit(True, settings) == 10
    monkeypatch.setattr(runtime_config, "_overrides", {"agent_search_max_calls": 0})
    assert search_budget.search_call_limit(False, settings) == 0


def test_settings_attr_channel_is_read():
    """有效值优先走 settings 属性（env/config 通道），不只是 DB 覆盖。"""
    settings = _settings(agent_search_max_calls=6, agent_task_search_max_calls=9)
    assert search_budget.search_call_limit(False, settings) == 6
    assert search_budget.search_call_limit(True, settings) == 9


# ---------------- Deps 共享计数 ----------------


def test_deps_reserve_and_refund():
    deps = _deps([])
    deps.search_limit = 2
    assert deps.reserve_search() is True
    assert deps.reserve_search() is True
    assert deps.reserve_search() is False
    deps.refund_search()
    assert deps.reserve_search() is True
    assert deps.search_calls == 2


def test_deps_zero_limit_is_unlimited():
    deps = _deps([])
    deps.search_limit = 0
    assert all(deps.reserve_search() for _ in range(50))


def test_deps_reserve_is_thread_safe():
    deps = _deps([])
    deps.search_limit = 3
    granted: list[bool] = []
    lock = threading.Lock()

    def worker():
        ok = deps.reserve_search()
        with lock:
            granted.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert granted.count(True) == 3
    assert deps.search_calls == 3


def test_budget_exhausted_result_is_not_an_error():
    result = search_budget.budget_exhausted_result("q")
    assert result["query"] == "q"
    assert result["results"] == []
    assert "error" not in result
    assert "预算已用尽" in result["summary"]


# ---------------- tools 节点执行 ----------------


def test_tools_node_enforces_search_budget():
    kb = _FakeSearchTool("knowledge_base_search")
    web = _FakeSearchTool("web_search")
    deps = _deps([kb, web], limit=2)
    calls = [
        {"id": f"c{i}", "name": name, "args": {"query": f"q{i}"}}
        for i, name in enumerate(
            ["knowledge_base_search", "web_search", "knowledge_base_search"]
        )
    ]
    state, result = _run_node(deps, calls)

    assert len(kb.calls) + len(web.calls) == 2, "超限调用不应真正执行"
    budget_msgs = [
        m
        for m in state["messages"]
        if "预算已用尽" in getattr(m, "content", "")
    ]
    assert len(budget_msgs) == 1
    # 预算用尽返回正常结果：不算失败，也不影响已执行次数
    assert state["failure_count"] == 0
    assert result["failure_count"] == 0
    # 节点内直接写 state 不生效：计数必须随返回值带出（checkpointer 落库）
    assert result["search_calls_used"] == 2


def test_tools_node_zero_limit_is_unlimited():
    kb = _FakeSearchTool("knowledge_base_search")
    deps = _deps([kb], limit=0)
    calls = [
        {"id": f"c{i}", "name": "knowledge_base_search", "args": {"query": f"q{i}"}}
        for i in range(4)
    ]
    _state_, result = _run_node(deps, calls)
    assert len(kb.calls) == 4
    assert result["search_calls_used"] == 4


def test_failed_search_refunds_budget():
    """检索失败（error 结果）不占名额：下一次检索仍可执行。"""
    failing = _FakeSearchTool("web_search", error="网络错误")
    deps = _deps([failing], limit=1)

    _state1, _ = _run_node(
        deps, [{"id": "c1", "name": "web_search", "args": {"query": "q1"}}]
    )
    assert deps.search_calls == 0, "失败检索应退回预占名额"

    ok = _FakeSearchTool("knowledge_base_search")
    deps.tools = [ok]
    _state2, result = _run_node(
        deps,
        [{"id": "c2", "name": "knowledge_base_search", "args": {"query": "q2"}}],
    )
    assert len(ok.calls) == 1
    assert result["search_calls_used"] == 1


def test_non_search_tools_not_counted():
    reader = _FakeSearchTool("read_file")
    deps = _deps([reader], limit=1)
    calls = [
        {"id": f"c{i}", "name": "read_file", "args": {"path": f"f{i}.txt"}}
        for i in range(3)
    ]
    _state_, result = _run_node(deps, calls)
    assert len(reader.calls) == 3
    assert result["search_calls_used"] == 0


def test_task_mode_promotion_raises_limit(monkeypatch):
    """写/命令类工具触发任务态升格时，检索预算同步升到任务档（默认 24）。"""
    monkeypatch.setattr(runtime_config, "_overrides", {})
    writer = _FakeSearchTool("write_file")
    settings = _settings(tool_permission_mode="allow")
    # C5：allow 模式写文件需工作区已信任，否则节点在 interrupt 处挂起
    from app.permission import trust
    from app.permission.paths import canonical_path, resolve_workspace

    ws = resolve_workspace(settings)
    monkeypatch.setattr(
        trust, "_cache", {canonical_path(ws): {"path": str(ws), "trusted_at": "test"}}
    )
    deps = _deps([writer], settings=settings, limit=16)
    calls = [{"id": "c1", "name": "write_file", "args": {"path": "a.txt", "content": "x"}}]
    state, _ = _run_node(deps, calls)
    assert state["task_mode"] is True
    assert deps.search_limit == 24


def test_research_subtasks_get_extra_search_allowance():
    """每个 research 子任务追加 4 次检索，其它模式不追加；0=不限制保持不限制。"""
    deps = _deps([])
    deps.search_limit = 16
    assert (
        search_budget.extend_search_budget_for_subtasks(
            deps,
            [
                {"task": "a", "mode": "research"},
                {"task": "b", "mode": "research"},
                {"task": "c", "mode": "explore"},
                {"task": "d", "mode": "execute"},
            ],
        )
        == 8
    )
    assert deps.search_budget_extra == 8
    assert deps.search_limit == 24
    # 新上限立即生效
    deps.search_calls = 24
    assert deps.reserve_search() is False

    deps.search_limit = 0
    deps.search_budget_extra = 0
    assert search_budget.extend_search_budget_for_subtasks(
        deps, [{"task": "a", "mode": "research"}]
    ) == 0
    assert deps.search_limit == 0


def test_apply_search_budget_preserves_subtask_extra(monkeypatch):
    """任务态升格/续跑重算基础上限时不能把派发追加额度覆盖掉。"""
    monkeypatch.setattr(runtime_config, "_overrides", {})
    deps = _deps([])
    deps.search_limit = 16
    deps.search_budget_extra = 8
    search_budget.apply_search_budget(deps, True, _settings())
    assert deps.search_limit == 32


def test_dispatch_node_adds_research_subtask_allowance():
    """dispatch 节点派发 research 子任务时追加额度并写回状态快照。"""
    from app.agent.nodes.subagent import _dispatch_node

    deps = _deps([], limit=16)
    state = {
        "runtime": {},
        "pending_subtasks": [
            {"task": "查资料 A", "mode": "research", "call_id": "c1"},
            {"task": "查资料 B", "mode": "research", "call_id": "c2"},
            {"task": "看目录", "mode": "explore", "call_id": "c3"},
        ],
        "todos": [],
        "task_mode": False,
        "search_budget_extra": 0,
    }
    out = _dispatch_node(state, SimpleNamespace(context=deps))
    assert out["search_budget_extra"] == 8
    assert deps.search_limit == 24

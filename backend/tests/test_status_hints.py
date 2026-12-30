"""状态条提示：工具调用的一句话描述，以及 tool_start 的发出时机。

提示条要求"正在做什么"在工具运行期间就可见（Claude Code 同款体验），
所以 tool_start 必须在执行前发出，并带上 describe_tool_call 生成的 hint。
"""

from __future__ import annotations

import queue
from types import SimpleNamespace

import pytest

from app.agent.nodes.tools import _tools_node
from app.agent.state import EventBus
from app.permissions import describe_tool_call


@pytest.mark.parametrize(
    "name,args,expected",
    [
        ("knowledge_base_search", {"query": "RAG 原理"}, "检索知识库「RAG 原理」"),
        ("knowledge_base_search", {}, "检索知识库"),
        ("web_search", {"query": "LangGraph"}, "联网搜索「LangGraph」"),
        # MCP 工具名本身可读（前端映射成 "MCP · xxx"），提示留空走工具名回退
        ("mcp_playwright_browser_navigate", {"url": "https://x"}, ""),
        ("kb_catalog", {}, "浏览知识库目录"),
        ("read_file", {"path": "docs/a.md"}, "读取文件 docs/a.md"),
        ("list_dir", {"path": "src"}, "列出目录 src"),
        (
            "grep_search",
            {"pattern": "retrieve_locked", "path": "app"},
            "搜索内容「retrieve_locked」（app）",
        ),
        ("skill_view", {"name": "审查"}, "查看技能 审查"),
        ("memory_read", {"query": "偏好"}, "读取长期记忆「偏好」"),
        ("subagent", {"task": "核对引用"}, "子任务：核对引用"),
        (
            "ask_user_question",
            {"questions": [{"question": "A"}, {"question": "B"}]},
            "向你提问（2 题）",
        ),
        ("todo_update", {"operation": "complete", "text": "写测试"}, "勾选任务：写测试"),
        ("exit_plan_mode", {"steps": ["一", "二"]}, "提交执行计划（2 步）"),
        ("handoff_task", {"action": "start", "title": "调研"}, "发起会话交接：调研"),
        ("image_to_text", {}, "识别图片内容"),
    ],
)
def test_describe_tool_call_read_tools(name, args, expected):
    assert describe_tool_call(name, args) == expected


def test_describe_tool_call_clips_long_query():
    hint = describe_tool_call("knowledge_base_search", {"query": "长" * 80})
    assert hint.startswith("检索知识库「") and hint.endswith("…」")
    assert len(hint) <= 50


class _OrderedTool:
    """invoke 时取走事件队列快照：据此断言 tool_start 先于执行。"""

    def __init__(self, name: str, bus: EventBus, seen: list[dict]) -> None:
        self.name = name
        self._bus = bus
        self._seen = seen

    def invoke(self, args):
        while not self._bus._queue.empty():
            self._seen.append(self._bus._queue.get_nowait())
        return {"summary": "ok"}


def _settings():
    return SimpleNamespace(
        reasoning_summary_enabled=False,
        verify_auto_detect=False,
        verify_command="",
        tool_permission_mode="allow",
        permission_timeout=0,
        command_allowlist="",
        agent_max_iterations=12,
        agent_max_failures=3,
        task_mode_detect=True,
        agent_task_max_failures=6,
        agent_task_max_iterations=50,
    )


def test_tool_start_emitted_before_execution_with_hint():
    bus = EventBus(queue.Queue())
    seen: list[dict] = []
    tool = _OrderedTool("read_file", bus, seen)
    state = {
        "runtime": {},
        "messages": [],
        "pending_tool_calls": [
            {"id": "c1", "name": "read_file", "args": {"path": "a.md"}}
        ],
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
    deps = SimpleNamespace(
        service=SimpleNamespace(settings=_settings()),
        bus=bus,
        db=None,
        stop_event=None,
        tools=[tool],
        title_holder=[],
        title_thread=None,
    )

    _tools_node(state, SimpleNamespace(context=deps))

    starts = [ev for ev in seen if ev["event"] == "tool_start"]
    assert starts, "工具执行期间必须已经发出 tool_start"
    assert starts[0]["data"]["hint"] == "读取文件 a.md"
    assert starts[0]["data"]["arguments"] == {"path": "a.md"}

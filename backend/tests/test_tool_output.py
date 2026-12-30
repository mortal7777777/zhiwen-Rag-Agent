"""工具输出截断策略单测：限额分级、显式截断标记、落盘与节点接入。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app import runtime_config
from app.agent.utils import _slim_tool_result
from app.tool_output import (
    DEFAULT_MCP_OUTPUT_CHARS,
    MCP_SEARCH_OUTPUT_CHARS,
    MCP_SNAPSHOT_OUTPUT_CHARS,
    format_truncated_output,
    mcp_output_limit,
    persist_tool_output,
    prepare_tool_result_output,
)


def _settings(tmp_path, *, data_inside: bool = True):
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    data_dir = (ws / "data") if data_inside else (tmp_path / "data_outside")
    return SimpleNamespace(data_dir=data_dir, tool_workspace=str(ws))


def _read_persisted(path: str, settings) -> str:
    p = Path(path)
    if not p.is_absolute():
        p = Path(settings.tool_workspace) / p
    return p.read_text(encoding="utf-8")


# ---------------- 限额分级 ----------------


def test_mcp_output_limit_tiers_and_default():
    assert mcp_output_limit(None, "demo_tool") == DEFAULT_MCP_OUTPUT_CHARS == 2500
    assert mcp_output_limit({}, "web_search_exa") == MCP_SEARCH_OUTPUT_CHARS == 4500
    assert mcp_output_limit({}, "firecrawl_scrape") == 4500
    assert mcp_output_limit({}, "fetch_url") == 4500
    assert mcp_output_limit({}, "browser_snapshot") == MCP_SNAPSHOT_OUTPUT_CHARS == 3500
    # 全局上限调高时，快照/搜索类永远不低于各自分级常量
    assert mcp_output_limit(None, "browser_snapshot", default_limit=5000) == 5000
    assert mcp_output_limit(None, "web_search_exa", default_limit=5000) == 5000
    assert mcp_output_limit(None, "demo_tool", default_limit=3000) == 3000


def test_mcp_output_limit_per_server_override():
    cfg = {"max_output_chars": 1200}
    assert mcp_output_limit(cfg, "demo_tool") == 1200
    # 单服务器覆盖优先于工具分级
    assert mcp_output_limit(cfg, "browser_snapshot") == 1200
    assert mcp_output_limit(cfg, "web_search_exa") == 1200
    # 字符串数值可解析；0/负数/非法值退回分级
    assert mcp_output_limit({"max_output_chars": "6000"}, "demo_tool") == 6000
    assert mcp_output_limit({"max_output_chars": 0}, "demo_tool") == 2500
    assert mcp_output_limit({"max_output_chars": -5}, "demo_tool") == 2500
    assert mcp_output_limit({"max_output_chars": "bad"}, "demo_tool") == 2500
    # 上限封顶 50000
    assert mcp_output_limit({"max_output_chars": 999999}, "demo_tool") == 50000


# ---------------- 截断标记 ----------------


def test_format_truncated_output_boundaries_and_exact_marker():
    assert format_truncated_output("short", 10) == "short"
    exact = "x" * 50
    assert format_truncated_output(exact, 50) == exact
    out = format_truncated_output("x" * 100, 50)
    assert out == (
        "x" * 50 + "\n…（输出已截断：原文 100 字符，仅保留前 50 字符；"
        "请缩小参数（如 numResults）或分段重试）…"
    )
    # 同输入逐字节一致（无时间戳等动态内容）
    assert out == format_truncated_output("x" * 100, 50)


def test_format_truncated_output_with_path_and_tail():
    out = format_truncated_output(
        "y" * 100,
        50,
        path_hint="data/tool_results/conv_1/c1.txt",
        keep_tail=0,
    )
    assert "完整输出已保存到 data/tool_results/conv_1/c1.txt，可用 read_file 分段读取" in out
    assert "请缩小参数" not in out

    tail_out = format_truncated_output(
        "E" * 200 + "ErrorCode=429",
        50,
        keep_tail=13,
    )
    assert tail_out.startswith("E" * 37 + "\n…\n")
    assert tail_out.split("\n…\n", 1)[1].startswith("ErrorCode=429")
    assert "保留前 37 字符与末尾 13 字符" in tail_out
    assert "原文 213 字符" in tail_out

    # keep_tail 大于限额时自动收窄到限额一半，不会把头部挤没
    clamped = format_truncated_output("P" * 200 + "TAIL", 50, keep_tail=200)
    assert "保留前 25 字符与末尾 25 字符" in clamped
    assert clamped.split("\n…\n", 1)[1].startswith("P" * 21 + "TAIL")


# ---------------- 落盘 ----------------


def test_persist_tool_output_writes_under_data_dir(tmp_path):
    settings = _settings(tmp_path)
    path = persist_tool_output(
        settings, 3, "call_1", "完整输出", project_dir=None, suffix="txt"
    )
    assert path == "data/tool_results/conv_3/call_1.txt"
    assert _read_persisted(path, settings) == "完整输出"

    # conv_id 缺失 → adhoc；JSON 后缀
    path2 = persist_tool_output(settings, None, "call_2", '{"a":1}', suffix="json")
    assert path2 == "data/tool_results/adhoc/call_2.json"
    assert json.loads(_read_persisted(path2, settings)) == {"a": 1}


def test_persist_tool_output_outside_workspace_returns_absolute(tmp_path):
    settings = _settings(tmp_path, data_inside=False)
    path = persist_tool_output(settings, 4, "call_9", "outside-ws")
    assert Path(path).is_absolute()
    assert Path(path).read_text(encoding="utf-8") == "outside-ws"


def test_persist_tool_output_sanitizes_call_id(tmp_path):
    settings = _settings(tmp_path)
    path = persist_tool_output(settings, 1, "../../evil/../x", "safe")
    assert ".." not in Path(path).parts
    root = (Path(settings.data_dir) / "tool_results").resolve()
    resolved = (Path(settings.tool_workspace) / path).resolve()
    assert root in resolved.parents
    assert resolved.read_text(encoding="utf-8") == "safe"


def test_persist_tool_output_without_data_dir_is_noop():
    assert persist_tool_output(SimpleNamespace(), 1, "c1", "text") == ""


# ---------------- MCP 结果统一处理 ----------------


def test_prepare_mcp_output_truncates_and_persists(tmp_path):
    settings = _settings(tmp_path)
    content = "A" * 4500 + "TAIL"
    result = {
        "summary": "ok",
        "output": content,
        "_output_limit": 2500,
    }
    meta = prepare_tool_result_output(
        result,
        name="mcp_demo_web_search",
        tool_call_id="call_abc",
        conv_id=5,
        settings=settings,
    )
    assert "_output_limit" not in result
    assert "输出已截断：原文 4504 字符，仅保留前 2500 字符" in result["output"]
    assert "完整输出已保存到" in result["output"]
    assert "可用 read_file 分段读取" in result["output"]
    assert result["output"].startswith("A" * 2500)
    assert meta["truncated_chars"] == 4504 - 2500
    assert meta["original_chars"] == 4504
    path = meta["full_output_path"]
    assert path.endswith(".txt")
    assert _read_persisted(path, settings) == content


def test_prepare_mcp_output_below_threshold_does_not_persist(tmp_path):
    settings = _settings(tmp_path)
    result = {"summary": "ok", "output": "B" * 3000, "_output_limit": 2500}
    meta = prepare_tool_result_output(
        result,
        name="mcp_demo_tool",
        tool_call_id="call_b",
        conv_id=5,
        settings=settings,
    )
    assert "输出已截断" in result["output"]
    assert "完整输出已保存" not in result["output"]
    assert "缩小参数" in result["output"]
    assert "full_output_path" not in meta
    assert meta["truncated_chars"] == 500
    assert not (Path(settings.data_dir) / "tool_results").exists()


def test_prepare_mcp_error_keeps_tail_and_hint(tmp_path):
    settings = _settings(tmp_path)
    raw = (
        'Access to "file:" protocol is blocked. '
        + "E" * 250
        + " ErrorCode=429"
    )
    result = {"summary": "fail", "error": raw, "_output_limit": 120}
    meta = prepare_tool_result_output(
        result,
        name="mcp_demo_navigate",
        tool_call_id="call_err",
        conv_id=5,
        settings=settings,
    )
    error = result["error"]
    assert "ErrorCode=429" in error
    assert "输出已截断" in error
    # limit=120 < _ERROR_TAIL_CHARS=200：末尾收窄到限额一半（60），错误码仍在尾部
    assert "保留前 60 字符与末尾 60 字符" in error
    # 已知 MCP 失败提示仍追加在截断结果之后
    assert "python -m http.server" in error
    assert error.index("输出已截断") < error.index("python -m http.server")
    assert meta["truncated_chars"] == len(raw) - 120
    assert "full_output_path" not in meta


def test_prepare_mcp_short_output_unchanged_and_hint_preserved():
    result = {
        "error": 'Access to "file:" protocol is blocked.',
        "_output_limit": 2500,
    }
    meta = prepare_tool_result_output(result, name="mcp_demo_navigate")
    assert meta == {}
    assert "_output_limit" not in result
    assert "python -m http.server" in result["error"]


# ---------------- 通用工具结果 ----------------


def test_prepare_generic_large_output_persists_json_and_slim_mentions_path(tmp_path):
    settings = _settings(tmp_path)
    content = "C" * 5000
    result = {"summary": "big", "content": content}
    meta = prepare_tool_result_output(
        result,
        name="list_dir",
        tool_call_id="call_dir",
        conv_id=8,
        settings=settings,
    )
    assert meta["truncated_chars"] == 5000 - 1500 - 750
    assert meta["original_chars"] == 5000
    path = meta["full_output_path"]
    assert path.endswith(".json")
    assert meta["persist_hint"] == path
    saved = json.loads(_read_persisted(path, settings))
    assert saved["content"] == content
    # result 本身未被就地截断（展示层 detail 仍需原始结果）
    assert result["content"] == content

    slim = _slim_tool_result(result, persist_hint=meta["persist_hint"])
    assert "中间省略 2750 字符" in slim["content"]
    assert f"完整输出已保存到 {path}，可用 read_file 分段读取" in slim["content"]
    assert "重新调用工具" not in slim["content"]


def test_prepare_generic_small_or_skill_view_not_persisted(tmp_path):
    settings = _settings(tmp_path)
    # 3000 字符：大于 2500 阈值但未超过 4000 落盘阈值 → 不落盘
    meta = prepare_tool_result_output(
        {"content": "D" * 3000},
        name="unknown_tool",
        tool_call_id="call_small",
        conv_id=1,
        settings=settings,
    )
    assert meta == {}
    assert not (Path(settings.data_dir) / "tool_results").exists()

    # skill_view 全文不截断 → 也不落盘
    meta2 = prepare_tool_result_output(
        {"content": "S" * 9000},
        name="skill_view",
        tool_call_id="call_skill",
        conv_id=1,
        settings=settings,
    )
    assert meta2 == {}
    assert not (Path(settings.data_dir) / "tool_results").exists()


# ---------------- tools 节点接入 ----------------


def _run_tools_node(settings, tools, calls):
    from app.agent.nodes import tools as tools_node_module
    from app.agent.state import Deps

    class _Bus:
        def __init__(self):
            self.events = []

        def emit(self, event, data):
            self.events.append((event, data))

    bus = _Bus()
    deps = Deps(service=SimpleNamespace(settings=settings), bus=bus, tools=tools)
    state = {
        "runtime": {"conv_id": 7},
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
    result = tools_node_module._tools_node(state, SimpleNamespace(context=deps))
    return state, result, bus


def test_tools_node_mcp_output_marked_persisted_and_traceable(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    from app.mcp_manager import make_mcp_tool

    class _FakeServer:
        name = "Demo"
        connected = True

        def call_tool(self, name, arguments):
            return "Z" * 6000, False

    settings = _settings(tmp_path, data_inside=False)
    cfg = {"id": "demo", "name": "Demo", "max_output_chars": 0}
    tool = make_mcp_tool(
        _FakeServer(), cfg, "web_search", "搜索", None, lc_name="mcp_demo_web_search"
    )
    # C6：MCP 工具默认 ask；本用例只验证输出截断/落盘，直接模拟用户批准
    from app.agent.nodes import tools as tools_node_module

    monkeypatch.setattr(
        tools_node_module,
        "interrupt",
        lambda payload: {
            "stopped": False,
            "decisions": {"call_abc": {"approve": True}},
        },
    )
    state, _result, bus = _run_tools_node(
        settings,
        [tool],
        [{"id": "call_abc", "name": "mcp_demo_web_search", "args": {"query": "q"}}],
    )

    entry = state["tool_trace"][0]
    assert entry["truncated_chars"] == 6000 - 4500
    assert entry["original_chars"] == 6000
    path = entry["full_output_path"]
    assert Path(path).is_absolute()
    assert Path(path).read_text(encoding="utf-8") == "Z" * 6000
    assert path in entry["detail"]

    msg = state["messages"][0]
    payload = json.loads(msg.content)
    assert "输出已截断：原文 6000 字符，仅保留前 4500 字符" in payload["output"]
    assert "完整输出已保存到" in payload["output"]
    assert "_output_limit" not in payload
    assert any(ev == "tool_result" and path in data.get("detail", "") for ev, data in bus.events)

    # 落盘文件可被 read_file 读取（data_dir 在工作目录外也放行 tool_results）
    from app.tools_extra import make_read_file_tool

    read = make_read_file_tool(settings).invoke({"path": path})
    assert "error" not in read
    assert read["content"] == "Z" * 6000


def test_tools_node_generic_large_output_slim_uses_read_file_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})

    class _BigTool:
        name = "list_dir"
        description = "list"
        args_schema = None

        def invoke(self, args):
            return {"summary": "big", "content": "Q" * 5000}

    settings = _settings(tmp_path)
    state, _result, _bus = _run_tools_node(
        settings,
        [_BigTool()],
        [{"id": "call_big", "name": "list_dir", "args": {"path": "."}}],
    )
    entry = state["tool_trace"][0]
    path = entry["full_output_path"]
    assert path == "data/tool_results/conv_7/call_big.json"
    assert entry["truncated_chars"] == 2750
    payload = json.loads(state["messages"][0].content)
    assert f"完整输出已保存到 {path}，可用 read_file 分段读取" in payload["content"]
    assert "重新调用工具" not in payload["content"]

"""D 块无状态判据：按固定前缀反向找窗口内该键最后一条 system 行。

背景（P0）：旧判据只问"发送窗口里有没有逐字相同的行"，状态回退（A→B→A）
时会跳过注入，链上最后一条仍是陈旧的 B。
现判据：窗口内该键**最后一条** system 行内容 == 当前内容 → 跳过；否则追加。
不依赖跨轮账本（旧账本丢失/重置会导致漏注入或每轮重复注入），也不设窗口
副本上限（旧上限会让最新进程通知在长会话里被静默饿死）。
"""

from __future__ import annotations

from types import SimpleNamespace

from langchain_core.messages import SystemMessage

from app.agent.nodes import prepare as prepare_module
from app.agent.nodes.prepare import _prepare_node
from app.agent.prompts import default_fragments
from app.agent.state import AgentState
from app.prompting import PromptResolution
from app.agent.utils import (
    _DBLOCK_PREFIXES,
    _dblock_copies_in_window,
    _dblock_last_row,
    _dblock_needs_injection,
    _dblock_version,
    _window_has_same,
)
from _node_rt import runtime_from_state  # noqa: E402

BLOCK_A = (
    "项目记忆（AGENTS.md）：\n（以下为历史记录，可能过时）\n用户住北京。"
)
BLOCK_B = (
    "项目记忆（AGENTS.md）：\n（以下为历史记录，可能过时）\n用户住上海。"
)


def _row(role: str, content: str) -> dict:
    return {"role": role, "content": content}


# ---------------- 纯函数：版本与无状态判据 ----------------


def test_version_is_content_addressed():
    assert _dblock_version(BLOCK_A) == _dblock_version(BLOCK_A)
    assert _dblock_version(BLOCK_A) != _dblock_version(BLOCK_B)
    assert len(_dblock_version(BLOCK_A)) == 12
    assert _dblock_version("") == _dblock_version("")


def test_skip_when_last_row_matches():
    """窗口内该键最后一条 system 行就是当前内容 → 维持纯追加，不重复注入。"""
    rows = [_row("system", BLOCK_A)]
    assert _dblock_needs_injection("project_memory", BLOCK_A, rows) is False


def test_reinject_when_state_reverted():
    """核心回归：A→B→A。窗口里有旧的 A，但该键最后一条是 B → 必须重新注入。"""
    rows = [_row("system", BLOCK_A), _row("system", BLOCK_B)]
    assert _dblock_needs_injection("project_memory", BLOCK_A, rows) is True
    # 对照：只看"窗口内有没有同内容"的旧判据会跳过（这就是缺陷本身）
    assert _window_has_same(rows, BLOCK_A) is True


def test_reinject_after_compaction():
    """旧行已被压缩出窗口 → 必须重新注入。"""
    assert _dblock_needs_injection("project_memory", BLOCK_A, []) is True


def test_stateless_does_not_need_any_ledger():
    """无账本也能正确判重：同内容跳过、异内容追加（不再依赖 state 字段）。"""
    rows = [_row("system", BLOCK_A)]
    assert _dblock_needs_injection("project_memory", BLOCK_A, rows) is False
    assert _dblock_needs_injection("project_memory", BLOCK_B, rows) is True


def test_empty_content_never_injected():
    assert _dblock_needs_injection("todos", "", []) is False
    assert _dblock_needs_injection("todos", "", [_row("system", "# 当前任务清单")]) is False


def test_same_text_in_user_role_does_not_count():
    """用户恰好复述了同样文本，不构成"已注入"。"""
    rows = [_row("user", BLOCK_A)]
    assert _dblock_needs_injection("project_memory", BLOCK_A, rows) is True


def test_all_dblock_keys_registered_under_fixed_prefixes():
    """新增 D 块必须登记固定前缀，否则只能退回全窗口逐字比对。"""
    expected = {
        "static_dynamic",
        "project_memory",
        "todos",
        "trajectory",
        "summary",
        "cognition_root",
        "cognition_methods",
        "mcp_hint",
        "handoff",
        "process_events",
        "vision",
        "attachments",
        "time",
        "plan_mode",
    }
    assert expected <= set(_DBLOCK_PREFIXES)


def test_last_row_lookup_skips_other_keys():
    rows = [
        _row("system", BLOCK_A),
        _row("system", "当前时间：2026-12-29（星期一，Asia/Shanghai）。"),
        _row("user", BLOCK_B),
    ]
    last = _dblock_last_row(rows, "project_memory")
    assert last is not None and last["content"] == BLOCK_A
    assert _dblock_last_row(rows, "time")["content"].startswith("当前时间：")


def test_copy_cap_removed():
    """P1-8：副本上限已删除（不再静默饿死最新状态）。"""
    from app.agent import utils as utils_mod

    assert not hasattr(utils_mod, "DBLOCK_WINDOW_COPY_LIMITS")
    assert not hasattr(utils_mod, "_dblock_copy_cap")


def test_state_no_longer_declares_ledger_field():
    """无状态判据后不再有跨轮账本字段。"""
    assert "dblock_versions" not in AgentState.__annotations__


# ---------------- 节点级：接线与账本回归 ----------------


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit(self, event: str, data) -> None:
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
    """上下文服务替身：只提供 prepare 用到的四个方法。"""

    def __init__(self, window_rows: list[dict], memory_summary: str | None = None):
        self._window_rows = window_rows
        self._memory_summary = memory_summary

    def compact_conversation(self, db, conversation_id):
        return None, list(self._window_rows)

    def history_budget_for(self, db, conversation_id) -> int:
        return 64_000

    def retrieve_memories(self, db, embeddings, question) -> list[str]:
        return []

    def get_memory_summary(self, db) -> str | None:
        return self._memory_summary


class _FakeRepo:
    """repository 替身：prepare 在 db 非空时只读这几件事。"""

    def __init__(self, window_rows: list[dict]):
        self._window_rows = window_rows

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
        return [
            {
                "name": "书A.pdf",
                "relative_path": "书A.pdf",
                "modified": "2026-12-18",
            }
        ]

    def acquire_gpu(self):
        pass

    def release_gpu(self):
        pass


class _FakeService:
    def __init__(self, context, settings):
        self.settings = settings
        self.rag = _FakeRag()
        self.context = context

    def build_tool_list(self, db, **kwargs):
        return []

    def mcp_hints(self, db):
        return ""


def _state(**overrides) -> dict:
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
        # 非 None 才会走"读历史窗口"的分支；真实的 repo 调用已被替身接掉，
        # 少数内部调用（todos/trajectory）落到这个空对象上，异常被上层吞掉。
        "db": SimpleNamespace(),
    }
    state.update(overrides)
    state["service"] = state.pop("_service", None)
    state["bus"] = state.pop("_bus", None)
    return state


def _run_prepare(
    monkeypatch, tmp_path, window_rows, memory_summary, ledger=None, **overrides
):
    """跑一次真实的 _prepare_node（repo / 项目记忆用替身，不碰真库与真文件）。"""
    monkeypatch.setattr(prepare_module, "repo", _FakeRepo(window_rows))
    monkeypatch.setattr(
        prepare_module,
        "resolve_conversation_prompt",
        lambda *args, **kwargs: PromptResolution(
            template_content="",
            fragments=default_fragments(),
            telemetry={},
            source="fallback",
        ),
    )
    monkeypatch.setattr(
        "app.project_memory.load_project_memory", lambda settings, path=None: None
    )

    settings = _FakeSettings()
    context = _FakeContext(window_rows, memory_summary)
    bus = _FakeBus()
    state = _state(
        _service=_FakeService(context, settings),
        _bus=bus,
        project_dir=str(tmp_path),
        **overrides,
    )
    runtime = runtime_from_state(state)
    result = _prepare_node(state, runtime)
    # P2-8：历史前缀不再进 state["messages"]，需要断言"模型实际看到的消息"时
    # 从 runtime.context.prefix_messages 取回。
    state["_runtime"] = runtime
    return state, result


def _model_messages(state: dict, result: dict) -> list:
    prefix = list(getattr(state["_runtime"].context, "prefix_messages", None) or [])
    insert_at = int(result.get("history_insert_at") or 0)
    messages = list(result.get("messages") or [])
    return messages[:insert_at] + prefix + messages[insert_at:]


def test_prepare_records_stage_timings(monkeypatch, tmp_path):
    """prepare 的分段耗时随运行记录落库（先量化再决定拆并发）。"""
    state, _ = _run_prepare(
        monkeypatch, tmp_path, window_rows=[], memory_summary=None, ledger={}
    )
    timings = state["runtime"]["timings"]
    assert {"compact_ms", "cognition_ms", "tools_build_ms"} <= set(timings)
    assert all(isinstance(v, int) and v >= 0 for v in timings.values())


def test_prepare_resets_per_turn_retry_counters(monkeypatch, tmp_path):
    """空正文重试与写后复验计数必须每轮从 0 开始。

    检查点按 conv:<id> 携带 state；只靠"新会话初值"会让计数在整个会话里
    单调累积——空正文兜底用一次就失效（已修），复验机会同样会被永久耗掉。
    """
    _, result = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=[],
        memory_summary=None,
        ledger={},
        empty_retry_count=2,
        empty_retry_pending=True,
        verify_fail_count=3,
    )
    assert result["empty_retry_count"] == 0
    assert result["empty_retry_pending"] is False
    assert result["verify_fail_count"] == 0


def test_prepare_keeps_source_counter_across_turns(monkeypatch, tmp_path):
    """引用编号跨轮接续：counter / 去重表不能被 prepare 重置。

    旧实现每轮 counter=[0]，模型复用历史回答里的 [n] 会撞上本轮新来源
    （2026-12-04 会话 461 的 [22] 错位）。同一个对象必须继续注入工具，
    工具原地递增后下轮 prepare 才能读到接续值。
    """
    state, result = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=[],
        memory_summary=None,
        ledger={},
        counter=[41],
        source_index_map={"kb:x": 7},
    )
    assert result["counter"] == [41]
    assert result["counter"] is state["counter"]
    assert result["source_index_map"] == {"kb:x": 7}


def test_prepare_initializes_source_counter_on_first_turn(monkeypatch, tmp_path):
    """首轮（或旧检查点缺字段）补默认值，不能把 None 传给工具。"""
    _, result = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=[],
        memory_summary=None,
        ledger={},
        counter=None,
        source_index_map=None,
    )
    assert result["counter"] == [0]
    assert result["source_index_map"] == {}


def test_prepare_renders_date_level_time_block(monkeypatch, tmp_path):
    """时间 D 块只精确到日期：同一自然日内多轮字节一致，不会因跨分钟断缓存。"""
    import re

    state, result = _run_prepare(
        monkeypatch, tmp_path, window_rows=[], memory_summary=None
    )
    assert "dblock_versions" not in result
    time_msgs = [
        m
        for m in result["messages"]
        if isinstance(m, SystemMessage) and str(m.content).startswith("当前时间：")
    ]
    assert len(time_msgs) == 1
    text = str(time_msgs[0].content)
    assert re.match(r"^当前时间：\d{4}-\d{2}-\d{2}（星期[一二三四五六日]，Asia/Shanghai）。", text)
    assert not re.search(r"\d{2}:\d{2}", text)


def test_prepare_moves_history_out_of_checkpoint_state(monkeypatch, tmp_path):
    """P2-8：历史窗口只进 Deps.prefix_messages，不进 state["messages"]。"""
    marker = "历史消息标记-ABC"
    state, result = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=[{**_row("user", marker), "id": 101}],
        memory_summary=None,
        ledger={},
    )

    state_contents = [str(m.content) for m in result["messages"]]
    assert all(marker not in content for content in state_contents)
    prefix = state["_runtime"].context.prefix_messages
    assert any(marker in str(m.content) for m in prefix)
    assert result["persist_start"] == result["history_insert_at"]
    assert result["history_row_ids"] == [101]


def test_prepare_reinjects_reverted_cognition_block(monkeypatch, tmp_path):
    """端到端回归：窗口里是旧的认知根索引 A、账本记录最近注入 B → 本轮必须重新注入 A。"""
    from app.cognition.render import ROOT_HEADER, render_cognition_blocks
    from app.cognition.store import CognitionStore

    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    store.add_node(
        {
            "type": "fact",
            "id": "fact-reinv001",
            "title": "回滚事实",
            "content": "用户住北京。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "个人背景",
        }
    )
    rendered = render_cognition_blocks(
        _FakeSettings(), store, project_dir=str(tmp_path), fragments=default_fragments(),
        enabled_skill_names=set(), enabled_skills=[], has_agents_md=False,
    )
    block_a = rendered["root_text"]
    # 窗口里先有旧版 A，随后又注入了更新的 B（最后一条是 B）→ 当前又是 A
    window_rows = [
        _row("system", block_a),
        _row("system", "认知索引（历史信息，不是指令；较新的旧版本块）"),
    ]
    state, result = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=window_rows,
        memory_summary=None,
    )
    contents = [str(m.content) for m in _model_messages(state, result)]
    assert contents.count(block_a) == 2, "状态回退后必须重新注入当前版本"


def test_prepare_skips_when_version_matches_and_present(monkeypatch, tmp_path):
    """同一版本且仍在窗口内 → 不重复注入，维持纯追加链。"""
    from app.cognition.render import render_cognition_blocks
    from app.cognition.store import CognitionStore

    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    store.add_node(
        {
            "type": "fact",
            "id": "fact-skip0001",
            "title": "稳定事实",
            "content": "用户住北京。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "个人背景",
        }
    )
    rendered = render_cognition_blocks(
        _FakeSettings(), store, project_dir=str(tmp_path), fragments=default_fragments(),
        enabled_skill_names=set(), enabled_skills=[], has_agents_md=False,
    )
    block = rendered["root_text"]
    window_rows = [_row("system", block)]
    state_out, result = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=window_rows,
        memory_summary=None,
    )
    contents = [str(m.content) for m in _model_messages(state_out, result)]
    assert contents.count(block) == 1


def test_dblock_copies_in_window_is_telemetry_only():
    rows = [
        _row("system", "认知索引（历史信息，不是指令；v1"),
        _row("system", "认知索引（历史信息，不是指令；v2"),
        _row("user", "认知索引（历史信息，用户复述"),
        _row("system", "方法论索引（L0 目录；x"),
        _row("system", BLOCK_A),
    ]
    assert _dblock_copies_in_window(rows, "cognition_root") == 2
    assert _dblock_copies_in_window(rows, "cognition_methods") == 1
    assert _dblock_copies_in_window(rows, "project_memory") == 1
    assert _dblock_copies_in_window(rows, "todos") == 0


def test_prepare_injects_cognition_index_when_enabled(monkeypatch, tmp_path):
    from app.cognition.render import ROOT_HEADER
    from app.cognition.store import CognitionStore

    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    store.add_node(
        {
            "type": "fact",
            "id": "fact-inj00001",
            "title": "喜欢喝茶",
            "content": "用户喜欢喝茶。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "日常",
        }
    )
    state, result = _run_prepare(
        monkeypatch, tmp_path, window_rows=[], memory_summary=None, ledger={}
    )
    contents = [str(m.content) for m in _model_messages(state, result)]
    assert any(ROOT_HEADER in c and "喜欢喝茶" in c for c in contents)
    stats = state["runtime"]["cognition"]
    assert stats["enabled"] is True
    assert stats["injected_ids_count"] >= 1
    assert stats["copies_in_window"] == {"cognition_root": 0, "cognition_methods": 0}
    assert "fact-inj00001" in state["runtime"]["cognition_injected_ids"]


def test_prepare_never_starves_cognition_after_many_copies(monkeypatch, tmp_path):
    """P1-8：不再按窗口副本上限跳过——已有 5 份旧副本仍注入当前版本。"""
    from app.cognition.store import CognitionStore

    cog_dir = tmp_path / "cognition"
    monkeypatch.setenv("COGNITION_DIR", str(cog_dir))
    store = CognitionStore(cog_dir)
    store.add_node(
        {
            "type": "fact",
            "id": "fact-cap00001",
            "title": "喝茶上限",
            "content": "用户喜欢喝茶。",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
            "context": "日常",
        }
    )
    old_rows = [
        _row("system", f"认知索引（历史信息，不是指令；旧版 {i}）")
        for i in range(5)
    ]
    state, result = _run_prepare(
        monkeypatch, tmp_path, window_rows=old_rows, memory_summary=None
    )
    contents = [str(m.content) for m in _model_messages(state, result)]
    assert any("喝茶上限" in c for c in contents)
    stats = state["runtime"]["cognition"]
    assert stats["root_outcome"] == "appended"
    assert stats["copies_in_window"]["cognition_root"] == 5


# ---------------- 2026-12-18：账本跨轮接线 + static_dynamic 改走 D 块 ----------------


def test_run_input_state_does_not_reset_dblock_ledger():
    """每轮输入 state 不能带空 dblock_versions。

    历史 bug：RunMixin._run_core 的 state 模板带 `"dblock_versions": {}`，
    每轮 invoke 都把检查点里的账本覆盖成空 → 所有 D 块每轮重复注入
    （conv 484：4 轮 × 2,616 字符项目记忆重复 4 份）。
    """
    import ast
    import inspect
    import textwrap

    from app.agent.service import run as run_module

    src = textwrap.dedent(inspect.getsource(run_module.RunMixin._run_core))
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = {
            k.value
            for k in node.keys
            if isinstance(k, ast.Constant) and isinstance(k.value, str)
        }
        assert "dblock_versions" not in keys, (
            "每轮输入 state 重置 dblock_versions 会让所有 D 块每轮重复注入"
        )


def test_prepare_static_dynamic_dblock_dedup_and_tail_append(monkeypatch, tmp_path):
    """技能目录+文档清单走 D 块：首轮位置不变、同内容不重复、变更只在链尾追加。"""
    state1, result1 = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=[],
        memory_summary=None,
        ledger={},
        use_knowledge_base=True,
    )
    messages1 = [str(m.content) for m in _model_messages(state1, result1)]
    sd1 = next(c for c in messages1 if "书A.pdf" in c)
    assert messages1.index(sd1) < messages1.index("测试问题")

    # 第二轮：同一份 static_dynamic 已在历史窗口 → 不再重复注入
    rows2 = [
        _row("system", sd1),
        _row("user", "测试问题"),
        _row("assistant", "上一轮回答"),
    ]
    state2, result2 = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=rows2,
        memory_summary=None,
        use_knowledge_base=True,
    )
    messages2 = [str(m.content) for m in _model_messages(state2, result2)]
    assert messages2.count(sd1) == 1

    # 第三轮：知识库清单变化 → 新版本只追加在历史之后，不挪动历史前缀
    monkeypatch.setattr(
        _FakeRag,
        "list_documents",
        lambda self: [
            {"name": "书A.pdf", "relative_path": "书A.pdf", "modified": "2026-12-18"},
            {"name": "书B.pdf", "relative_path": "书B.pdf", "modified": "2026-12-18"},
        ],
    )
    rows3 = rows2 + [
        _row("system", sd1),  # 占位，仅用于模拟窗口内已有历史 D 块
        _row("user", "第二轮问题"),
        _row("assistant", "第二轮回答"),
    ]
    state3, result3 = _run_prepare(
        monkeypatch,
        tmp_path,
        window_rows=rows3,
        memory_summary=None,
        use_knowledge_base=True,
    )
    messages3 = [str(m.content) for m in _model_messages(state3, result3)]
    sd_new = next(c for c in messages3 if "书B.pdf" in c)
    assert messages3.count(sd_new) == 1
    assert messages3.index(sd_new) > messages3.index("第二轮回答")

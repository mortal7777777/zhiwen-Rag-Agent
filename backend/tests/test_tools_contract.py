"""工具面契约（P1-4 / P2-1）：同配置下工具集必须字节稳定，且不能悄悄变大。

`bind_tools` 的 tools 数组（名称+描述+schema，有序）是 provider 前缀缓存键的
一部分：同一会话内顺序或内容变化 = 整条缓存失效（实测命中率从 90% 掉到 29%）。
所以这里锁两件事：
1. 同配置重复构建 → 工具名序列与 `_tools_prefix_hash` 完全一致；
2. 开关切换（计划模式/子代理/受控执行）→ 必然变化（说明开关真的生效）；
3. 工具面总字符数有预算上限（防日后无意识膨胀把每次请求撑大）。
"""

from __future__ import annotations

import json

import pytest

from app import runtime_config
from app.agent.langgraph_agent import LangGraphAgentService
from app.agent.utils import _tools_prefix_hash, _tools_prefix_size
from app.config import Settings

# 工具面预算（字符）：2026-10-08 压缩前 5,747（含技能/视觉时约 7.3k），
# 压缩后 5,155 → 上限 5,400。2026-11-09 新增 ask_user_question 时把
# @tool docstring 在 args schema 里的重复文本去掉（知识库检索/联网/写文档
# 三处），净增 130 → 5,285。2026-11-26 补全核心工具描述（返回形态/空结果/
# 白名单/副作用边界）后约 6k，预算提到 8,000，留出后续核心工具的空间。
# MCP 工具不在此预算内（运行时另有 40k 告警与 core/mcp 分解）。
TOOLS_CHARS_BUDGET = 8000


class _FakeRag:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def acquire_gpu(self) -> None: ...

    def release_gpu(self) -> None: ...

    def retrieve(self, question, history=None):
        return []


def _service(monkeypatch, **overrides) -> LangGraphAgentService:
    # 隔离全局覆盖态 + 不扫真实技能/用户工具目录（保持用例可重复、无外部依赖）
    monkeypatch.setattr(runtime_config, "_overrides", dict(overrides))
    monkeypatch.setattr("app.skills.scan_skills", lambda *a, **k: [])
    monkeypatch.setattr("app.user_tool_loader.load_user_tools", lambda: [])
    settings = Settings()
    return LangGraphAgentService(settings, _FakeRag(settings))


def _build(svc: LangGraphAgentService) -> list:
    return svc.build_tool_list(
        None,
        use_web_search=True,
        use_knowledge_base=True,
        conv_id=None,
        project_dir=None,
        command_sandbox=None,
    )


def test_tool_surface_is_byte_stable_for_same_config(monkeypatch):
    svc = _service(monkeypatch)
    first = _build(svc)
    second = _build(svc)
    assert [t.name for t in first] == [t.name for t in second]
    assert _tools_prefix_hash(first) == _tools_prefix_hash(second)
    assert len(first) >= 10, "默认工具面不应为空（子代理/计划/受控执行默认开）"


def test_kb_and_web_tools_registered_regardless_of_switches(monkeypatch):
    """知识库/联网工具无条件注册，开关只影响执行期（返回 disabled 说明）。

    bind_tools 的 tools 数组是前缀缓存键；按每轮开关增删工具会让会话内
    缓存从工具定义段起整段失效。
    """
    svc = _service(monkeypatch)
    on = _build(svc)
    off = svc.build_tool_list(
        None,
        use_web_search=False,
        use_knowledge_base=False,
        conv_id=None,
        project_dir=None,
        command_sandbox=None,
    )
    names_on = [t.name for t in on]
    names_off = [t.name for t in off]
    assert names_on == names_off
    assert _tools_prefix_hash(on) == _tools_prefix_hash(off)
    assert {
        "knowledge_base_search",
        "add_document",
        "kb_catalog",
        "web_search",
        "web_fetch",
    } <= set(names_on)

    kb = next(t for t in off if t.name == "knowledge_base_search")
    result = kb.invoke({"query": "测试"})
    assert result["disabled"] is True
    assert result["results"] == []
    assert "未开启知识库" in result["summary"]

    catalog = next(t for t in off if t.name == "kb_catalog")
    assert catalog.invoke({"keyword": "测试"})["disabled"] is True

    web = next(t for t in off if t.name == "web_search")
    web_result = web.invoke({"query": "测试"})
    assert web_result["disabled"] is True
    assert "未开启联网搜索" in web_result["summary"]

    fetch = next(t for t in off if t.name == "web_fetch")
    assert fetch.invoke({"url": "https://example.com"})["disabled"] is True


def test_kb_catalog_filters_and_merges_metadata(monkeypatch):
    """书目工具：关键词过滤 + 分类/标签/简介合并，超出一页时提示缩小范围。"""
    from app.agent.tools.kb import make_kb_catalog_tool

    class _Rag:
        def list_documents(self):
            return [
                {"name": "甲.md", "relative_path": "甲.md"},
                {"name": "乙.pdf", "relative_path": "乙.pdf"},
                {"name": "丙.txt", "relative_path": "丙.txt"},
            ]

    class _Db:
        def close(self): ...

    monkeypatch.setattr("app.db.database.SessionLocal", lambda: _Db())
    monkeypatch.setattr("app.db.database.db_ready", True)
    monkeypatch.setattr(
        "app.db.repository.list_document_meta",
        lambda db: {
            "甲.md": {"category": "哲学", "tags": "入门", "description": "讲甲"},
            "乙.pdf": {"category": "历史", "tags": "", "description": "讲乙"},
        },
    )
    tool = make_kb_catalog_tool(_Rag())

    hit = tool.invoke({"keyword": "历史"})
    assert [i["relative_path"] for i in hit["items"]] == ["乙.pdf"]

    page = tool.invoke({"limit": 2})
    assert page["total"] == 3
    assert page["returned"] == 2
    assert "甲.md｜哲学｜入门｜讲甲" in page["text"]
    assert "缩小范围" in page["summary"]


def test_plan_mode_switch_changes_tool_surface(monkeypatch):
    on = _build(_service(monkeypatch, plan_mode_allowed=True))
    off = _build(_service(monkeypatch, plan_mode_allowed=False))
    assert "exit_plan_mode" in {t.name for t in on}
    assert "exit_plan_mode" not in {t.name for t in off}
    assert _tools_prefix_hash(on) != _tools_prefix_hash(off)


def test_subagent_and_advanced_tools_switches(monkeypatch):
    base = {t.name for t in _build(_service(monkeypatch))}
    assert "dispatch_subtasks" in base
    assert "write_file" in base
    # 提问工具无条件注册：tools 数组参与前缀缓存键，会话内不得变化
    assert "ask_user_question" in base
    # 记忆按需读取工具无条件注册（记忆关闭时返回可读说明，不改变工具面）
    assert "memory_read" in base
    # 主动保存候选记忆的工具同样无条件注册（学习开关关闭时返回可读说明）
    assert "save_memory" in base

    no_sub = {
        t.name
        for t in _build(_service(monkeypatch, agent_subagents_enabled=False))
    }
    assert "dispatch_subtasks" not in no_sub
    assert "memory_read" in no_sub
    assert "save_memory" in no_sub

    no_tools = {
        t.name
        for t in _build(_service(monkeypatch, advanced_tools_enabled=False))
    }
    assert "write_file" not in no_tools
    assert "memory_read" in no_tools
    assert "save_memory" in no_tools


def test_tool_surface_stays_within_char_budget(monkeypatch):
    """预算守门：工具面膨胀会同时抬高每轮请求体积与首次缓存成本。"""
    tools = _build(_service(monkeypatch))
    size = _tools_prefix_size(tools)
    assert size <= TOOLS_CHARS_BUDGET, (
        f"工具面 {size} 字符，超过预算 {TOOLS_CHARS_BUDGET}："
        "请压缩描述/schema，或按需注册低频工具后再调高预算（并在提交说明里写明原因）"
    )


def test_background_tools_registered_for_conversation(monkeypatch):
    """已有会话时追加后台任务三件套；工具面有单独预算。"""
    svc = _service(monkeypatch)
    tools = svc.build_tool_list(
        None,
        use_web_search=True,
        use_knowledge_base=True,
        conv_id=1,
        project_dir=None,
        command_sandbox=None,
    )
    names = {t.name for t in tools}
    assert {"bash_background", "bash_output", "bash_kill"} <= names
    size = _tools_prefix_size(tools)
    # 核心 8,000 + 后台任务三件套约 1k；2026-12-11 无条件注册 memory_read
    # 后由 9,000 上调到 9,500（工具面是缓存键，注册面不能按开关增减）
    assert size <= 9500, f"会话内工具面 {size} 字符，超过后台任务预算 9500"
    # 同一会话重复构建仍字节稳定
    again = svc.build_tool_list(
        None,
        use_web_search=True,
        use_knowledge_base=True,
        conv_id=1,
        project_dir=None,
        command_sandbox=None,
    )
    assert _tools_prefix_hash(tools) == _tools_prefix_hash(again)


def test_tools_breakdown_splits_mcp():
    from types import SimpleNamespace

    from app.agent.utils import _tools_breakdown

    tools = [
        SimpleNamespace(name="core_tool", description="c", args_schema=None),
        SimpleNamespace(name="mcp_remote", description="m", args_schema=None),
    ]
    breakdown = _tools_breakdown(tools)
    assert breakdown["count"] == 2
    assert breakdown["core_count"] == 1
    assert breakdown["mcp_count"] == 1
    assert breakdown["mcp_chars"] > 0
    assert breakdown["chars"] >= breakdown["core_chars"] + breakdown["mcp_chars"]


def test_tool_descriptions_have_no_duplicated_boilerplate(monkeypatch):
    """描述里的"引用编号"约定应在系统提示里讲一次，而不是每个工具重复一遍。"""
    tools = _build(_service(monkeypatch))
    repeated = [
        t.name
        for t in tools
        if t.description and t.description.count("回答引用时用 [n] 标注") > 0
    ]
    assert len(repeated) <= 1, f"以下工具重复了引用编号说明：{repeated}"


def test_every_registered_tool_has_a_declared_capability(monkeypatch):
    """权限引擎的能力分类必须显式覆盖全部注册工具（未登记 ≠ 只读）。"""
    from app.permission.capabilities import CAP_UNKNOWN, classify_tool

    svc = _service(monkeypatch)
    built = {t.name for t in _build(svc)}
    # 仅在特定开关/上下文下注册的工具（技能扫描、视觉、DB 会话、旧兼容工具）
    conditional = {
        "skill_view",
        "write_skill",
        "image_to_text",
        "todo_update",
        "handoff_task",
        "bash_background",
        "bash_output",
        "bash_kill",
        "command_tool",
        "file_tool",
    }
    missing = sorted(
        name for name in (built | conditional) if classify_tool(name) == CAP_UNKNOWN
    )
    assert missing == [], f"以下工具未登记能力分类（会按未知工具 ask）: {missing}"

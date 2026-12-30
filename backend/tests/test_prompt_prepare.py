"""prepare 的提示词解析接线：锁定内容进消息、版本只进遥测。"""

from __future__ import annotations

from langchain_core.messages import SystemMessage

from app.agent.nodes import prepare as prepare_module
from app.agent.nodes.prepare import _prepare_node
from app.agent.prompts import default_fragments
from app.prompting import PromptResolution
from _node_rt import runtime_from_state  # noqa: E402

from test_dblock_versions import (  # noqa: E402
    _FakeBus,
    _FakeContext,
    _FakeRepo,
    _FakeService,
    _FakeSettings,
    _state,
)


def test_prepare_uses_locked_fragments_and_records_telemetry(monkeypatch, tmp_path):
    fragments = default_fragments()
    fragments["tool.knowledge"] = "自定义知识库规则"
    resolution = PromptResolution(
        template_content="锁定模板",
        fragments=fragments,
        telemetry={"bundle_hash": "bundle-abc", "template_version_no": 3},
        source="locked",
    )
    monkeypatch.setattr(prepare_module, "repo", _FakeRepo([]))
    monkeypatch.setattr(
        prepare_module,
        "resolve_conversation_prompt",
        lambda *args, **kwargs: resolution,
    )
    monkeypatch.setattr(
        "app.project_memory.load_project_memory", lambda settings, path=None: None
    )

    settings = _FakeSettings()
    state = _state(
        _service=_FakeService(_FakeContext([]), settings),
        _bus=_FakeBus(),
        project_dir=str(tmp_path),
        use_knowledge_base=True,
    )
    result = _prepare_node(state, runtime_from_state(state))

    first_system = next(
        m for m in result["messages"] if isinstance(m, SystemMessage)
    )
    assert first_system.content.startswith("锁定模板")
    assert "自定义知识库规则" in first_system.content
    assert state["runtime"]["prompt"]["bundle_hash"] == "bundle-abc"
    assert "prompt_ms" in state["runtime"]["timings"]

    all_text = "".join(
        str(m.content)
        for m in result["messages"]
        if isinstance(m, SystemMessage)
    )
    assert "bundle-abc" not in all_text
    assert "template_version_no" not in all_text


def test_static_core_is_byte_stable_across_switches(monkeypatch, tmp_path):
    """前缀缓存不变量：messages[0] 不随知识库/联网/计划模式开关变化。

    计划模式提示改走链尾 D 块，不再改写 messages[0]（否则进出计划模式
    会让整条历史前缀缓存从索引 0 失效）。
    """
    from test_dblock_versions import _model_messages, _run_prepare

    from app.agent.prompts import PLAN_MODE_BLOCK

    combos = [
        {"use_knowledge_base": True, "use_web_search": True, "plan_only": False},
        {"use_knowledge_base": False, "use_web_search": False, "plan_only": False},
        {"use_knowledge_base": True, "use_web_search": False, "plan_only": True},
    ]
    cores: list[str] = []
    for flags in combos:
        state, result = _run_prepare(
            monkeypatch,
            tmp_path,
            window_rows=[],
            memory_summary=None,
            ledger={},
            **flags,
        )
        msgs = _model_messages(state, result)
        assert isinstance(msgs[0], SystemMessage)
        cores.append(str(msgs[0].content))
    assert cores[0] == cores[1] == cores[2]
    assert PLAN_MODE_BLOCK not in cores[0]

    # 计划模式：提示在链尾（非 messages[0]），且普通轮次不出现
    state_plan, result_plan = _run_prepare(
        monkeypatch, tmp_path, window_rows=[], memory_summary=None, ledger={},
        use_knowledge_base=True, use_web_search=True, plan_only=True,
    )
    plan_msgs = _model_messages(state_plan, result_plan)
    assert str(plan_msgs[0].content) == cores[0]
    assert any(str(m.content) == PLAN_MODE_BLOCK for m in plan_msgs[1:])

    state_plain, result_plain = _run_prepare(
        monkeypatch, tmp_path, window_rows=[], memory_summary=None, ledger={},
        use_knowledge_base=True, use_web_search=True, plan_only=False,
    )
    plain_msgs = _model_messages(state_plain, result_plain)
    assert all(str(m.content) != PLAN_MODE_BLOCK for m in plain_msgs)


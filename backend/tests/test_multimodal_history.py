"""P0：多模态消息持久化与历史重建保真。

用户带图问题落库时图片以引用存盘（不把 base64 塞进 MySQL），下一轮从
历史重建时还原与发送时逐字节一致的 HumanMessage；知识库检索图以占位
消息进入链、落库为 system 行标记，模型调用前在原位置展开。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from app.agent.nodes.prepare import _build_question_message
from app.agent.user_images import (
    USER_IMAGE_META_KEY,
    build_multimodal_question,
    kb_vision_marker_json,
    load_user_images,
    parse_kb_vision_marker,
    persist_user_images,
)
from app.agent.utils import _chain_fingerprints, _rows_to_history
from app.config import Settings


def _settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path / "data", meta_dir=tmp_path / "meta")


def test_user_images_persist_and_rebuild_byte_identical(tmp_path):
    settings = _settings(tmp_path)
    data_url = "data:image/png;base64,QUJD"
    sent = _build_question_message("看图", [data_url], True)
    assert sent == build_multimodal_question("看图", [data_url])
    assert isinstance(sent.content, list)

    refs = persist_user_images(settings, [data_url])
    assert len(refs) == 1 and not refs[0].startswith("data:")
    assert (settings.meta_dir / refs[0]).is_file()
    # 相同图片内容哈希去重 → 同一引用
    assert persist_user_images(settings, [data_url]) == refs

    rows = [
        {
            "role": "user",
            "content": "看图",
            "tool_trace": [{USER_IMAGE_META_KEY: refs}],
        }
    ]
    rebuilt = _rows_to_history(
        rows, [], image_loader=lambda r: load_user_images(settings, r)
    )
    assert isinstance(rebuilt[0].content, list)
    assert _chain_fingerprints([sent]) == _chain_fingerprints(rebuilt)


def test_user_images_http_url_and_missing_file_fallback(tmp_path):
    settings = _settings(tmp_path)
    assert persist_user_images(settings, ["https://example.com/a.png"]) == [
        "https://example.com/a.png"
    ]
    rows = [
        {
            "role": "user",
            "content": "看图",
            "tool_trace": [{"_user_images": ["conv_images/missing.dataurl"]}],
        }
    ]
    rebuilt = _rows_to_history(
        rows, [], image_loader=lambda r: load_user_images(settings, r)
    )
    # 图片文件缺失：退回纯文本，不崩溃
    assert rebuilt[0].content == "看图"
    # 不带 image_loader：保持旧行为（纯文本）
    assert _rows_to_history(rows, [])[0].content == "看图"


def test_kb_vision_placeholder_persist_rebuild_and_expand(monkeypatch, tmp_path):
    from app.agent.nodes import agent as agent_module
    from app.agent.nodes.agent import (
        KB_VISION_TEXT,
        _expand_kb_vision_messages,
        _kb_vision_placeholder,
    )

    monkeypatch.setattr(agent_module, "chat_model_supports_vision", lambda s: True)
    monkeypatch.setattr(agent_module, "effective", lambda s, k: 3)

    class _FakeRag:
        def load_image_data_urls(self, paths, max_images=3):
            return [f"data:image/png;base64,{p}" for p in paths[:max_images]]

    paths = ["ocr_cache/doc/p1.png"]
    placeholder = _kb_vision_placeholder(paths, KB_VISION_TEXT)
    marker = kb_vision_marker_json(str(placeholder.content), paths)
    assert parse_kb_vision_marker(marker) == (KB_VISION_TEXT, paths)
    assert parse_kb_vision_marker("普通 D 块") is None

    rows = [
        {"role": "user", "content": "第1题看图"},
        {"role": "system", "content": marker},
    ]
    rebuilt = _rows_to_history(rows, [])
    assert isinstance(rebuilt[1], HumanMessage)
    assert rebuilt[1].additional_kwargs["kb_vision_paths"] == paths

    expanded = _expand_kb_vision_messages(rebuilt, _FakeRag(), SimpleNamespace())
    expected = _expand_kb_vision_messages(
        [HumanMessage(content="第1题看图"), placeholder],
        _FakeRag(),
        SimpleNamespace(),
    )
    assert _chain_fingerprints(expanded) == _chain_fingerprints(expected)
    assert expanded[1].content[1]["image_url"]["url"] == (
        "data:image/png;base64,ocr_cache/doc/p1.png"
    )
    # 展开后占位消息的 additional_kwargs 不再把路径带进请求内容指纹
    assert "kb_vision_paths" not in expanded[1].additional_kwargs


def test_finalize_persists_user_images_and_kb_vision_marker(monkeypatch, tmp_path):
    from app.agent.nodes import finalize as finalize_module
    from app.agent.nodes.agent import KB_VISION_TEXT, _kb_vision_placeholder
    from app.agent.nodes.finalize import _finalize_node
    from _node_rt import runtime_from_state

    class _Bus:
        def emit(self, *args, **kwargs):
            pass

    class _Repo:
        def __init__(self):
            self.rows: list[dict] = []

        def add_message(self, db, conv_id, role, content, **kwargs):
            self.rows.append({"role": role, "content": content, **kwargs})

        def create_agent_run(self, *args, **kwargs):
            return SimpleNamespace(id=1)

    data_url = "data:image/png;base64,QUJD"
    monkeypatch.setattr(finalize_module, "repo", _Repo())
    monkeypatch.setattr(finalize_module, "write_trace", lambda *a, **k: None)
    monkeypatch.setattr(finalize_module, "chat_model_supports_vision", lambda s: True)

    question = _build_question_message("看图", [data_url], True)
    kb_placeholder = _kb_vision_placeholder(
        ["ocr_cache/doc/p1.png"], KB_VISION_TEXT
    )
    state = {
        "service": SimpleNamespace(
            settings=SimpleNamespace(
                trajectory_compress_enabled=False,
                checkpoint_keep_per_thread=20,
                meta_dir=tmp_path / "meta",
            ),
            checkpoint_saver=None,
        ),
        "bus": _Bus(),
        "db": SimpleNamespace(rollback=lambda: None),
        "runtime": {"final_text": "回答", "status": "ok", "conv_id": 1},
        "sources": [],
        "tool_trace": [],
        "question": "看图",
        "images": [data_url],
        "messages": [question, kb_placeholder],
        "plan_steps": [],
        "todos": [],
        "plan_done_count": 0,
        "memory_hits": [],
        "subagent_round_count": 0,
        "persist_start": 0,
    }
    _finalize_node(state, runtime_from_state(state))

    rows = finalize_module.repo.rows
    user_rows = [r for r in rows if r["role"] == "user"]
    assert len(user_rows) == 1
    refs = user_rows[0]["tool_trace"][0][USER_IMAGE_META_KEY]
    assert refs and all(not str(r).startswith("data:") for r in refs)
    system_rows = [r for r in rows if r["role"] == "system"]
    marker_rows = [
        r for r in system_rows if str(r["content"]).startswith('{"__kb_vision__"')
    ]
    assert len(marker_rows) == 1
    assert parse_kb_vision_marker(marker_rows[0]["content"]) == (
        KB_VISION_TEXT,
        ["ocr_cache/doc/p1.png"],
    )
    assert any(r["role"] == "assistant" for r in rows)


def test_tools_node_appends_kb_vision_placeholder_once(monkeypatch, tmp_path):
    import app.runtime_config as runtime_config
    from app.agent.nodes import tools as tools_mod
    from app.agent.nodes.tools import _tools_node
    from test_permission_tools_node import _make_env, _settings, _trust

    class _KbTool:
        name = "knowledge_base_search"
        args_schema = None

        def __init__(self):
            self.calls = 0

        def invoke(self, args):
            self.calls += 1
            return {
                "query": args.get("query"),
                "summary": "找到 1 条",
                "results": [
                    {
                        "index": 1,
                        "type": "kb",
                        "content": "题干",
                        "images": [
                            {
                                "id": "p1",
                                "path": "ocr_cache/doc/p1.png",
                            }
                        ],
                    }
                ],
            }

    monkeypatch.setattr(runtime_config, "chat_model_supports_vision", lambda s: True)
    monkeypatch.setattr(tools_mod, "effective", lambda s, k: 3)
    from app.permission import trust

    monkeypatch.setattr(trust, "_cache", {})
    settings = _settings(tmp_path, tool_permission_mode="allow")
    _trust(trust, settings)
    runtime = {"conv_id": None}

    state, rt, tools, bus = _make_env(
        [("knowledge_base_search", "c1", {"query": "第1题图"})], settings
    )
    state["question"] = "第1题的图形是什么？"
    tools_obj = _KbTool()
    rt.context.tools = [tools_obj]
    out = _tools_node(state, rt)
    placeholders = [
        m
        for m in out["messages"]
        if isinstance(m, HumanMessage)
        and isinstance(m.additional_kwargs.get("kb_vision_paths"), list)
    ]
    assert len(placeholders) == 1
    assert placeholders[0].additional_kwargs["kb_vision_paths"] == [
        "ocr_cache/doc/p1.png"
    ]
    assert isinstance(out["messages"][0], ToolMessage)

    # 第二轮工具返回同一图片：已有占位路径不重复注入
    state2, rt2, tools2, bus2 = _make_env(
        [("knowledge_base_search", "c2", {"query": "第1题图"})], settings
    )
    state2["question"] = state["question"]
    state2["messages"] = list(out["messages"])
    rt2.context.tools = [_KbTool()]
    out2 = _tools_node(state2, rt2)
    placeholders2 = [
        m
        for m in out2["messages"]
        if isinstance(m, HumanMessage)
        and isinstance(m.additional_kwargs.get("kb_vision_paths"), list)
    ]
    assert len(placeholders2) == 1

"""P0：时间线回滚不丢 SystemMessage（D 块）/思考块/多模态内容，并清理摘要。"""

from __future__ import annotations

import json

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from app.agent.nodes.agent import KB_VISION_TEXT, _kb_vision_placeholder
from app.agent.user_images import (
    USER_IMAGE_META_KEY,
    load_user_images,
    parse_kb_vision_marker,
    persist_user_images,
)
from app.agent.utils import _chain_fingerprints, _rows_to_history
from app.config import Settings
from app.native_checkpoint import messages_to_history_rows


def test_messages_to_history_rows_preserves_system_thinking_and_images(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", meta_dir=tmp_path / "meta")
    data_url = "data:image/png;base64,QUJD"
    thinking = [
        {"type": "thinking", "thinking": "先检索", "signature": "sig-1"}
    ]
    chain = [
        SystemMessage(content="静态核心"),
        SystemMessage(content="项目记忆 D 块"),
        HumanMessage(
            content=[
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]
        ),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "c1",
                    "name": "knowledge_base_search",
                    "args": {"query": "q"},
                }
            ],
            additional_kwargs={
                "reasoning_content": "想",
                "anthropic_thinking": thinking,
            },
        ),
        ToolMessage(
            content='{"results":[]}',
            tool_call_id="c1",
            name="knowledge_base_search",
        ),
        _kb_vision_placeholder(["ocr_cache/doc/p1.png"], KB_VISION_TEXT),
        AIMessage(content="回答"),
    ]

    rows = messages_to_history_rows(
        chain, image_persister=lambda urls: persist_user_images(settings, urls)
    )
    assert rows[0] == {"role": "system", "content": "静态核心"}
    assert rows[1] == {"role": "system", "content": "项目记忆 D 块"}
    assert rows[2]["role"] == "user" and rows[2]["content"] == "看图"
    refs = rows[2]["tool_trace"][0][USER_IMAGE_META_KEY]
    assert refs and not refs[0].startswith("data:")

    marker = json.loads(rows[3]["content"])
    assert marker["__thinking__"] == thinking
    assert marker["__reasoning__"] == "想"
    assert rows[3]["role"] == "assistant"

    assert rows[5]["role"] == "system"
    assert parse_kb_vision_marker(rows[5]["content"]) == (
        KB_VISION_TEXT,
        ["ocr_cache/doc/p1.png"],
    )
    assert rows[6] == {"role": "assistant", "content": "回答"}

    # 与 _rows_to_history 互逆：往返后逐条指纹一致（前缀缓存保真）
    rebuilt = _rows_to_history(
        rows, [], image_loader=lambda r: load_user_images(settings, r)
    )
    assert _chain_fingerprints(rebuilt) == _chain_fingerprints(chain)


def test_clear_summary_resets_summary_fields():
    from app.db.repository.conversations import clear_summary

    class _Conv:
        summary = "旧摘要"
        summary_up_to_id = 5

    class _Db:
        def __init__(self):
            self.conv = _Conv()
            self.commits = 0

        def get(self, model, ident):
            return self.conv

        def commit(self):
            self.commits += 1

    db = _Db()
    clear_summary(db, 1)
    assert db.conv.summary is None
    assert db.conv.summary_up_to_id == 0
    assert db.commits == 1


def test_clear_trajectory_summary_clears_meta(monkeypatch):
    from app import trajectory
    from app.db import repository as repo

    store: dict[str, str] = {"trajectory_summary_9": "旧过程摘要"}
    monkeypatch.setattr(repo, "get_meta", lambda db, key: store.get(key))
    monkeypatch.setattr(
        repo, "set_meta", lambda db, key, value: store.__setitem__(key, value)
    )
    trajectory.clear_trajectory_summary(object(), 9)
    assert trajectory.load_trajectory_summary(object(), 9) == ""

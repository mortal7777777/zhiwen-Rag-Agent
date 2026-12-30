"""引用编号跨轮持续：历史来源按正文引用补回本轮来源列表。

背景（2026-12-04 会话 461 实测）：旧实现每轮把 counter 重置为 [0]，模型在
第三轮复用了第二轮回答里的 [22][26]（第二轮 [22] 是联合舰队知识库原文），
但第三轮 [22] 被重新分配给了那次联网搜索的广告结果，正文与来源卡片对不上。
修复后 counter / source_index_map 随检查点跨轮接续，历史编号继续有效；
本轮 sources 只存本轮产出，被引用的历史来源在 finalize 时按需补回。
"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent.nodes.finalize import _fill_cited_from_history, citation_indices
from app.agent.nodes.prepare import _source_index_state
from app.db import models  # noqa: F401 - 注册全部表
from app.db import repository as repo
from app.db.database import Base
from app.db.models import Message


def _session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed(db):
    conv = repo.create_conversation(db, title="跨轮引用")
    rows = [
        Message(id=1, conversation_id=conv.id, role="user", content="第一问"),
        Message(
            id=2,
            conversation_id=conv.id,
            role="assistant",
            content="第一答",
            sources='[{"index": 22, "type": "kb", "content": "联合舰队原文"}]',
        ),
        Message(id=3, conversation_id=conv.id, role="user", content="第二问"),
        Message(
            id=4,
            conversation_id=conv.id,
            role="assistant",
            content="第二答",
            sources='[{"index": 22, "type": "web", "content": "广告"}]',
        ),
    ]
    db.add_all(rows)
    db.commit()
    return conv


def test_list_assistant_sources_chronological_and_filtered():
    db = _session()
    conv = _seed(db)
    out = repo.list_assistant_sources(db, conv.id)
    # 旧 → 新；只取 assistant 且有 sources 的行
    assert [item["index"] for block in out for item in block] == [22, 22]
    assert out[0][0]["content"] == "联合舰队原文"
    assert out[1][0]["type"] == "web"
    # limit 取最近 N 条（按消息时间）
    assert repo.list_assistant_sources(db, conv.id, limit=1) == [out[1]]


def test_fill_cited_from_history_first_assignment_wins():
    db = _session()
    conv = _seed(db)
    current = [{"index": 40, "type": "kb", "content": "本轮来源"}]
    out = _fill_cited_from_history(db, conv.id, current, {22, 40})
    assert out[:1] == current  # 本轮来源在前，不被覆盖
    added = {int(s["index"]): s for s in out[1:]}
    assert set(added) == {22}
    # 同一编号在历史里出现多次（旧会话每轮重排）：首次分配优先
    assert added[22]["content"] == "联合舰队原文"


def test_fill_cited_from_history_keeps_current_round_source():
    db = _session()
    conv = _seed(db)
    current = [{"index": 22, "type": "web", "content": "本轮已有"}]
    # 本轮已有同号来源时不做历史补齐、不覆盖
    assert _fill_cited_from_history(db, conv.id, current, {22}) == current


def test_fill_cited_from_history_noop_without_db_or_citations():
    items = [{"index": 1}]
    assert _fill_cited_from_history(None, 1, items, {2}) == items
    db = _session()
    conv = _seed(db)
    assert _fill_cited_from_history(db, conv.id, items, set()) == items
    assert _fill_cited_from_history(db, conv.id, items, {1}) == items


def test_fill_cited_from_history_tolerates_bad_db():
    # 查询失败不能影响回答收尾：原样返回
    items = [{"index": 1}]
    assert _fill_cited_from_history(object(), 1, items, {22}) == items


def test_citation_indices_accept_four_digits():
    # 编号跨轮持续递增后可能到四位；与前端 citations.js 的 {1,4} 同口径
    assert citation_indices("见 [1024] 与［2048］，不是 [12345]") == {1024, 2048}


def test_max_source_index_from_history():
    db = _session()
    conv = _seed(db)
    assert repo.max_source_index(db, conv.id) == 22
    assert repo.max_source_index(db, 99999) == 0


def test_source_index_state_seeds_from_history_when_checkpoint_missing():
    # fork 只复制历史消息、不复制检查点：编号器必须续到历史最大值之后
    db = _session()
    conv = _seed(db)
    counter, seen = _source_index_state({"counter": None}, db=db, conv_id=conv.id)
    assert counter == [22]
    assert seen == {}
    # 已有 counter 时原样接续（不再查库、不改值）
    counter2, _ = _source_index_state({"counter": [41]}, db=db, conv_id=conv.id)
    assert counter2 == [41]

"""A1 BM25 关键词检索单测（无模型、无 DB）。

覆盖：停用词/疑问词过滤不误删领域词、ASCII 字母数字分段（Vue3↔Vue 3）、
字段加权与 IDF 排序性质、快照级索引缓存（挂对象 + 不可挂属性快照退化）、
索引构建失败退回旧公式（失败开放）、默认门槛与 min_score=0。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from app.cognition import search as S


def _node(nid: str, title: str, content: str = "", when: str = "", **extra) -> dict:
    data = {
        "id": nid,
        "type": "method",
        "title": title,
        "content": content,
        "when_to_use": when,
        "scope": "global",
        "status": "active",
        "provenance": "self",
    }
    data.update(extra)
    return data


def _snap(nodes: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(nodes={n["id"]: n for n in nodes})


def test_stop_tokens_filter_question_words_but_keep_domain_words():
    assert S.significant_tokens("怎么 如何 什么 哪些 是否 为什么") == []
    q = S.significant_tokens("怎么排查 GitHub PR 上失败的 CI 检查")
    assert "排查" in q and "github" in q and "ci" in q and "检查" in q
    assert "怎么" not in q
    # 领域词不被停用词表误删（文件/系统/服务等由 IDF 降权而非过滤）
    for word in ("文件", "系统", "服务", "缓存", "表格", "代码", "正则", "发票", "咖啡"):
        assert word in S.significant_tokens(word), word
    assert S.significant_tokens("数据库") == ["数据", "据库"]
    # tokenize 本身口径不变（仍含停用词，供降级公式与兼容调用）
    assert "如何" in S.tokenize("如何做")


def test_ascii_letter_digit_split_aligns_query_and_doc():
    # 查询「Vue3」拆出 vue，与正文「Vue 3」的 vue 对齐；数字单字在有中文时丢弃
    tokens = S.significant_tokens("用 Vue3 写组件")
    assert "vue" in tokens
    assert "vue3" not in tokens
    snap = _snap(
        [
            _node("method-vue00001", "Vue 3 Composition API 工程化模式", "组件与响应式状态"),
            _node("method-other001", "其他主题", "无关内容"),
        ]
    )
    res = S.search_nodes(snap, "用 Vue3 写组件", min_score=0)
    assert res["matches"][0]["id"] == "method-vue00001"


def test_bm25_prefers_rare_token_and_title_weight():
    # ≥_MIN_IDF_DOCS 个节点（不触发小语料平滑），验证标准 IDF 与字段权重排序
    common = [
        _node(f"method-common{i:03d}", f"常见词 文档{i}", "常见词 出现在很多节点里", "常见词")
        for i in range(105)
    ]
    rare = [
        _node("method-rare0001", "稀有词 专属文档", "只在这里出现的正文", "专属"),
        _node("method-rare0002", "其他", "这里正文也有稀有词", "其他"),
    ]
    snap = _snap(common + rare)
    rare_res = S.search_nodes(snap, "稀有词", min_score=0)
    common_res = S.search_nodes(snap, "常见词", min_score=0)
    rare_by_id = {m["id"]: m["score"] for m in rare_res["matches"]}
    common_by_id = {m["id"]: m["score"] for m in common_res["matches"]}
    # 稀有词 IDF 高：标题命中稀有词 > 标题+正文+when 命中常见词
    assert rare_by_id["method-rare0001"] > common_by_id["method-common000"]
    # 同一稀有词：标题命中 > 仅正文命中
    assert rare_by_id["method-rare0001"] > rare_by_id["method-rare0002"]


def test_snapshot_index_cache_reused_and_rebuilt_on_new_snapshot():
    snap = _snap([_node("method-coffee01", "咖啡偏好", "用户早上喜欢喝美式咖啡。")])
    S.search_nodes(snap, "咖啡")
    idx = getattr(snap, S._INDEX_ATTR, None)
    assert isinstance(idx, dict) and idx["count"] == 1
    S.search_nodes(snap, "咖啡")
    assert getattr(snap, S._INDEX_ATTR) is idx
    snap2 = _snap(
        [
            _node("method-coffee01", "咖啡偏好", "用户早上喜欢喝美式咖啡。"),
            _node("method-tea00001", "茶饮偏好", "用户下午喜欢喝乌龙茶。"),
        ]
    )
    res = S.search_nodes(snap2, "乌龙茶", min_score=0)
    assert [m["id"] for m in res["matches"]] == ["method-tea00001"]
    idx2 = getattr(snap2, S._INDEX_ATTR)
    assert idx2 is not idx and idx2["count"] == 2


def test_snapshot_without_settable_attributes_uses_fallback_cache():
    class _SlotsSnap:
        __slots__ = ("nodes",)

        def __init__(self, nodes):
            self.nodes = nodes

    snap = _SlotsSnap({"method-coffee01": _node("method-coffee01", "咖啡偏好", "美式咖啡")})
    res = S.search_nodes(snap, "咖啡", min_score=0)
    assert [m["id"] for m in res["matches"]] == ["method-coffee01"]
    assert S._FALLBACK_INDEX["snapshot"] is snap
    # 换新快照时退化缓存按对象身份重建
    other = _SlotsSnap({"method-tea00001": _node("method-tea00001", "茶饮偏好", "乌龙茶")})
    res2 = S.search_nodes(other, "乌龙茶", min_score=0)
    assert [m["id"] for m in res2["matches"]] == ["method-tea00001"]
    assert S._FALLBACK_INDEX["snapshot"] is other


def test_index_build_failure_falls_back_to_score_node(monkeypatch, caplog):
    snap = _snap([_node("method-coffee01", "咖啡偏好", "用户早上喜欢喝美式咖啡。")])

    def _boom(_snapshot):
        raise RuntimeError("index build failed")

    monkeypatch.setattr(S, "_build_index", _boom)
    with caplog.at_level(logging.WARNING):
        res = S.search_nodes(snap, "咖啡偏好")
    # 失败开放：退回旧公式 score_node 仍返回标题命中（且不被默认门槛误杀）
    assert [m["id"] for m in res["matches"]] == ["method-coffee01"]
    assert res["matches"][0]["score"] > 0
    assert any("退回逐节点打分" in r.message for r in caplog.records)


def test_default_threshold_blocks_weak_single_content_token():
    snap = _snap(
        [
            _node("method-info00001", "信息图模板", "支持推荐分享，每个方案附带示例图。"),
            _node("method-coffee01", "咖啡偏好", "用户早上喜欢喝美式咖啡。"),
        ]
    )
    assert S.DEFAULT_MIN_SCORE == 3.0
    assert S.search_nodes(snap, "推荐")["matches"] == []
    loose = S.search_nodes(snap, "推荐", min_score=0)
    assert [m["id"] for m in loose["matches"]] == ["method-info00001"]
    assert [m["id"] for m in S.search_nodes(snap, "咖啡")["matches"]] == ["method-coffee01"]


def test_bm25_scores_deterministic_across_fresh_snapshots():
    nodes = [
        _node("method-a0000001", "Docker 容器隔离与最小权限", "多阶段构建、非 root、能力裁剪"),
        _node("method-b0000001", "安全审查清单", "密钥只从环境变量读取、参数化查询"),
        _node("method-c0000001", "调试与根因分析", "先定位根因再修复，最小复现"),
    ]
    q = "Docker 容器隔离 最小权限"
    first = S.search_nodes(_snap(nodes), q, min_score=0)
    second = S.search_nodes(_snap(nodes), q, min_score=0)
    assert [(m["id"], m["score"]) for m in first["matches"]] == [
        (m["id"], m["score"]) for m in second["matches"]
    ]
    scores = [m["score"] for m in first["matches"]]
    assert scores == sorted(scores, reverse=True)
    assert first["matches"][0]["id"] == "method-a0000001"

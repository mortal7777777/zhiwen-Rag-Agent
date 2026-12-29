"""A3 评测脚本纯函数单测（无模型、无 DB、CI 可跑）。

覆盖：evaluate_questions 正向/负向/forbidden/expect_empty 口径、hit@1/3/5 与 MRR、
逐题分数与延迟、同义改写单独统计、阈值扫描必须基于 min_score=0 原始分数，
以及冻结题库的形状（30 既有正向 + ≥50 负向 + version/frozen_at）。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]


def _load_eval_module():
    path = ROOT / "scripts" / "eval" / "cognition_eval.py"
    spec = importlib.util.spec_from_file_location("cognition_eval_mod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _node(nid: str, title: str, content: str = "", **extra) -> dict:
    data = {
        "id": nid,
        "type": "method",
        "title": title,
        "content": content,
        "scope": "global",
        "status": "active",
        "provenance": "self",
        "origin": "manual",
    }
    data.update(extra)
    return data


def _snapshot(nodes: list[dict]):
    return SimpleNamespace(nodes={n["id"]: n for n in nodes})


class _StoreStub:
    def scan(self):
        return _snapshot([])

    def scope_for_project(self, project_dir):
        return None


def test_evaluate_questions_positive_metrics_scores_and_latency():
    mod = _load_eval_module()
    snap = _snapshot(
        [
            _node("m-a", "Python 虚拟环境配置", "使用 venv 创建隔离环境。"),
            _node("m-b", "咖啡偏好", "用户早上喜欢喝美式咖啡。"),
            _node("m-c", "信息图模板", "支持推荐分享，每个方案附带示例图。"),
        ]
    )
    out = mod.evaluate_questions(
        _StoreStub(),
        [
            {"question": "虚拟环境", "expected_ids": ["m-a"]},
            {"question": "咖啡", "expected_ids": ["m-b"]},
            {"question": "推荐", "expected_ids": ["m-c"]},
        ],
        top_k=5,
        snapshot=snap,
        min_score=0.5,
    )
    assert out["positive_questions"] == 3
    assert out["hit_at_1"] == 1.0 and out["hit_at_3"] == 1.0 and out["hit_at_5"] == 1.0
    assert out["mrr"] == 1.0
    assert out["latency_ms"]["count"] == 3
    assert out["latency_ms"]["p50"] >= 0 and out["latency_ms"]["p95"] >= out["latency_ms"]["p50"]
    first = out["details"][0]
    assert first["rank"] == 1 and first["hit_at_1"] is True
    assert first["top_ids"][0] == "m-a"
    assert first["top_titles"] and first["top_scores"] and first["top1_score"] > 0
    assert first["got"] == sorted(first["got"])


def test_evaluate_questions_negative_forbidden_and_expect_empty():
    mod = _load_eval_module()
    snap = _snapshot(
        [
            _node("m-a", "Python 虚拟环境配置", "使用 venv"),
            _node("m-b", "Python 虚拟环境反例", "错误做法"),
        ]
    )
    store = _StoreStub()
    forbidden = mod.evaluate_questions(
        store,
        [
            {
                "question": "虚拟环境",
                "expected_ids": ["m-a"],
                "forbidden_ids": ["m-b"],
            }
        ],
        snapshot=snap,
    )
    assert forbidden["false_hits"] == 1
    assert forbidden["false_hit_rate"] == 1.0
    assert forbidden["positive_hits"] == 0
    empty = mod.evaluate_questions(
        store,
        [{"question": "龘靐齉爩不存在", "expect_empty": True}],
        snapshot=snap,
    )
    assert empty["negative_questions"] == 1
    assert empty["negative_pass_rate"] == 1.0 and empty["false_hit_rate"] == 0.0
    # 仅给 forbidden_ids 的学偏样本：命中 forbidden 即 false_hit
    only_forbidden = mod.evaluate_questions(
        store,
        [{"question": "虚拟环境", "forbidden_ids": ["m-b"]}],
        snapshot=snap,
    )
    assert only_forbidden["negative_questions"] == 1
    assert only_forbidden["false_hits"] == 1


def test_evaluate_questions_paraphrase_counted_separately():
    mod = _load_eval_module()
    snap = _snapshot([_node("m-b", "咖啡偏好", "用户早上喜欢喝美式咖啡。")])
    out = mod.evaluate_questions(
        _StoreStub(),
        [
            {"question": "咖啡", "expected_ids": ["m-b"]},
            {"question": "咖啡", "expected_ids": ["m-b"], "paraphrase": True},
            {"question": "咖啡", "expected_ids": ["m-b"], "paraphrase": True},
        ],
        snapshot=snap,
        min_score=0.5,
    )
    # paraphrase 不计入主正向指标
    assert out["positive_questions"] == 1 and out["positive_hits"] == 1
    assert out["paraphrase_questions"] == 2 and out["paraphrase_hits"] == 2
    assert out["paraphrase_hit_at_5"] == 1.0


def test_threshold_scan_uses_raw_min_score_zero_scores():
    """低分命中在低阈值档必须出现——旧扫描用默认过滤后结果再筛会失真。

    A1 BM25 下该查询（「推荐」命中正文、「火锅」不在库中）原始分约 0.70，
    低于默认门槛 3.0；扫描必须在 min_score=0 的原始分上按档位筛选。
    """
    mod = _load_eval_module()
    snap = _snapshot([_node("m-weak", "信息图模板", "支持推荐分享，每个方案附带示例图。")])
    store = _StoreStub()
    questions = [
        {"question": "推荐 火锅", "expected_ids": ["m-weak"]},
        {"question": "推荐 火锅", "expect_empty": True},
    ]
    out = mod.evaluate_questions(
        store, questions, snapshot=snap, min_score=3.0, threshold_scan=[0.5, 0.75, 1.0]
    )
    # 默认门槛 3.0 下全部被过滤
    assert out["hit_at_5"] == 0.0 and out["false_hits"] == 0
    scan = {row["min_score"]: row for row in out["threshold_scan"]}
    assert scan[0.5]["positive_hit_at_5"] == 1
    assert scan[0.5]["negative_false_hits"] == 1
    assert scan[0.75]["positive_hit_at_5"] == 0
    assert scan[0.75]["negative_false_hits"] == 0
    assert scan[1.0]["positive_hit_at_5"] == 0
    assert scan[1.0]["negative_false_hits"] == 0


def test_evaluate_questions_per_item_enabled_skill_keys_filters_digest():
    mod = _load_eval_module()
    digest = _node("digest-aa000001", "去 AI 味改写", "删套话补细节", type="skill_digest")
    digest["skill_name"] = "humanizer"
    snap = _snapshot([digest])
    store = _StoreStub()
    unfiltered = mod.evaluate_questions(
        store,
        [{"question": "删套话", "expect_empty": True}],
        snapshot=snap,
        min_score=0,
    )
    assert unfiltered["false_hits"] == 1
    filtered = mod.evaluate_questions(
        store,
        [
            {
                "question": "删套话",
                "expect_empty": True,
                "enabled_skill_keys": ["other-skill"],
            }
        ],
        snapshot=snap,
        min_score=0,
        threshold_scan=[0.0],
    )
    assert filtered["negative_questions"] == 1
    assert filtered["negative_pass_rate"] == 1.0 and filtered["false_hits"] == 0
    # 阈值扫描同样遵守单题 enabled_skill_keys
    scan = filtered["threshold_scan"][0]
    assert scan["negative_false_hits"] == 0
    # 启用该技能则恢复命中
    enabled = mod.evaluate_questions(
        store,
        [
            {
                "question": "删套话",
                "expect_empty": True,
                "enabled_skill_keys": ["humanizer"],
            }
        ],
        snapshot=snap,
        min_score=0,
    )
    assert enabled["false_hits"] == 1


def test_frozen_golden_questions_shape_and_metadata():
    data = json.loads(
        (ROOT / "scripts" / "eval" / "cognition_golden_questions.json").read_text(
            encoding="utf-8"
        )
    )
    assert isinstance(data, dict)
    assert data["version"] and data["frozen_at"]
    mod = _load_eval_module()
    questions, meta = mod.load_questions_payload(data)
    assert meta["version"] == data["version"] and meta["frozen_at"] == data["frozen_at"]
    positives = [q for q in questions if q.get("expected_ids") and not q.get("paraphrase")]
    negatives = [q for q in questions if q.get("expect_empty")]
    paraphrase = [q for q in questions if q.get("paraphrase")]
    assert len(positives) == 30
    assert len(negatives) >= 50
    assert len(paraphrase) >= 5
    # 既有 30 正题 id 保持可复现（首题保持原 golden 条目）
    assert positives[0]["question"] == "怎么去掉文章里的 AI 腔和套话"
    assert positives[0]["expected_ids"] == ["digest-4d57c09b"]
    assert sum(1 for q in questions if q.get("forbidden_ids")) >= 0
    # 兼容旧数组格式
    q2, meta2 = mod.load_questions_payload([{"question": "x", "expect_empty": True}])
    assert len(q2) == 1 and meta2 == {"version": "", "frozen_at": ""}

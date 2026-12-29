"""认知库检索基线评测（C4 / A3）：索引字符预算 + memory_read 关键词搜索指标。

用法（在 rag_knowledge_base/ 任意目录，需后端 DB 可用；只读，不调用模型）：
（默认读取 rag_knowledge_base/data/cognition；COGNITION_DIR / DATA_DIR 可覆盖；
  关键词检索默认最低分门槛 = search.DEFAULT_MIN_SCORE；传 --min-score 0 关闭过滤）
    python scripts/eval/cognition_eval.py --questions scripts/eval/cognition_golden_questions.json
    python scripts/eval/cognition_eval.py --min-score 0 --top-k 5 --json
    python scripts/eval/cognition_eval.py --thresholds 1,2,2.5,3,3.5,4,5

questions.json 支持两种格式：
- 对象数组 ``[{question, expected_ids, forbidden_ids, expect_empty, project_dir, paraphrase}, ...]``
- 对象 ``{"version": "...", "frozen_at": "YYYY-MM-DD", "questions": [...]}``（冻结题库带元数据）

问题字段：
- ``question``: 查询文本（必填）
- ``expected_ids``: 正向期望命中的节点 id 列表（golden/独立标注）
- ``forbidden_ids``: 不得命中的节点 id 列表（学偏评测；出现即 false_hit）
- ``expect_empty``: true 表示负向题，返回任何命中都算 false_hit
- ``project_dir``: 可选，模拟当前项目 scope
- ``paraphrase``: true 表示同义改写正例（关键词 0 命中属预期，单独统计、不计入主正向指标）
- ``enabled_skill_keys``: 可选，本题显式传入的启用技能集合（停用技能应不命中口径；
  与顶层参数同义，单题覆盖）

输出（--json 为稳定 JSON）：
- 正向：hit@1 / hit@3 / hit@5 / hit@k / MRR（主正向不含 paraphrase，paraphrase 单独统计）
- 负向：false_hits / false_hit_rate / negative_pass_rate
- 每问：top 结果分数与标题、排名、延迟（ms）
- 延迟：p50 / p95 / max / mean
- 阈值扫描（``--thresholds``）：**先 search_nodes(..., min_score=0) 取原始分数再按阈值筛选**
  （不能在默认门槛过滤后的结果上再筛，否则低于默认门槛的档位失真）
- 生命周期（B4）：lifecycle 输出 active/outdated/skill_disabled/archived/
  proposed_principles/enabled_missing 计数

不提供问题时使用内置探针（基于当前认知库节点标题 + 一条负向探针构造，仅作冒烟基线）。
``expected_ids`` 为空且无 ``forbidden_ids``/``expect_empty`` 时按负向题处理。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))

from app.cognition.render import render_cognition_blocks  # noqa: E402
from app.cognition.search import (  # noqa: E402
    DEFAULT_MIN_SCORE,
    default_scopes,
    search_nodes,
)
from app.cognition.store import get_store  # noqa: E402
from app.config import get_settings  # noqa: E402

# 默认阈值扫描档位（阈值标定只用 min_score=0 的原始分数；A1 改打分公式后同步重标）
# A1 BM25 重标：默认门槛 3.0（冻结集 86 节点下负向误命中 6/58=10.3%，正向 hit@1 29/30、hit@5 30/30）
DEFAULT_THRESHOLD_SCAN = (1.0, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0, 6.0)


def _builtin_questions(store) -> list[dict]:
    snap = store.scan()
    out = []
    for node in list(snap.nodes.values())[:10]:
        title = str(node.get("title") or "")
        if not title:
            continue
        out.append({"question": title, "expected_ids": [node.get("id")], "project_dir": None})
    out.append(
        {
            "question": "龘靐齉爩 不存在的火星方言语法手册",
            "expect_empty": True,
            "project_dir": None,
        }
    )
    return out


def load_questions_payload(data) -> tuple[list[dict], dict]:
    """解析问题集（数组或带 version/frozen_at 的对象）；返回 (questions, dataset_meta)。"""
    if isinstance(data, dict):
        meta = {
            "version": str(data.get("version") or ""),
            "frozen_at": str(data.get("frozen_at") or ""),
        }
        raw = data.get("questions")
        return ([q for q in raw if isinstance(q, dict)] if isinstance(raw, list) else []), meta
    if isinstance(data, list):
        return [q for q in data if isinstance(q, dict)], {"version": "", "frozen_at": ""}
    return [], {"version": "", "frozen_at": ""}


def _percentile(values: list[float], pct: float) -> float:
    """最近秩百分位（小样本稳定，不依赖 numpy）。"""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = max(1, min(len(ordered), math.ceil((pct / 100.0) * len(ordered))))
    return round(ordered[rank - 1], 3)


def _grade(item: dict, matches: list[dict], k: int) -> dict:
    """按问题口径评定一组匹配结果（正向/负向/禁止 id/同义改写）。"""
    expected = {str(x) for x in (item.get("expected_ids") or []) if str(x)}
    forbidden = {str(x) for x in (item.get("forbidden_ids") or []) if str(x)}
    ids = [str(m.get("id")) for m in matches]
    paraphrase = bool(item.get("paraphrase")) and bool(expected)
    expect_empty = bool(item.get("expect_empty")) or (not expected and not forbidden)
    forbidden_hit = bool(forbidden & set(ids))
    rank = None
    if expected:
        rank = next((i + 1 for i, nid in enumerate(ids) if nid in expected), None)
    if expect_empty:
        negative = True
        false_hit = bool(ids)
        hit = not false_hit
    elif not expected:
        # 仅给 forbidden_ids 的学偏样本：期望不命中任何 forbidden
        negative = True
        false_hit = forbidden_hit
        hit = not forbidden_hit
    else:
        negative = False
        false_hit = forbidden_hit
        hit = bool(expected & set(ids[:k])) and not forbidden_hit
    return {
        "expected": expected,
        "forbidden": forbidden,
        "paraphrase": paraphrase,
        "negative": negative,
        "got": ids,
        "rank": rank,
        "hit": hit,
        "hit_at_1": bool(rank == 1) and not forbidden_hit,
        "hit_at_3": bool(rank is not None and rank <= 3) and not forbidden_hit,
        "hit_at_5": bool(rank is not None and rank <= 5) and not forbidden_hit,
        "false_hit": false_hit,
    }


def evaluate_questions(
    store,
    questions,
    *,
    top_k: int = 5,
    snapshot=None,
    min_score: float | None = None,
    threshold_scan=None,
    enabled_skill_keys=None,
) -> dict:
    """执行检索评测（纯函数：只读 store/snapshot，不写库）。

    - ``min_score``: None 用 DEFAULT_MIN_SCORE；0 关闭过滤（调试/阈值扫描）。
    - ``threshold_scan``: 阈值列表；传入时另跑一遍 ``min_score=0`` 原始分数扫描。
    - ``enabled_skill_keys``: 停用技能过滤（None=不过滤）。
    """
    snapshot = snapshot if snapshot is not None else store.scan()
    k = max(1, min(50, int(top_k or 5)))
    fetch_k = max(5, k)
    threshold = (
        float(DEFAULT_MIN_SCORE) if min_score is None else max(0.0, float(min_score))
    )
    items = [q for q in (questions or []) if isinstance(q, dict)]

    def _scope_for(project_dir):
        return store.scope_for_project(project_dir)

    search_kwargs: dict = {}
    if enabled_skill_keys is not None:
        search_kwargs["enabled_skill_keys"] = enabled_skill_keys

    def _item_kwargs(item: dict) -> dict:
        item_enabled = item.get("enabled_skill_keys")
        if item_enabled is None:
            return dict(search_kwargs)
        if isinstance(item_enabled, str):
            item_enabled = [item_enabled]
        kwargs = dict(search_kwargs)
        kwargs["enabled_skill_keys"] = set(item_enabled)
        return kwargs

    details: list[dict] = []
    latencies: list[float] = []
    pos_total = 0
    pos_hits = 0
    pos_hit1 = 0
    pos_hit3 = 0
    pos_hit5 = 0
    rr_sum = 0.0
    para_total = 0
    para_hits = 0
    neg_total = 0
    neg_pass = 0
    false_hits = 0
    false_hit_checks = 0
    for item in items:
        question = str(item.get("question") or "")
        project_scope = (
            _scope_for(item.get("project_dir")) if item.get("project_dir") else None
        )
        t0 = time.perf_counter()
        result = search_nodes(
            snapshot,
            question,
            scopes=default_scopes(project_scope),
            limit=fetch_k,
            offset=0,
            min_score=threshold,
            **_item_kwargs(item),
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(elapsed_ms)
        matches = list(result.get("matches") or [])
        g = _grade(item, matches, k)
        if g["paraphrase"]:
            para_total += 1
            if g["hit_at_5"]:
                para_hits += 1
        elif g["negative"]:
            neg_total += 1
            if g["hit"]:
                neg_pass += 1
        else:
            pos_total += 1
            if g["hit"]:
                pos_hits += 1
            if g["hit_at_1"]:
                pos_hit1 += 1
            if g["hit_at_3"]:
                pos_hit3 += 1
            if g["hit_at_5"]:
                pos_hit5 += 1
            if g["rank"]:
                rr_sum += 1.0 / g["rank"]
        if g["negative"] or g["forbidden"]:
            false_hit_checks += 1
        if g["false_hit"]:
            false_hits += 1
        details.append(
            {
                "question": question,
                "expected": sorted(g["expected"]),
                "forbidden": sorted(g["forbidden"]),
                "negative": g["negative"],
                "paraphrase": g["paraphrase"],
                "got": sorted(g["got"]),
                "top_ids": g["got"],
                "top_titles": [str(m.get("title") or "") for m in matches],
                "top_scores": [round(float(m.get("score") or 0.0), 4) for m in matches],
                "top1_score": round(float(matches[0].get("score") or 0.0), 4)
                if matches
                else 0.0,
                "rank": g["rank"],
                "hit": g["hit"],
                "hit_at_1": g["hit_at_1"],
                "hit_at_3": g["hit_at_3"],
                "hit_at_5": g["hit_at_5"],
                "false_hit": g["false_hit"],
                "latency_ms": round(elapsed_ms, 3),
            }
        )
    summary = {
        "questions": len(details),
        "positive_questions": pos_total,
        "positive_hits": pos_hits,
        "hit_at_k": round(pos_hits / pos_total, 4) if pos_total else None,
        "hit_at_1": round(pos_hit1 / pos_total, 4) if pos_total else None,
        "hit_at_3": round(pos_hit3 / pos_total, 4) if pos_total else None,
        "hit_at_5": round(pos_hit5 / pos_total, 4) if pos_total else None,
        "mrr": round(rr_sum / pos_total, 4) if pos_total else None,
        "paraphrase_questions": para_total,
        "paraphrase_hits": para_hits,
        "paraphrase_hit_at_5": round(para_hits / para_total, 4) if para_total else None,
        "negative_questions": neg_total,
        "negative_passed": neg_pass,
        "false_hits": false_hits,
        "false_hit_checks": false_hit_checks,
        "false_hit_rate": round(false_hits / false_hit_checks, 4)
        if false_hit_checks
        else None,
        "negative_pass_rate": round(neg_pass / neg_total, 4) if neg_total else None,
        "top_k": k,
        "min_score": threshold,
        "latency_ms": {
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
            "max": round(max(latencies), 3) if latencies else 0.0,
            "mean": round(sum(latencies) / len(latencies), 3) if latencies else 0.0,
            "count": len(latencies),
        },
        "details": details,
    }
    if threshold_scan is not None:
        summary["threshold_scan"] = scan_thresholds(
            store,
            items,
            snapshot,
            thresholds=threshold_scan,
            k=k,
            enabled_skill_keys=enabled_skill_keys,
        )
    return summary


def scan_thresholds(
    store,
    questions,
    snapshot,
    *,
    thresholds,
    k: int = 5,
    enabled_skill_keys=None,
) -> list[dict]:
    """阈值扫描：必须先用 min_score=0 取原始分数，再逐档位筛选（修正旧扫描失真）。

    正向口径与负向口径同 evaluate_questions（paraphrase 不计入；false_hit 口径一致）。
    """
    fetch_k = max(5, k)
    search_kwargs: dict = {}
    if enabled_skill_keys is not None:
        search_kwargs["enabled_skill_keys"] = enabled_skill_keys
    rows: list[tuple[dict, list[dict]]] = []
    for item in questions or []:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "")
        project_scope = (
            store.scope_for_project(item.get("project_dir"))
            if item.get("project_dir")
            else None
        )
        item_search_kwargs = dict(search_kwargs)
        item_enabled = item.get("enabled_skill_keys")
        if item_enabled is not None:
            if isinstance(item_enabled, str):
                item_enabled = [item_enabled]
            item_search_kwargs["enabled_skill_keys"] = set(item_enabled)
        raw = search_nodes(
            snapshot,
            question,
            scopes=default_scopes(project_scope),
            limit=fetch_k,
            offset=0,
            min_score=0,
            **item_search_kwargs,
        )
        rows.append((item, list(raw.get("matches") or [])))
    scan: list[dict] = []
    for value in thresholds or ():
        thr = max(0.0, float(value))
        pos_n = pos_hit1 = pos_hit3 = pos_hit5 = 0
        rr_sum = 0.0
        neg_n = neg_false = 0
        for item, raw_matches in rows:
            filtered = [
                m for m in raw_matches if float(m.get("score") or 0.0) >= thr
            ]
            g = _grade(item, filtered, k)
            if g["paraphrase"]:
                continue
            if g["negative"]:
                neg_n += 1
                if g["false_hit"]:
                    neg_false += 1
            else:
                pos_n += 1
                if g["hit_at_1"]:
                    pos_hit1 += 1
                if g["hit_at_3"]:
                    pos_hit3 += 1
                if g["hit_at_5"]:
                    pos_hit5 += 1
                if g["rank"]:
                    rr_sum += 1.0 / g["rank"]
        scan.append(
            {
                "min_score": thr,
                "positive_n": pos_n,
                "positive_hit_at_1": pos_hit1,
                "positive_hit_at_3": pos_hit3,
                "positive_hit_at_5": pos_hit5,
                "mrr": round(rr_sum / pos_n, 4) if pos_n else None,
                "negative_n": neg_n,
                "negative_false_hits": neg_false,
                "false_hit_rate": round(neg_false / neg_n, 4) if neg_n else None,
            }
        )
    return scan


def _parse_thresholds(text: str) -> list[float] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    out: list[float] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(float(part))
        except ValueError:
            continue
    return out or None


def main() -> int:
    parser = argparse.ArgumentParser(description="认知库检索基线（关键词 memory_read 口径）")
    parser.add_argument("--questions", default="", help="问题 JSON 文件路径")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument(
        "--min-score",
        type=float,
        default=None,
        help="最低分门槛（默认 search.DEFAULT_MIN_SCORE；传 0 关闭过滤用于原始分数）",
    )
    parser.add_argument(
        "--thresholds",
        default=",".join(f"{x:g}" for x in DEFAULT_THRESHOLD_SCAN),
        help="阈值扫描档位（逗号分隔；传空串关闭扫描）",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    settings = get_settings()
    store = get_store(settings)
    snapshot = store.scan()

    questions: list[dict] = []
    dataset_meta = {"version": "", "frozen_at": ""}
    if args.questions:
        data = json.loads(Path(args.questions).read_text(encoding="utf-8"))
        questions, dataset_meta = load_questions_payload(data)
    if not questions:
        questions = _builtin_questions(store)

    thresholds = _parse_thresholds(args.thresholds)
    evaluation = evaluate_questions(
        store,
        questions,
        top_k=args.top_k,
        snapshot=snapshot,
        min_score=args.min_score,
        threshold_scan=thresholds,
    )
    # 与 prepare/API 一致的索引预算口径：带真实技能偏好与当前提示词片段
    enabled_names: set[str] = set()
    enabled_skills: list[dict] = []
    fragments: dict = {}
    try:
        from app.db import database as _db
        if not _db.db_ready:
            _db.init_db()
        from app.skills import load_prefs, scan_skills
        from app.prompting import current_prompt_fragments

        _session = _db.SessionLocal()
        try:
            prefs = load_prefs(_session)
            enabled_names = set(prefs.get("enabled") or [])
            scanned = list(scan_skills() or [])
            enabled_skills = [
                s for s in scanned if str(s.get("name") or "") in enabled_names
            ]
            fragments = current_prompt_fragments(_session)
        finally:
            _session.close()
    except Exception:
        pass
    rendered = render_cognition_blocks(
        settings,
        store,
        fragments=fragments,
        enabled_skill_names=enabled_names,
        enabled_skills=enabled_skills,
    )
    methods_chars = int(rendered.get("methods_chars") or 0)
    index_text = str(rendered.get("methods_index") or "")
    index_lines = [ln for ln in index_text.split("\n") if ln.strip()]
    marker = "## 启用技能（未归入原则的）"
    head, tail = index_text.split(marker, 1) if marker in index_text else (index_text, "")
    principle_lines = sum(1 for ln in head.split("\n") if ln.startswith("- "))
    skill_lines = sum(1 for ln in tail.split("\n") if ln.startswith("- "))
    lifecycle = {
        "active": 0,
        "outdated": 0,
        "skill_disabled": 0,
        "archived": 0,
        "proposed_principles": 0,
        "enabled_missing": 0,
    }
    try:
        from app.cognition.digest import SkillDigestService
        from app.db import database as _db_life

        if not _db_life.db_ready:
            _db_life.init_db()
        if _db_life.db_ready and _db_life.SessionLocal is not None:
            _life_session = _db_life.SessionLocal()
            try:
                life = SkillDigestService(settings, store=store).lifecycle_summary(
                    db=_life_session
                )
            finally:
                _life_session.close()
            for key in lifecycle:
                lifecycle[key] = int(life.get(key) or 0)
    except Exception:
        pass
    summary = {
        **evaluation,
        "dataset": dataset_meta,
        "nodes": len(snapshot.nodes),
        "errors": list(snapshot.errors),
        "lifecycle": lifecycle,
        "index": {
            "root_chars": int(rendered.get("root_chars") or 0),
            "methods_chars": methods_chars,
            "methods_index_chars": len(index_text),
            "wrapper_chars": max(0, methods_chars - len(index_text)),
            "index_lines": len(index_lines),
            "avg_line_chars": (
                round(sum(len(ln) for ln in index_lines) / len(index_lines), 1)
                if index_lines
                else 0.0
            ),
            "principle_lines": principle_lines,
            "skill_lines": skill_lines,
            "truncated": bool(rendered.get("truncated")),
            "budget": int(rendered.get("budget") or 0),
        },
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        lat = summary["latency_ms"]
        print(
            f"认知库评测：{summary['questions']} 题（正向 {summary['positive_questions']} / "
            f"负向 {summary['negative_questions']} / 同义改写 {summary['paraphrase_questions']}）；"
            f"hit@1={summary['hit_at_1']} hit@3={summary['hit_at_3']} "
            f"hit@5={summary['hit_at_5']} MRR={summary['mrr']}；"
            f"负向误命中 {summary['false_hits']}/{summary['false_hit_checks']}"
            f"（{summary['false_hit_rate']}）；min_score={summary['min_score']}；"
            f"延迟 p50={lat['p50']}ms p95={lat['p95']}ms；"
            f"节点 {summary['nodes']}，索引 root {summary['index']['root_chars']} + methods "
            f"{summary['index']['methods_chars']}（wrapper {summary['index']['wrapper_chars']} + "
            f"index {summary['index']['methods_index_chars']}，{summary['index']['index_lines']} 行，"
            f"均 {summary['index']['avg_line_chars']} 字）/ 预算 {summary['index']['budget']}"
            f"（截断={summary['index']['truncated']}）；生命周期 active={lifecycle['active']} "
            f"outdated={lifecycle['outdated']} disabled={lifecycle['skill_disabled']} "
            f"archived={lifecycle['archived']} proposed={lifecycle['proposed_principles']} "
            f"missing={lifecycle['enabled_missing']}"
        )
        for row in summary.get("threshold_scan") or []:
            print(
                f"  threshold {row['min_score']:g}: 正向 hit@1={row['positive_hit_at_1']}/"
                f"{row['positive_n']} hit@5={row['positive_hit_at_5']}/{row['positive_n']} "
                f"MRR={row['mrr']} 负向误命中={row['negative_false_hits']}/{row['negative_n']}"
                f" ({row['false_hit_rate']})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

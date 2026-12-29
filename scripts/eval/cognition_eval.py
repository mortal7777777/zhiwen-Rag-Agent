"""认知库检索基线评测（C4）：索引字符预算 + memory_read 关键词搜索命中率/学偏率。

用法（在 rag_knowledge_base/ 任意目录，需后端 DB 可用；只读，不调用模型）：
（默认读取 rag_knowledge_base/data/cognition；COGNITION_DIR / DATA_DIR 可覆盖；
  关键词检索默认最低分门槛 1.5，过滤仅共享泛词的弱误命中）
    python scripts/eval/cognition_eval.py
    python scripts/eval/cognition_eval.py --questions path/to/questions.json --top-k 5
    python scripts/eval/cognition_eval.py --questions scripts/eval/cognition_golden_questions.json
    python scripts/eval/cognition_eval.py --json

questions.json 为对象数组，字段：
- ``question``: 查询文本（必填）
- ``expected_ids``: 正向期望命中的节点 id 列表（golden/独立标注）
- ``forbidden_ids``: 不得命中的节点 id 列表（学偏评测；出现即 false_hit）
- ``expect_empty``: true 表示负向题，返回任何命中都算 false_hit
- ``project_dir``: 可选，模拟当前项目 scope

不提供时使用内置探针（基于当前认知库节点标题 + 一条负向探针构造，仅作冒烟基线）。
``expected_ids`` 为空且无 ``forbidden_ids``/``expect_empty`` 时按负向题处理。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))

from app.cognition.render import render_cognition_blocks  # noqa: E402
from app.cognition.search import default_scopes, search_nodes  # noqa: E402
from app.cognition.store import get_store  # noqa: E402
from app.config import get_settings  # noqa: E402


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


def evaluate_questions(store, questions, *, top_k: int = 5, snapshot=None) -> dict:
    """执行检索评测（纯函数：只读 store/snapshot，不写库）。"""
    snapshot = snapshot if snapshot is not None else store.scan()
    k = max(1, min(50, int(top_k or 5)))
    details: list[dict] = []
    pos_total = 0
    pos_hits = 0
    neg_total = 0
    neg_pass = 0
    false_hits = 0
    false_hit_checks = 0
    for raw in questions or []:
        item = raw if isinstance(raw, dict) else {}
        question = str(item.get("question") or "")
        expected = {str(x) for x in (item.get("expected_ids") or []) if str(x)}
        forbidden = {str(x) for x in (item.get("forbidden_ids") or []) if str(x)}
        project_scope = (
            store.scope_for_project(item.get("project_dir"))
            if item.get("project_dir")
            else None
        )
        result = search_nodes(
            snapshot,
            question,
            scopes=default_scopes(project_scope),
            limit=k,
            offset=0,
        )
        got = {str(m.get("id")) for m in result.get("matches") or []}
        expect_empty = bool(item.get("expect_empty")) or (not expected and not forbidden)
        forbidden_hit = bool(forbidden & got)
        if expect_empty or forbidden:
            false_hit_checks += 1
        if expect_empty:
            negative = True
            false_hit = bool(got)
            hit = not false_hit
        elif not expected:
            # 仅给 forbidden_ids 的学偏样本：期望不命中任何 forbidden
            negative = True
            false_hit = forbidden_hit
            hit = not forbidden_hit
        else:
            negative = False
            false_hit = forbidden_hit
            hit = bool(expected & got) and not forbidden_hit
        if negative:
            neg_total += 1
            if hit:
                neg_pass += 1
        else:
            pos_total += 1
            if hit:
                pos_hits += 1
        if false_hit:
            false_hits += 1
        details.append(
            {
                "question": question,
                "expected": sorted(expected),
                "forbidden": sorted(forbidden),
                "negative": negative,
                "got": sorted(got),
                "hit": hit,
                "false_hit": false_hit,
            }
        )
    return {
        "questions": len(details),
        "positive_questions": pos_total,
        "positive_hits": pos_hits,
        "hit_at_k": round(pos_hits / pos_total, 4) if pos_total else None,
        "negative_questions": neg_total,
        "negative_passed": neg_pass,
        "false_hits": false_hits,
        "false_hit_checks": false_hit_checks,
        "false_hit_rate": round(false_hits / false_hit_checks, 4)
        if false_hit_checks
        else None,
        "negative_pass_rate": round(neg_pass / neg_total, 4) if neg_total else None,
        "top_k": k,
        "details": details,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="认知库检索基线（关键词 memory_read 口径）")
    parser.add_argument("--questions", default="", help="问题 JSON 文件路径")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    settings = get_settings()
    store = get_store(settings)
    snapshot = store.scan()

    questions = []
    if args.questions:
        data = json.loads(Path(args.questions).read_text(encoding="utf-8"))
        if isinstance(data, list):
            questions = data
    if not questions:
        questions = _builtin_questions(store)

    evaluation = evaluate_questions(store, questions, top_k=args.top_k, snapshot=snapshot)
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
    summary = {
        **evaluation,
        "nodes": len(snapshot.nodes),
        "errors": list(snapshot.errors),
        "index": {
            "root_chars": int(rendered.get("root_chars") or 0),
            "methods_chars": int(rendered.get("methods_chars") or 0),
            "truncated": bool(rendered.get("truncated")),
            "budget": int(rendered.get("budget") or 0),
        },
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"认知库评测：{summary['questions']} 题（正向 {summary['positive_questions']} / "
            f"负向 {summary['negative_questions']}）hit@{args.top_k}={summary['hit_at_k']}；"
            f"学偏率 {summary['false_hit_rate']}（false_hits={summary['false_hits']}）；"
            f"节点 {summary['nodes']}，索引 root {summary['index']['root_chars']} + methods "
            f"{summary['index']['methods_chars']} / 预算 {summary['index']['budget']}"
            f"（截断={summary['index']['truncated']}）"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

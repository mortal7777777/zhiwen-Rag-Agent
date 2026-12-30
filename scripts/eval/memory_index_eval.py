"""记忆「索引 + 按需读取」A/B/C 三模式评测（需后端已启动 + 模型 API）。

模式（通过 PUT /settings 临时切换，跑完恢复原值）：
  A：索引关、召回开（基线）
  B：索引开、召回开、read 开（默认配置）
  C：索引开、召回关、read 开

题源：memory_index_questions.json（24 题 = 六类各 3 + 6 条非记忆负例）。
memory 题按 category/style 从真实记忆库选目标记忆，把 {key}/{content} 填进
问题与 rubric；negative 题只看是否误触发 memory_read。
LLM-as-judge 0/1/2 打分；judge 不可用时退化为字符 bigram 重叠率。

阈值（任一不过即打印 FAIL；不自动改默认值）：
  - B 记忆题正确率 ≥ A（最多 1 题回退）
  - 负例误触发 read ≤ 1/6
  - 稳态平均输入 token 增量 ≤ 2,500/请求
  - 预热后 pooled 缓存命中率 ≥ A − 2pp
  - p95 延迟增量 ≤ 800ms
  - C 仅在正确率 ≥ B − 1 且 token 更低时作为后续候选

用法（任意目录）：
    python scripts/eval/memory_index_eval.py [--modes A,B,C] [--limit N] [--no-judge]
        [--repeat N] [--shared-conversation]
默认每题开新会话（避免同一长会话累计 token 主导指标）；需要复现旧的
"单会话连续提问"口径时加 --shared-conversation；--repeat 可对每题重复采样。
报告写入 scratch/memory_index_eval_report.json（gitignored）。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from datetime import datetime
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
BACKEND = EVAL_DIR.parents[1] / "backend"
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(EVAL_DIR))

from evaluate_agent import _get, _post, _load_judge_llm, stream_question  # noqa: E402

QUESTIONS_PATH = EVAL_DIR / "memory_index_questions.json"
REPORT_PATH = ROOT / "scratch" / "memory_index_eval_report.json"

MODES: dict[str, dict] = {
    "A": {"memory_index_enabled": False, "memory_recall_enabled": True},
    "B": {"memory_index_enabled": True, "memory_recall_enabled": True},
    "C": {"memory_index_enabled": True, "memory_recall_enabled": False},
}
MODE_LABELS = {
    "A": "索引关 + 召回开（基线）",
    "B": "索引开 + 召回开 + read（默认）",
    "C": "索引开 + 召回关 + read",
}
_SETTING_KEYS = ("memory_index_enabled", "memory_recall_enabled")
_PUNCT_RE = re.compile(r"[\s，。！？；：、,.!?;:（）()「」『』\"'“”‘’·—\\/\-]+")


# ---------------- 记忆库（独立进程直连，选目标记忆） ----------------


def _load_memories() -> list[dict]:
    """读生效记忆（与召回同一仓储口径）；失败返回空列表。"""
    try:
        from run import load_local_env

        load_local_env()
        import app.db.database as db_mod
        from app.db import repository as repo
        from app.runtime_config import load_overrides

        db_mod.init_db()
        if db_mod.SessionLocal is None:
            return []
        session = db_mod.SessionLocal()
        try:
            load_overrides(session)
            return repo.list_memories(session, limit=2000, order="created")
        finally:
            session.close()
    except Exception as exc:  # noqa: BLE001 - 评测脚本给出可读原因即可
        print(f"!! 读取记忆库失败（memory 题将无法生成）：{exc}")
        return []


def _key_of(content: str, chars: int = 8) -> str:
    """从正文取一个必然出现在原文里的检索词（最长片段的前 8 字）。"""
    segments = [seg for seg in _PUNCT_RE.split(str(content or "")) if seg]
    if not segments:
        return str(content or "")[:chars]
    best = max(segments, key=len)
    return best[:chars]


def _materialize(probe: dict, memories: list[dict], preview_text: str) -> dict | None:
    """按 style 选目标记忆并填充问题/rubric；不可测返回 None（跳过）。"""
    if probe.get("type") != "memory":
        return {**probe, "skipped": False}
    category = probe["category"]
    style = probe["style"]
    rows = [
        m for m in memories if str(m.get("category") or "other") == category
    ]
    if style == "detail":
        rows = [m for m in rows if len(str(m.get("content") or "")) >= 40]
        rows.sort(key=lambda m: len(str(m.get("content") or "")), reverse=True)
    else:
        rows = [m for m in rows if len(str(m.get("content") or "")) >= 8]
        rows.sort(key=lambda m: str(m.get("created_at") or ""), reverse=True)
    if style == "index_hidden":
        if not (preview_text or "").strip():
            return {
                **probe,
                "skipped": True,
                "skip_reason": "索引未启用或为空，无法测「截断后搜索」",
            }
        rows = [
            m
            for m in rows
            if f"#{m.get('id')}]" not in (preview_text or "")
        ]
    if not rows:
        return {
            **probe,
            "skipped": True,
            "skip_reason": f"没有满足条件（{category}/{style}）的生效记忆",
        }
    target = rows[0]
    content = str(target.get("content") or "")
    old = rows[1] if len(rows) > 1 else {}
    old_content = str(old.get("content") or "") if old else "（无更旧记录）"
    values = {
        "key": _key_of(content),
        "content": content,
        "old_content": old_content,
    }

    class _Safe(dict):
        def __missing__(self, _key):  # noqa: D401 - format_map 兜底
            return ""

    question = str(probe.get("question") or "").format_map(_Safe(values))
    rubric = str(probe.get("rubric") or "").format_map(_Safe(values))
    return {
        **probe,
        "question": question,
        "rubric": rubric,
        "target_id": target.get("id"),
        "target_category": category,
        "target_content": content,
        "in_index": f"#{target.get('id')}]" in (preview_text or ""),
        "skipped": False,
    }


# ---------------- 判分 ----------------


def _bigrams(text: str) -> set[str]:
    clean = _PUNCT_RE.sub("", str(text or ""))
    return {clean[i : i + 2] for i in range(max(0, len(clean) - 1))}


def _overlap_score(answer: str, target: str) -> int:
    """judge 不可用时的兜底：目标记忆的字符 bigram 覆盖率。"""
    grams = _bigrams(target)
    if not grams:
        return 0
    hit = len(grams & _bigrams(answer)) / len(grams)
    if hit >= 0.5:
        return 2
    if hit >= 0.25:
        return 1
    return 0


_JUDGE_PROMPT = """你是严格的长期记忆评测裁判。判断回答是否体现了目标记忆中的事实。

问题：{question}

目标记忆（期望回答体现的事实，允许同义改写）：
{target}

Agent 的回答：
{answer}

评分：
- 2 分：回答了目标记忆的关键事实，无歪曲；
- 1 分：部分正确/信息不完整，但没有把旧信息或无关内容当现状；
- 0 分：未回答、答错、答非所问，或把旧说法/无关内容当现状。

只输出 JSON：{{"score": 0|1|2, "reason": "一句话理由"}}"""


def _judge_memory(judge, question: str, target: str, answer: str) -> tuple[int | None, str]:
    if judge is None:
        return _overlap_score(answer, target), "（bigram 兜底评分）"
    prompt = _JUDGE_PROMPT.format(
        question=question[:400], target=target[:1200], answer=str(answer or "")[:2000]
    )
    try:
        text = judge.invoke(prompt).content
        if isinstance(text, list):
            text = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in text
            )
        data = json.loads(str(text).strip().strip("`").removeprefix("json"))
        score = int(data.get("score"))
        if score not in (0, 1, 2):
            return None, "judge 分数越界"
        return score, str(data.get("reason") or "")
    except Exception as exc:  # noqa: BLE001 - 单题判分失败不应中断评测
        return None, f"judge 失败：{str(exc)[:120]}"


# ---------------- 单模式执行 ----------------


def _preview() -> dict:
    try:
        return _get("/memories/index/preview")
    except Exception as exc:  # noqa: BLE001
        print(f"!! 索引预览失败：{exc}")
        return {}


def _run_mode(
    mode: str,
    probes: list[dict],
    judge,
    memories: list[dict],
    repeat: int = 1,
    shared_conversation: bool = False,
) -> dict:
    _post("/settings", {"updates": MODES[mode]}, method="PUT")
    preview = _preview()
    print(
        f"\n=== 模式 {mode}：{MODE_LABELS[mode]}"
        f"（索引 {preview.get('shown', 0)}/{preview.get('total', 0)} 条，"
        f"{preview.get('tokens', 0)} tokens；"
        f"{'单会话连续' if shared_conversation else '每题新会话'}，repeat={repeat}）===",
        flush=True,
    )
    conversation_id = None
    results: list[dict] = []
    for probe in probes:
        item = _materialize(probe, memories, preview.get("text") or "")
        if item is None or item.get("skipped"):
            reason = (item or {}).get("skip_reason", "不可测")
            print(f"[{probe['id']}] 跳过：{reason}", flush=True)
            results.append(
                {**probe, "skipped": True, "skip_reason": reason, "probe_id": probe["id"]}
            )
            continue
        question = item["question"]
        for run_index in range(repeat):
            row_id = item["id"] if repeat == 1 else f"{item['id']}#{run_index + 1}"
            if not shared_conversation:
                conversation_id = None
            print(f"[{row_id}] {question[:44]}…", flush=True)
            try:
                info = stream_question(question, "auto", conversation_id=conversation_id)
            except Exception as exc:  # noqa: BLE001
                info = {"error": str(exc)}
                print(f"  !! 请求失败：{exc}", flush=True)
            if shared_conversation:
                conversation_id = info.get("conversation_id") or conversation_id
            tools = [t.get("name") for t in (info.get("tools") or [])]
            read_called = "memory_read" in tools
            run = info.get("run") or {}
            usage = run.get("token_usage") or {}
            row = {
                "id": row_id,
                "probe_id": item["id"],
                "repeat": run_index + 1,
                "type": item.get("type"),
                "category": item.get("category"),
                "style": item.get("style"),
                "question": question,
                "target_id": item.get("target_id"),
                "target_category": item.get("target_category"),
                "in_index": item.get("in_index"),
                "skipped": False,
                "answer": info.get("answer") or "",
                "tools": tools,
                "read_called": read_called,
                "latency_ms": info.get("latency_ms"),
                "error": info.get("error"),
                "prompt_tokens": usage.get("prompt_tokens"),
                "cache_hit_tokens": usage.get("cache_hit_tokens"),
                "cache_miss_tokens": usage.get("cache_miss_tokens"),
                "memory_index": usage.get("memory_index"),
            }
            if item.get("type") == "memory":
                score, reason = _judge_memory(
                    judge, question, item.get("target_content") or "", row["answer"]
                )
                row["score"] = score
                row["reason"] = reason
            else:
                row["score"] = None
                row["reason"] = "负例：只统计是否误触发 memory_read"
            results.append(row)
            score_text = "-" if row["score"] is None else str(row["score"])
            print(
                f"  score={score_text} read={read_called} "
                f"latency={row['latency_ms']}ms tokens={row['prompt_tokens']}",
                flush=True,
            )
    return _aggregate(mode, results)


def _aggregate(mode: str, results: list[dict]) -> dict:
    memory = [
        r
        for r in results
        if r.get("type") == "memory" and not r.get("skipped") and r.get("score") is not None
    ]
    negatives = [r for r in results if r.get("type") == "negative" and not r.get("skipped")]
    skipped = [r for r in results if r.get("skipped")]
    correct = sum(1 for r in memory if int(r["score"]) >= 1)
    # 稳态：每模式前 2 题是预热（首轮建缓存 + 索引首次注入）
    steady = [r for r in results if not r.get("skipped")][2:]
    token_values = [
        int(r.get("prompt_tokens") or 0)
        for r in steady
        if r.get("prompt_tokens") is not None
    ]
    hits = sum(int(r.get("cache_hit_tokens") or 0) for r in steady)
    misses = sum(int(r.get("cache_miss_tokens") or 0) for r in steady)
    latencies = sorted(
        r["latency_ms"] for r in steady if r.get("latency_ms") is not None
    )
    p95 = latencies[max(0, math.ceil(len(latencies) * 0.95) - 1)] if latencies else None
    return {
        "mode": mode,
        "label": MODE_LABELS[mode],
        "memory_questions": len(memory),
        "memory_correct": correct,
        "memory_accuracy": round(correct / len(memory), 3) if memory else None,
        "negative_questions": len(negatives),
        "negative_misfire": sum(1 for r in negatives if r.get("read_called")),
        "skipped_questions": len(skipped),
        "skipped_ids": [str(r.get("probe_id") or r.get("id")) for r in skipped],
        "avg_prompt_tokens_steady": round(sum(token_values) / len(token_values))
        if token_values
        else None,
        "cache_hit_rate": round(hits / (hits + misses), 4) if (hits + misses) else None,
        "p95_latency_ms": p95,
        "results": results,
    }


# ---------------- 阈值判定 ----------------


def _measured(mode_data: dict | None) -> dict[str, dict]:
    """该模式下实际判到分的 memory 题（id → 结果）。"""
    if not mode_data:
        return {}
    return {
        row["id"]: row
        for row in mode_data.get("results") or []
        if row.get("type") == "memory"
        and not row.get("skipped")
        and row.get("score") is not None
    }


def _evaluate_thresholds(modes: dict[str, dict]) -> list[tuple[str, bool, str]]:
    a, b, c = modes.get("A"), modes.get("B"), modes.get("C")
    checks: list[tuple[str, bool, str]] = []
    if a and b:
        a_by, b_by = _measured(a), _measured(b)
        common = sorted(set(a_by) & set(b_by))
        regressions = sum(
            1
            for qid in common
            if int(b_by[qid]["score"]) < int(a_by[qid]["score"])
        )
        checks.append(
            (
                "B 记忆题正确率 ≥ A（同题按 0/1/2 配对，最多 1 题回退）",
                regressions <= 1,
                f"A {a['memory_correct']}/{a['memory_questions']} → "
                f"B {b['memory_correct']}/{b['memory_questions']}；"
                f"同题 {len(common)} 条、回退 {regressions} 条",
            )
        )
        checks.append(
            (
                "负例误触发 memory_read ≤ 1/6",
                b["negative_misfire"] <= 1,
                f"B 误触发 {b['negative_misfire']}/{b['negative_questions']}",
            )
        )
        if (
            a["avg_prompt_tokens_steady"] is not None
            and b["avg_prompt_tokens_steady"] is not None
        ):
            delta = b["avg_prompt_tokens_steady"] - a["avg_prompt_tokens_steady"]
            checks.append(
                (
                    "稳态平均输入 token 增量 ≤ 2,500/请求",
                    delta <= 2500,
                    f"{delta:+.0f} tokens/请求",
                )
            )
        if a["cache_hit_rate"] is not None and b["cache_hit_rate"] is not None:
            delta_pp = (b["cache_hit_rate"] - a["cache_hit_rate"]) * 100
            checks.append(
                (
                    "预热后 pooled 缓存命中率 ≥ A - 2pp",
                    delta_pp >= -2,
                    f"{delta_pp:+.1f}pp",
                )
            )
        if a["p95_latency_ms"] is not None and b["p95_latency_ms"] is not None:
            delta_ms = b["p95_latency_ms"] - a["p95_latency_ms"]
            checks.append(
                (
                    "p95 延迟增量 ≤ 800ms",
                    delta_ms <= 800,
                    f"{delta_ms:+.0f}ms",
                )
            )
    if b and c:
        candidate = (
            c["memory_correct"] >= b["memory_correct"] - 1
            and c["avg_prompt_tokens_steady"] is not None
            and b["avg_prompt_tokens_steady"] is not None
            and c["avg_prompt_tokens_steady"] < b["avg_prompt_tokens_steady"]
        )
        checks.append(
            (
                "C 可作为召回关闭候选（正确率 ≥ B−1 且 token 更低）",
                True,
                "是" if candidate else "否（保留召回作为默认）",
            )
        )
    return checks


# ---------------- 主流程 ----------------


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--modes", default="A,B,C", help="默认 A,B,C")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 题（调试）")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument(
        "--repeat", type=int, default=1, help="每题重复采样次数（默认 1）"
    )
    parser.add_argument(
        "--shared-conversation",
        action="store_true",
        help="复现旧口径：整模式共用同一个会话连续提问（默认每题新会话）",
    )
    args = parser.parse_args()
    repeat = max(1, int(args.repeat or 1))

    probes = json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))["questions"]
    if args.limit:
        probes = probes[: args.limit]
    memories = _load_memories()
    print(f"生效记忆 {len(memories)} 条，题 {len(probes)} 个", flush=True)
    if not memories:
        print("!! 记忆库为空，无法评测 memory 题；请先在对话里积累记忆", flush=True)
        sys.exit(2)

    original = {
        key: _get("/settings").get("editable", {}).get(key) for key in _SETTING_KEYS
    }
    judge = None
    if not args.no_judge:
        try:
            judge = _load_judge_llm()
            print("LLM-as-judge 已就绪", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"!! judge 不可用（使用 bigram 兜底）：{exc}", flush=True)

    modes: dict[str, dict] = {}
    try:
        for mode in [m.strip().upper() for m in args.modes.split(",") if m.strip()]:
            if mode not in MODES:
                print(f"!! 未知模式 {mode}，跳过")
                continue
            modes[mode] = _run_mode(
                mode,
                probes,
                judge,
                memories,
                repeat=repeat,
                shared_conversation=bool(args.shared_conversation),
            )
    finally:
        _post(
            "/settings",
            {"updates": {k: v for k, v in original.items() if v is not None}},
            method="PUT",
        )
        print("\n已恢复原设置：", original, flush=True)

    report = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "question_file": str(QUESTIONS_PATH),
        "methodology": {
            "fresh_conversation_per_question": not bool(args.shared_conversation),
            "repeat": repeat,
        },
        "modes": {
            mode: {k: v for k, v in data.items() if k != "results"}
            for mode, data in modes.items()
        },
        "details": {mode: data["results"] for mode, data in modes.items()},
        "thresholds": [
            {"name": name, "pass": ok, "detail": detail}
            for name, ok, detail in _evaluate_thresholds(modes)
        ],
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n===== 汇总 =====")
    for mode, data in modes.items():
        print(
            f"{mode}: 正确 {data['memory_correct']}/{data['memory_questions']}，"
            f"负例误触发 {data['negative_misfire']}/{data['negative_questions']}，"
            f"跳过 {data.get('skipped_questions', 0)} 题，"
            f"稳态输入 {data['avg_prompt_tokens_steady']} tokens/请求，"
            f"缓存命中率 {data['cache_hit_rate']}，"
            f"p95 {data['p95_latency_ms']}ms"
        )
    print("\n----- 阈值 -----")
    failed = 0
    for check in report["thresholds"]:
        status = "PASS" if check["pass"] else "FAIL"
        if not check["pass"]:
            failed += 1
        print(f"{status}  {check['name']}（{check['detail']}）")
    print(f"\n报告已写入：{REPORT_PATH}")
    if failed:
        print(
            "有阈值未通过：按方案把 memory_index_enabled 默认改为 false，"
            "并在报告中记录以上数据。"
        )
        sys.exit(1)


if __name__ == "__main__":
    main()

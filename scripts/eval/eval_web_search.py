"""联网搜索评测脚本：固定查询集 + 各 provider 延迟/条数/相关率/高可信占比/失败率。

用法（任意目录，独立进程，不依赖后端/OpenSearch；需要网络与对应 API Key）：

    python scripts/eval/eval_web_search.py
    python scripts/eval/eval_web_search.py --providers exa,duckduckgo --limit 2
    python scripts/eval/eval_web_search.py --query "2026年12月 AI 大模型 发布"
    python scripts/eval/eval_web_search.py --labeled      # 只跑域名标注集误标率

默认查询集覆盖：中考事实 / 近期新闻 / 英文技术 / 中文技术 / 冷门长尾。
注意：会真实请求各搜索供应商；一个 provider 全部失败不会中断脚本。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

QUERIES: list[dict] = [
    {"category": "中考事实", "query": "2026年 中考 数学 代入排除法 题型"},
    {"category": "中考事实", "query": "中华人民共和国义务教育法 最新修订 施行时间"},
    {"category": "近期新闻", "query": "2026年12月 AI 大模型 发布 重要新闻"},
    {"category": "近期新闻", "query": "DeepSeek V4.1 Flash 发布"},
    {"category": "英文技术", "query": "PyTorch 2.9 release notes"},
    {"category": "英文技术", "query": "Python free-threading 3.13 3.14 documentation"},
    {"category": "中文技术", "query": "RAG 检索增强生成 原理 混合检索 重排"},
    {"category": "中文技术", "query": "FastAPI 依赖注入 生命周期 startup shutdown"},
    {"category": "冷门长尾", "query": "zhiwen RAG 个人知识库 知问"},
    {"category": "冷门长尾", "query": "rare Rust crate async trait object stable 2026"},
]

_STOP_TERMS = {
    "什么",
    "怎么",
    "如何",
    "哪些",
    "最新",
    "新闻",
    "发布",
    "重要",
    "the",
    "and",
    "for",
    "with",
    "2026",
}


def _query_terms(text: str) -> set[str]:
    s = str(text or "").lower()
    terms = {t for t in re.findall(r"[a-z0-9]{2,}", s) if t not in _STOP_TERMS}
    for seg in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(seg) <= 2:
            if seg not in _STOP_TERMS:
                terms.add(seg)
        else:
            for i in range(len(seg) - 1):
                bigram = seg[i : i + 2]
                if bigram not in _STOP_TERMS:
                    terms.add(bigram)
    return terms


def _relevance_rate(query: str, results: list[dict]) -> float:
    if not results:
        return 0.0
    terms = _query_terms(query)
    if not terms:
        return 0.0
    hit = 0
    for item in results:
        hay = f"{item.get('title', '')} {item.get('snippet', '')}".lower()
        if any(term in hay for term in terms):
            hit += 1
    return hit / len(results)


def _load_settings_and_options():
    try:
        from run import load_local_env

        load_local_env()
    except Exception:
        pass
    from app.agent.tools.web_search import web_search_options_from_settings
    from app.config import get_settings

    settings = get_settings()
    return settings, web_search_options_from_settings(settings)


def run_labeled() -> int:
    from app.agent.tools.web_quality import assess_credibility, parse_domain_rules

    path = Path(__file__).with_name("web_search_labeled.json")
    items = json.loads(path.read_text(encoding="utf-8"))
    rules = parse_domain_rules("")
    wrong = []
    for item in items:
        cred = assess_credibility(item["url"], rules)["credibility"]
        if cred != item["expected_credibility"]:
            wrong.append({"url": item["url"], "expected": item["expected_credibility"], "got": cred})
    rate = len(wrong) / max(1, len(items))
    print(f"labeled_set: {len(items)} 条, 误标 {len(wrong)} 条, 误标率 {rate:.2%}")
    for row in wrong[:10]:
        print("  ", row)
    return 0 if rate <= 0.05 else 1


def run_eval(providers: list[str], limit: int, only_query: str = "") -> int:
    from app.agent.tools.web_search import execute_web_search

    settings, opts = _load_settings_and_options()
    queries = list(QUERIES)
    if only_query:
        queries = [{"category": "自定义", "query": only_query}]
    if limit > 0:
        queries = queries[:limit]
    summary: dict[str, dict] = {}
    for provider in providers:
        rows = []
        for item in queries:
            query = item["query"]
            started = time.perf_counter()
            result = execute_web_search(
                query,
                provider,
                getattr(settings, "tavily_api_key", "") or "",
                int(getattr(settings, "web_search_max_results", 6) or 6),
                opts["searxng_base_url"],
                opts["searxng_engines"],
                exa_api_key=opts["exa_api_key"],
                provider_chain="",  # 评测单个供应商，不让降级链掩盖主源质量
                language=opts["language"],
                snippet_budget=opts["snippet_budget"],
                max_per_domain=opts["max_per_domain"],
                domain_rules=opts["domain_rules"],
            )
            elapsed = int((time.perf_counter() - started) * 1000)
            results = result.get("results") or []
            creds = [r.get("credibility") or "unknown" for r in results]
            rows.append(
                {
                    "category": item["category"],
                    "query": query,
                    "ok": not result.get("error"),
                    "error": result.get("error") or "",
                    "elapsed_ms": elapsed,
                    "count": len(results),
                    "relevant_rate": round(_relevance_rate(query, results), 3),
                    "high_ratio": round(creds.count("high") / len(results), 3) if results else 0.0,
                    "unknown_ratio": round(creds.count("unknown") / len(results), 3) if results else 0.0,
                    "low_ratio": round(creds.count("low") / len(results), 3) if results else 0.0,
                    "snippet_chars": sum(len(r.get("snippet") or "") for r in results),
                }
            )
        ok_rows = [r for r in rows if r["ok"]]
        total_results = sum(r["count"] for r in ok_rows)
        summary[provider] = {
            "queries": len(rows),
            "success": len(ok_rows),
            "failure_rate": round(1 - len(ok_rows) / max(1, len(rows)), 3),
            "avg_latency_ms": int(sum(r["elapsed_ms"] for r in ok_rows) / max(1, len(ok_rows))),
            "avg_count": round(total_results / max(1, len(ok_rows)), 2),
            "relevant_rate": round(
                sum(r["relevant_rate"] * r["count"] for r in ok_rows) / max(1, total_results), 3
            ),
            "high_ratio": round(
                sum(r["high_ratio"] * r["count"] for r in ok_rows) / max(1, total_results), 3
            ),
            "unknown_ratio": round(
                sum(r["unknown_ratio"] * r["count"] for r in ok_rows) / max(1, total_results), 3
            ),
            "low_ratio": round(
                sum(r["low_ratio"] * r["count"] for r in ok_rows) / max(1, total_results), 3
            ),
            "avg_snippet_chars": round(
                sum(r["snippet_chars"] for r in ok_rows) / max(1, total_results), 1
            ),
            "errors": sorted({r["error"] for r in rows if not r["ok"]})[:3],
        }
        print(f"\n=== {provider} ===")
        for row in rows:
            status = "ok" if row["ok"] else f"FAIL({row['error'][:60]})"
            print(
                f"[{row['category']}] {row['query']} -> {status} "
                f"{row['elapsed_ms']}ms, {row['count']} 条, "
                f"相关 {row['relevant_rate']:.0%}, high {row['high_ratio']:.0%}"
            )
    print("\n=== Summary ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all(v["success"] > 0 for v in summary.values()) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="联网搜索 provider 质量评测")
    parser.add_argument("--providers", default="exa,duckduckgo", help="逗号分隔的 provider")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条查询（0=全部）")
    parser.add_argument("--query", default="", help="只跑指定单条查询")
    parser.add_argument("--labeled", action="store_true", help="只检查域名标注集误标率")
    args = parser.parse_args()
    if args.labeled:
        return run_labeled()
    providers = [
        p.strip().lower()
        for p in str(args.providers).replace("，", ",").split(",")
        if p.strip()
    ]
    return run_eval(providers, max(0, args.limit), args.query)


if __name__ == "__main__":
    raise SystemExit(main())

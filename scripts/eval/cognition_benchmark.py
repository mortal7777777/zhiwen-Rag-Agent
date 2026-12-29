"""认知库检索规模基准（A3/A1；手动运行，不进 CI 硬门禁）。

以合成节点（现有 digest 变体或内置模板，覆盖 1k/5k）测量关键词检索延迟与内存占用：

    python scripts/eval/cognition_benchmark.py --sizes 1000,5000 --queries 30
    python scripts/eval/cognition_benchmark.py --min-score 0 --json

口径：单次 search_nodes 调用耗时（ms）+ tracemalloc 峰值；不调用任何模型/DB 写入。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))

from app.cognition.search import DEFAULT_MIN_SCORE, search_nodes  # noqa: E402

_TOPICS = [
    ("Python 单元测试与 TDD", "测试驱动开发：先写测试并观察失败，再写最小实现，最后重构。", "写代码测试"),
    ("Vue 3 组件设计模式", "组合式 API、composable 复用逻辑、props 与 emits 契约。", "前端开发"),
    ("数据库迁移安全原则", "版本化迁移、前向演进、大表变更与回填分离。", "数据库变更"),
    ("Docker 容器隔离与最小权限", "多阶段构建、非 root、只读文件系统、能力裁剪。", "容器部署"),
    ("REST API 契约设计", "资源化命名、语义化状态码、分页过滤排序约定。", "接口设计"),
    ("Git 协作工作流", "分支策略、提交规范、合并前整理本地历史。", "版本控制"),
    ("调试与根因分析", "先定位根因再修复，假设验证与最小复现。", "疑难排查"),
    ("文档写作与去 AI 味", "删套话、补具体细节、节奏变化与真实立场。", "文本润色"),
    ("PDF 解析与 OCR", "文本层优先、扫描件走 OCR、页级缓存。", "文档处理"),
    ("安全审查清单", "密钥只从环境变量读取、输入白名单校验、参数化查询。", "安全审计"),
]


def _build_snapshot(size: int, seed: int = 7):
    rng = random.Random(seed)
    nodes: dict[str, dict] = {}
    for i in range(size):
        title, content, when = _TOPICS[i % len(_TOPICS)]
        suffix = f"变体{i % 97}"
        nid = f"digest-{i:08x}"
        nodes[nid] = {
            "id": nid,
            "type": "skill_digest",
            "title": f"{title}（{suffix}）",
            "content": f"{content} 补充示例 {rng.randint(100, 999)}。",
            "when_to_use": when,
            "context": "合成基准",
            "summary": content[:24],
            "applicable_when": when,
            "skill_name": f"skill-{i}",
            "scope": "global",
            "status": "active",
            "provenance": "external",
            "origin": "bench",
        }
    return SimpleNamespace(nodes=nodes)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, min(len(ordered), math.ceil(pct / 100.0 * len(ordered))))
    return round(ordered[rank - 1], 3)


def _queries(n: int) -> list[str]:
    base = [
        "怎么写单元测试更可靠",
        "Vue 组件怎么复用逻辑",
        "数据库迁移有什么注意事项",
        "容器安全最小权限怎么做",
        "REST 接口状态码怎么设计",
        "git 分支和提交规范",
        "线上故障如何根因分析",
        "文章润色去掉套话",
        "扫描 PDF 提取文本",
        "上线前安全审查清单",
    ]
    out = []
    while len(out) < n:
        out.append(base[len(out) % len(base)])
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="认知库关键词检索规模基准（手动）")
    parser.add_argument("--sizes", default="1000,5000", help="节点规模，逗号分隔")
    parser.add_argument("--queries", type=int, default=30, help="每规模查询次数")
    parser.add_argument("--min-score", type=float, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    sizes = [int(x) for x in args.sizes.split(",") if x.strip()]
    min_score = DEFAULT_MIN_SCORE if args.min_score is None else args.min_score
    queries = _queries(max(1, args.queries))
    results = []
    for size in sizes:
        tracemalloc.start()
        snap = _build_snapshot(size)
        _cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        # 预热一次：首次调用含 BM25 索引缓存构建（一次性开销，单独计时/计内存）
        tracemalloc.start()
        t_first = time.perf_counter()
        search_nodes(snap, queries[0], limit=20, min_score=min_score)
        first_call_ms = round((time.perf_counter() - t_first) * 1000.0, 3)
        index_cur, _index_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        latencies: list[float] = []
        hit_total = 0
        for q in queries:
            t0 = time.perf_counter()
            res = search_nodes(snap, q, limit=20, min_score=min_score)
            latencies.append((time.perf_counter() - t0) * 1000.0)
            hit_total += int(res.get("total") or 0)
        results.append(
            {
                "nodes": size,
                "queries": len(queries),
                "min_score": min_score,
                "first_call_ms": first_call_ms,
                "p50_ms": _percentile(latencies, 50),
                "p95_ms": _percentile(latencies, 95),
                "max_ms": round(max(latencies), 3),
                "mean_ms": round(sum(latencies) / len(latencies), 3),
                "avg_hits": round(hit_total / len(queries), 2),
                "snapshot_peak_mb": round(peak / (1024 * 1024), 2),
                "index_cache_mb": round(index_cur / (1024 * 1024), 2),
            }
        )
    if args.json:
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
    else:
        for row in results:
            print(
                f"nodes={row['nodes']:>5} queries={row['queries']} p50={row['p50_ms']}ms "
                f"p95={row['p95_ms']}ms max={row['max_ms']}ms first_call={row['first_call_ms']}ms "
                f"avg_hits={row['avg_hits']} snapshot_peak={row['snapshot_peak_mb']}MB "
                f"index_cache={row['index_cache_mb']}MB"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

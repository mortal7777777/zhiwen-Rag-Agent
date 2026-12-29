"""认知库派生检索：内存关键词索引（CJK 二元组 + ASCII 词）+ 语义兜底。

- 默认过滤：``status in (active, stale)``（stale 标记）；scope 默认由调用方传
  ``{"global", "task:*", "project:<当前>}``（``task:*`` 是跨项目通用范围，
  不是项目隔离范围；项目隔离只针对 ``project:*``）；
- 分词：CJK 连续串取 bigram（单字保留 unigram），ASCII 大小写归一按非字母数字切分；
- 打分：标题 3 / when_to_use·context 2 / 正文 1 / id 精确命中加权，确定性排序
  ``(-score, id)``；无随机、无模型；
- 语义兜底只在关键词 0 命中且开关开启时由调用方触发，embedding 失败静默；
- 最低分门槛 ``DEFAULT_MIN_SCORE=1.5``：过滤仅共享单个泛化二元组的弱误命中，
  传 ``min_score=0`` 可关闭（评测/调试用）。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Iterable

from .schema import norm_name

logger = logging.getLogger(__name__)

SEMANTIC_FALLBACK_TIMEOUT_S = 2.0
DEFAULT_MIN_SCORE = 1.5

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RE = re.compile(r"[a-z0-9]+")
_HEADER_SNIPPET = 140


def tokenize(text: str) -> list[str]:
    raw = str(text or "").lower()
    tokens: list[str] = []
    for run in _CJK_RE.findall(raw):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    for word in _ASCII_RE.findall(raw):
        if len(word) >= 2 or not _CJK_RE.search(raw):
            tokens.append(word)
    return tokens


def _node_texts(node: dict) -> dict[str, str]:
    return {
        "title": str(node.get("title") or ""),
        "when": " ".join(
            str(node.get(k) or "")
            for k in ("when_to_use", "context", "applicable_when", "summary")
        ),
        "content": " ".join(
            str(node.get(k) or "")
            for k in (
                "content",
                "not_applicable",
                "preconditions",
                "cautions",
                "conflicts",
                "steps_digest",
                "skill_name",
            )
        ),
    }


def _field_weights(node: dict) -> dict[str, int]:
    return {"title": 3, "when": 2, "content": 1}


def score_node(node: dict, query_tokens: list[str]) -> float:
    """BM25 风格但简化：字段权重 × 查询词出现比例 + 标题完全包含加成。"""
    if not query_tokens:
        return 0.0
    fields = _node_texts(node)
    weights = _field_weights(node)
    field_tokens = {k: set(tokenize(v)) for k, v in fields.items()}
    weights_map: dict[str, int] = {}
    for key, toks in field_tokens.items():
        for t in toks:
            weights_map[t] = max(weights_map.get(t, 0), weights[key])
    score = 0.0
    matched = 0
    for token in set(query_tokens):
        w = weights_map.get(token, 0)
        if w:
            matched += 1
            score += w
    if not matched:
        return 0.0
    # 覆盖比例（查询词命中越多越高）+ 命中词权重
    score = score * (0.5 + matched / max(1, len(set(query_tokens))))
    title = fields["title"].lower()
    q_clean = "".join(query_tokens).lower()
    if q_clean and q_clean in title:
        score += 2.0
    return round(score, 4)


def _scope_allowed(node_scope: str, scopes: set[str] | None) -> bool:
    if scopes is None:
        return True
    if "all" in scopes or "*" in scopes:
        return True
    if node_scope in scopes:
        return True
    if node_scope.startswith("task:") and "task:*" in scopes:
        return True
    return False


def default_scopes(project_scope: str | None) -> set[str]:
    """默认检索范围：global + task:*（跨项目通用）+ 当前项目 scope。"""
    scopes = {"global", "task:*"}
    if project_scope:
        scopes.add(project_scope)
    return scopes


def _snippet(node: dict, query_tokens: list[str]) -> str:
    text = " ".join(str(node.get("content") or "").split())
    if not text:
        text = " ".join(str(node.get("when_to_use") or node.get("context") or "").split())
    if len(text) <= _HEADER_SNIPPET:
        return text
    lower = text.lower()
    for token in query_tokens:
        pos = lower.find(token)
        if pos >= 0:
            start = max(0, pos - 40)
            end = min(len(text), start + _HEADER_SNIPPET)
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(text) else ""
            return prefix + text[start:end] + suffix
    return text[:_HEADER_SNIPPET] + "…"


def _normalized_enabled_keys(enabled_skill_keys) -> set[str] | None:
    """None 表示不过滤；否则归一化为 norm_name 集合（空集合 = 没有启用技能）。"""
    if enabled_skill_keys is None:
        return None
    return {
        norm_name(str(key))
        for key in enabled_skill_keys
        if norm_name(str(key))
    }


def _skill_digest_allowed(node: dict, enabled_keys: set[str] | None) -> bool:
    if enabled_keys is None or node.get("type") != "skill_digest":
        return True
    return norm_name(str(node.get("skill_name") or "")) in enabled_keys


def search_nodes(
    snapshot,
    query: str,
    *,
    scopes: Iterable[str] | None = None,
    types: Iterable[str] | None = None,
    statuses: Iterable[str] = ("active", "stale"),
    limit: int = 20,
    offset: int = 0,
    min_score: float | None = DEFAULT_MIN_SCORE,
    enabled_skill_keys: Iterable[str] | None = None,
) -> dict:
    """关键词检索；返回 {matches,total,truncated,limit,offset,query}。

    低于 ``min_score``（默认 1.5）的弱命中直接丢弃，避免无关问句仅共享
    一个泛词二元组时也返回结果；传 0/None 可关闭过滤。
    ``enabled_skill_keys`` 非 None 时过滤对应技能未启用的 ``skill_digest``
    节点（按 ``norm_name(skill_name)`` 比对；非 digest 类型不受影响）；
    分页与 total 在过滤后计算。
    """
    threshold = max(0.0, float(min_score)) if min_score is not None else 0.0
    query_tokens = tokenize(query)
    scope_set = set(scopes) if scopes is not None and not isinstance(scopes, str) else (
        {scopes} if isinstance(scopes, str) else None
    )
    type_set = set(types) if types else None
    status_set = set(statuses or ("active", "stale"))
    enabled_keys = _normalized_enabled_keys(enabled_skill_keys)
    total = 0
    scored: list[tuple[float, str, dict]] = []
    nodes = (snapshot.nodes if snapshot is not None else {}) or {}
    for node in nodes.values():
        if node.get("status") not in status_set:
            continue
        if type_set and node.get("type") not in type_set:
            continue
        if not _skill_digest_allowed(node, enabled_keys):
            continue
        if not _scope_allowed(str(node.get("scope") or "global"), scope_set):
            continue
        sc = score_node(node, query_tokens) if query_tokens else 0.0
        if sc <= 0 or sc < threshold:
            continue
        scored.append((sc, str(node.get("id") or ""), node))
        total += 1
    scored.sort(key=lambda item: (-item[0], item[1]))
    limit = max(1, min(50, int(limit or 20)))
    offset = max(0, int(offset or 0))
    page = scored[offset : offset + limit]
    matches = []
    for sc, nid, node in page:
        matches.append(
            {
                "id": nid,
                "type": node.get("type"),
                "scope": node.get("scope"),
                "title": node.get("title"),
                "when_to_use": node.get("when_to_use") or node.get("context") or "",
                "status": node.get("status"),
                "provenance": node.get("provenance"),
                "skill_source": node.get("skill_source") or "",
                "snippet": _snippet(node, query_tokens),
                "score": sc,
            }
        )
    return {
        "matches": matches,
        "total": total,
        "truncated": offset + len(page) < total,
        "limit": limit,
        "offset": offset,
        "query": str(query or ""),
    }


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


_VEC_CACHE: dict[tuple[str, str], list[float]] = {}


def _node_embed_text(node: dict) -> str:
    return " ".join(
        str(node.get(k) or "")
        for k in ("title", "scope", "when_to_use", "context", "content")
    )[:1200]


def semantic_fallback(
    snapshot,
    query: str,
    rag=None,
    *,
    scopes: Iterable[str] | None = None,
    types: Iterable[str] | None = None,
    top_k: int = 5,
    min_score: float = 0.35,
    timeout_s: float = SEMANTIC_FALLBACK_TIMEOUT_S,
    enabled_skill_keys: Iterable[str] | None = None,
) -> list[dict]:
    """语义兜底（N6）：仅调用方在关键词 0 命中且开关开时调用；失败/超时静默返回 []。

    ``enabled_skill_keys`` 与关键词检索同口径：过滤未启用技能的 digest。
    """
    embeddings = getattr(rag, "embeddings", None) if rag is not None else None
    if embeddings is None or not str(query or "").strip():
        return []
    scope_set = set(scopes) if scopes else None
    type_set = set(types) if types else None
    enabled_keys = _normalized_enabled_keys(enabled_skill_keys)
    candidates = []
    for node in (snapshot.nodes or {}).values():
        if node.get("status") not in ("active", "stale"):
            continue
        if type_set and node.get("type") not in type_set:
            continue
        if not _skill_digest_allowed(node, enabled_keys):
            continue
        if not _scope_allowed(str(node.get("scope") or "global"), scope_set):
            continue
        candidates.append(node)
    if not candidates:
        return []
    def _embed():
        q_vec = embeddings.embed_query(str(query))
        scored = []
        for node in candidates:
            text = _node_embed_text(node)
            key = (str(node.get("id") or ""), str(hash(text)))
            vec = _VEC_CACHE.get(key)
            if vec is None:
                vec = embeddings.embed_query(text)
                if len(_VEC_CACHE) > 512:
                    _VEC_CACHE.clear()
                _VEC_CACHE[key] = vec
            sim = _cosine(q_vec, vec)
            if sim >= min_score:
                scored.append((sim, str(node.get("id") or ""), node))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return scored[:top_k]

    def _embed_with_gpu():
        if rag is not None and hasattr(rag, "acquire_gpu"):
            rag.acquire_gpu()
            try:
                return _embed()
            finally:
                rag.release_gpu()
        return _embed()

    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["scored"] = _embed_with_gpu()
        except Exception as exc:  # noqa: BLE001 - 兜底失败静默
            box["error"] = exc

    # N6：兜底不得拖慢会话（embedding 冷加载可能很慢）→ 限时等待，超时直接跳过
    limit = max(0.05, float(timeout_s if timeout_s is not None else SEMANTIC_FALLBACK_TIMEOUT_S))
    t0 = time.monotonic()
    thread = threading.Thread(target=_worker, name="cognition-semantic-fallback", daemon=True)
    thread.start()
    thread.join(limit)
    if thread.is_alive():
        logger.info("认知语义兜底超时（>%.1fs），本轮跳过", limit)
        return []
    if "error" in box:
        logger.info("认知语义兜底失败（忽略）：%s", box["error"])
        return []
    scored = box.get("scored") or []
    if time.monotonic() - t0 > limit:
        return []
    return [
        {
            "id": nid,
            "type": node.get("type"),
            "scope": node.get("scope"),
            "title": node.get("title"),
            "when_to_use": node.get("when_to_use") or node.get("context") or "",
            "status": node.get("status"),
            "provenance": node.get("provenance"),
            "snippet": _snippet(node, tokenize(query)),
            "score": round(float(sim), 4),
            "semantic": True,
        }
        for sim, nid, node in scored
    ]

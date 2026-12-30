"""知识库检索工具（CRAG 联网兜底）与写文档工具。"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import BaseModel, Field

from ...rag.retriever import KnowledgeBaseRetriever
from ...runtime_config import effective_or
from .common import _truncate, assign_source_index
from .web_search import (
    DEFAULT_MAX_PER_DOMAIN,
    DEFAULT_SNIPPET_BUDGET,
    execute_web_search,
    register_web_state,
)

logger = logging.getLogger(__name__)


def execute_knowledge_search(
    query: str,
    retriever: KnowledgeBaseRetriever,
    counter: list[int],
    seen: dict[str, int] | None = None,
    min_score: float = 0.0,
) -> dict:
    """知识库检索：复用现有 RAG 检索管道（查询扩展 + 混合检索 + 精排）。

    counter 是本次对话的全局引用编号器：每条结果带唯一 index，
    模型回答时用 [n] 标注，前端可按编号对应到来源卡片。
    seen 是本轮 run 的来源去重表（键 → 编号）：同源结果沿用旧编号，
    正文换成占位，避免重复内容反复进上下文。
    min_score：Agent 出口的相关度下限（0=关闭），按**原始 rerank_score** 逐条
    过滤。不能用检索层排序用的 _adjusted 分数——书名加分会把无关块抬过线
    （见 rag/service/retrieve.py 的 S1 收尾）。缺分数元数据的块视为未知，保留。
    """
    docs = retriever.invoke(query)
    results = []
    duplicates = 0
    filtered = 0
    # 条数由检索层控制（rerank_top_k / BROAD_CONTEXT_BUDGET / 每书配额），
    # 工具层不再二次腰斩；900 对齐 parent_max_chunk_size，保留完整段落。
    for doc in docs:
        raw_score = doc.metadata.get("rerank_score")
        if raw_score is None:
            raw_score = doc.metadata.get("parent_score")
        try:
            score = float(raw_score) if raw_score is not None else None
        except (TypeError, ValueError):
            score = None
        if min_score > 0 and score is not None and score < min_score:
            filtered += 1
            continue
        images = [
            {
                "id": img.get("id"),
                "path": img.get("path"),
                "bbox": img.get("bbox"),
            }
            for img in (doc.metadata.get("image_refs") or [])[:6]
        ]
        item = {
            "type": "kb",
            "content": _truncate(doc.page_content, 900),
            "score": round(score if score is not None else 0.0, 4),
            "source": doc.metadata.get("source"),
            "page": doc.metadata.get("page"),
            "pages": doc.metadata.get("pages"),
            "relative_path": doc.metadata.get("relative_path"),
        }
        if images:
            # P1：图片块引用（PP-Structure 裁剪的脑图/图表/范例），前端来源卡片展示。
            # 无图时不写空数组（每次检索省下 N 条 "images":[] 的固定字节，
            # 内容零变化；消费方均用 .get("images") or [] 兜底）。
            item["images"] = images
        highlight = (doc.metadata.get("highlight") or [])[:3]
        if highlight:
            # OpenSearch BM25 highlight 片段（[[hl]]…[[/hl]] 标记，前端切段渲染）
            item["highlight"] = highlight
        if assign_source_index(item, counter, seen):
            duplicates += 1
            item["content"] = f"（与 [{item['index']}] 同源，内容见该条）"
        results.append(item)
    summary = f"知识库检索到 {len(results)} 条相关内容"
    if filtered:
        summary += f"（{filtered} 条低于相关度下限 {min_score:g}，已过滤）"
    if duplicates:
        summary += f"（{duplicates} 条与此前结果重复，已沿用原编号）"
    return {
        "query": query,
        "results": results,
        "summary": summary,
    }


def compact_kb_model_result(result: dict) -> dict:
    """知识库工具结果的「模型视角」瘦身：只去冗余字段，**内容一字不改**。

    - type='kb' 恒定（模型已知是知识库检索）；
    - duplicate 标记只服务来源卡片过滤；模型已看到占位正文；
    - relative_path 与 source 同值时重复；
    - pages 与 [page] 等价时冗余；images 为空时不写空数组。

    返回新 dict，不改原始 result：`extract_sources` / 工具轨迹读的是原始
    result，来源卡片仍拿得到 relative_path/images。调用方按紧凑 JSON 序列化
    还可再去掉分隔空白。
    """
    if not isinstance(result, dict) or not isinstance(result.get("results"), list):
        return result
    out = {k: v for k, v in result.items() if k != "results"}
    items: list = []
    for item in result["results"]:
        if not isinstance(item, dict):
            items.append(item)
            continue
        slim = dict(item)
        slim.pop("type", None)
        slim.pop("duplicate", None)
        if slim.get("relative_path") == slim.get("source"):
            slim.pop("relative_path", None)
        pages = slim.get("pages")
        if (
            isinstance(pages, list)
            and len(pages) == 1
            and pages[0] == slim.get("page")
        ):
            slim.pop("pages", None)
        if not slim.get("images"):
            slim.pop("images", None)
        items.append(slim)
    out["results"] = items
    return out


def make_knowledge_base_tool(
    rag_service,
    counter: list[int],
    crag_enabled: bool,
    crag_min_score: float,
    web_provider: str,
    tavily_api_key: str,
    web_max_results: int,
    allow_web_fallback: bool = True,
    searxng_base_url: str = "",
    searxng_engines: str = "",
    scope_paths: list[str] | None = None,
    seen: dict[str, int] | None = None,
    exa_api_key: str = "",
    provider_chain: str = "",
    language: str = "auto",
    snippet_budget: int = DEFAULT_SNIPPET_BUDGET,
    max_per_domain: int = DEFAULT_MAX_PER_DOMAIN,
    domain_rules: str = "",
    web_state: dict | None = None,
    enabled: bool = True,
) -> BaseTool:
    """知识库检索工具。

    内置 CRAG 兜底：仅当用户本轮开启联网（allow_web_fallback）且
    知识库相关度不足时，才补充联网结果，避免静默拖慢知识库模式。
    scope_paths：用户限定的检索范围（单文档/整本书的多个文件）。
    """
    if scope_paths:
        def _scoped_retrieve(query: str):
            return rag_service.retrieve(query, scope_paths=scope_paths)

        retriever = KnowledgeBaseRetriever(retrieve_fn=_scoped_retrieve)
    else:
        retriever = KnowledgeBaseRetriever(retrieve_fn=rag_service.retrieve)

    # description 显式传入：@tool 会把 docstring 原样复制进 args schema，
    # 工具面预算（test_tools_contract）下属于纯重复计费。
    @tool(
        description=(
            "在用户的个人知识库（书籍/笔记/资料，清单见系统提示）中检索。\n\n"
            "何时用：问题涉及书籍/文档内容；不确定库里有没有某本书时（先查再决定是否联网）。\n"
            "何时不用：纯常识问答、闲聊、与文档无关的写作或计算——直接回答，不要空跑检索。\n"
            "query 写成明确的检索意图（书名 + 主题），别整句照搬原话；查一个点调一次，\n"
            "不要在一次 query 里塞多个不相关问题。返回文本片段与来源（带 index，引用时用 [n] 标注）。"
            "results 为空表示未命中（不是错误）；命中不足且开启回退时另含 fallback_web 数组。"
        )
    )
    def knowledge_base_search(query: str) -> dict:
        if not enabled:
            # 工具面常驻（缓存前缀稳定），本轮开关在执行期生效：不触发检索/GPU 锁，
            # 返回正常形态的禁用说明（无 error，不消耗失败预算）。
            return {
                "query": query,
                "results": [],
                "summary": (
                    "本轮未开启知识库检索（用户未勾选知识库）。"
                    "请直接基于已有上下文回答，或说明需要先开启知识库。"
                ),
                "disabled": True,
            }
        # 相关度下限：按原始精排分逐条过滤低分片段（0=关闭）。设置页「检索与
        # 联网」可调；与 kb_chat_min_score（直答 top1 门槛）是两条独立口径。
        settings = getattr(rag_service, "settings", None)
        min_score = float(
            effective_or(settings, "agent_kb_min_score", 0.15) or 0.0
        )
        # GPU 锁只覆盖检索段（embedding/rerank），生成阶段不占用，避免检索排队
        rag_service.acquire_gpu()
        try:
            result = execute_knowledge_search(
                query, retriever, counter, seen, min_score=min_score
            )
        finally:
            rag_service.release_gpu()
        # 图形/图表问题：让视觉模型先看图，文本结果注入后再交给主模型回答
        try:
            rag_service.enrich_result_with_vision(result, query)
        except Exception as exc:
            logger.warning("知识库视觉增强失败：%s", exc)
        best = max(
            (float(r.get("score") or 0) for r in result.get("results", [])),
            default=0.0,
        )
        if (
            crag_enabled
            and allow_web_fallback
            and web_provider != "off"
            and (not result.get("results") or best < crag_min_score)
        ):
            web = execute_web_search(
                query,
                web_provider,
                tavily_api_key,
                web_max_results,
                searxng_base_url,
                searxng_engines,
                exa_api_key=exa_api_key,
                provider_chain=provider_chain,
                language=language,
                snippet_budget=snippet_budget,
                max_per_domain=max_per_domain,
                domain_rules=domain_rules,
            )
            fallback = web.get("results", [])
            dupes = 0
            for item in fallback:
                item["type"] = "web"
                if assign_source_index(item, counter, seen):
                    dupes += 1
                    item["snippet"] = f"（与 [{item['index']}] 同源，链接见该条）"
            register_web_state(web_state, fallback)
            result["fallback_web"] = fallback
            result["summary"] = "知识库未检索到足够相关的内容，已补充联网搜索结果"
            if dupes:
                result["summary"] += f"（{dupes} 条与此前结果重复，已沿用原编号）"
        return result

    return knowledge_base_search


def make_kb_catalog_tool(rag_service, enabled: bool = True) -> BaseTool:
    """知识库书目工具：按需查询书名/分类/标签/简介。

    提示词里的清单有字符预算，只附前 N 本简介；书库更大时用本工具按关键词
    或分页查看全部书目（只读书目元数据，不读原文片段）。
    """

    @tool(
        description=(
            "查询知识库书目：书名、分类、标签与简介。找书或判断书的内容时用；"
            "keyword 过滤（书名/分类/标签/简介），limit≤30。"
            "不含原文，读原文用 knowledge_base_search。"
        )
    )
    def kb_catalog(keyword: str = "", limit: int = 30) -> dict:
        if not enabled:
            return {
                "total": 0,
                "returned": 0,
                "items": [],
                "text": "",
                "summary": "本轮未开启知识库，无法查询书目",
                "disabled": True,
            }
        limit = min(30, max(1, int(limit or 30)))
        try:
            documents = rag_service.list_documents()
        except Exception as exc:  # noqa: BLE001 - 只读查询，失败给模型可见原因
            return {"error": f"读取知识库书目失败：{exc}", "summary": "读取知识库书目失败"}
        meta_map: dict[str, dict] = {}
        try:
            from ...db import repository as repo
            from ...db.database import SessionLocal, db_ready

            if db_ready and SessionLocal is not None:
                db = SessionLocal()
                try:
                    meta_map = repo.list_document_meta(db)
                finally:
                    db.close()
        except Exception as exc:  # noqa: BLE001 - DB 不可用时降级为仅书名
            logger.warning("读取文档元数据失败（书目降级为仅书名）：%s", exc)

        needle = str(keyword or "").strip().lower()
        items: list[dict] = []
        for doc in documents:
            relative_path = str(doc.get("relative_path") or "")
            meta = meta_map.get(relative_path) or {}
            entry = {
                "name": str(doc.get("name") or ""),
                "relative_path": relative_path,
                "category": str(meta.get("category") or ""),
                "tags": str(meta.get("tags") or ""),
                "description": str(meta.get("description") or ""),
            }
            if needle:
                haystack = " ".join(
                    [
                        entry["name"],
                        entry["category"],
                        entry["tags"],
                        entry["description"],
                    ]
                ).lower()
                if needle not in haystack:
                    continue
            items.append(entry)
        total = len(items)
        page = items[:limit]
        lines: list[str] = []
        for item in page:
            parts = [item["name"]]
            if item["category"]:
                parts.append(item["category"])
            if item["tags"]:
                parts.append(item["tags"])
            if item["description"]:
                parts.append(item["description"])
            lines.append("｜".join(parts))
        return {
            "total": total,
            "returned": len(page),
            "items": page,
            "text": _truncate("\n".join(lines), 4000),
            "summary": f"共 {total} 本，本页 {len(page)} 本"
            + ("（可加 keyword 缩小范围）" if total > len(page) else ""),
        }

    return kb_catalog


def make_add_document_tool(rag_service, settings, enabled: bool = True) -> BaseTool:
    """把一段文本写入用户知识库并更新索引（敏感操作，走人工确认）。"""

    @tool(
        description=(
            "把一段文本保存为知识库新文档（写文件并同步增量索引，返回时已可检索）。"
            "敏感操作，需用户确认。\n"
            "filename 只能是不含路径的纯文件名，支持 .txt/.md/.csv/.json；同名文件会被覆盖；"
            "source_note 可选。大知识库增量索引可能耗时。"
        )
    )
    def add_document(filename: str, content: str, source_note: str = "") -> dict:
        if not enabled:
            return {"summary": "本轮未开启知识库，无法写入文档", "disabled": True}
        from pathlib import Path

        from ...tools_extra import _atomic_write

        name = (filename or "").strip()
        if (
            not name
            or "/" in name
            or "\\" in name
            or ".." in name
            or Path(name).name != name
        ):
            return {
                "error": "文件名不合法：只允许纯文件名（如 notes.md）",
                "summary": "写入知识库失败：文件名不合法",
            }
        ext = Path(name).suffix.lower()
        if ext not in (".txt", ".md", ".csv", ".json"):
            return {
                "error": f"暂不支持该格式：{ext}",
                "summary": "写入知识库失败：格式不支持",
            }
        try:
            data_dir = Path(rag_service.settings.data_dir).resolve()
            data_dir.mkdir(parents=True, exist_ok=True)
            target = data_dir / name
            text = str(content or "")
            if source_note.strip():
                text = f"{text}\n\n---\n来源说明：{source_note.strip()}"
            _atomic_write(target, text)
            rag_service.ensure_index()  # 增量索引：只嵌入新增/变化的文件
        except Exception as exc:
            return {"error": str(exc), "summary": "写入知识库失败"}
        return {
            "summary": f"已写入知识库文档 {name} 并更新索引",
            "filename": name,
        }

    return add_document

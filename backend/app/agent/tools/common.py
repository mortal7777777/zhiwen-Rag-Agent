"""工具层公共辅助。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import BaseModel, Field

from ...rag.retriever import KnowledgeBaseRetriever
from ...runtime_config import effective_or
from .web_quality import normalize_url

logger = logging.getLogger(__name__)


def _truncate(text: str, limit: int = 550) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def source_dedupe_key(item: dict) -> str:
    """跨调用来源去重键：网页按 URL，知识库按来源路径 + 页码 + 内容哈希。

    同一份内容可能被不同 query 多次召回（实测单个回答最多 60/122 条重复），
    重复项继续分配新编号既烧上下文，又让同一篇资料出现多个引用号。
    返回空字符串表示无法判重（缺 URL/内容），调用方应跳过。
    """
    if not isinstance(item, dict):
        return ""
    if item.get("type") == "web":
        url = str(item.get("url") or "").strip()
        if not url:
            return ""
        # 片段锚点/追踪参数/跳转链不影响内容：按规范化 URL 判重
        normalized = normalize_url(url)
        if not normalized:
            return ""
        return "web:" + normalized
    content = str(item.get("content") or "")
    if not content:
        return ""
    rel = str(item.get("relative_path") or item.get("source") or "")
    pages = item.get("pages") or item.get("page") or ""
    raw = f"{rel}\x00{pages}\x00{content}"
    return "kb:" + hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()


def assign_source_index(
    item: dict,
    counter: list[int],
    seen: dict[str, int] | None,
) -> bool:
    """为结果条目分配引用编号；命中同源条目时沿用原编号。

    返回 True 表示重复。重复条目的正文由调用方替换成指向原编号的占位，
    避免同一段内容在上下文里出现两次；编号不递增，来源列表也不会出现
    同源双号（finalize 的 dedupe_sources 按 index 去重）。
    """
    key = source_dedupe_key(item)
    if seen is not None and key:
        prev = seen.get(key)
        if prev is not None:
            item["index"] = prev
            item["duplicate"] = True
            return True
    counter[0] += 1
    item["index"] = counter[0]
    if seen is not None and key:
        seen[key] = counter[0]
    return False

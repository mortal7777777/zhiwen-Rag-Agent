"""工具输出截断策略：限额分级、显式截断标记与大输出落盘。

背景（2026-12 截断方案）：
- MCP 工具此前统一硬截到 1500 字符且只补 "…"，模型不知道被截断、也无法取回全文；
- 现在按工具类型分级：默认 mcp_output_max_chars（2500），检索/抓取/读取类
  max(上限, 4500)，browser_snapshot max(上限, 3500)；单个 MCP 服务器可用
  max_output_chars 覆盖；
- 超出限额时保留头部（错误保留头部 + 末尾错误码），并在末尾写明原文长度、
  保留长度与下一步；若原文超过落盘阈值（4000 字符），完整输出写入
  `<data_dir>/tool_results/<conv_scope>/<tool_call_id>.txt`（通用工具为 .json），
  历史 ToolMessage 只留预览 + 可 read_file 读取的路径；
- 同一输入产生逐字节一致的截断结果（不写时间戳），保持前缀缓存纯追加不变量。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MCP_OUTPUT_CHARS = 2500
MCP_SEARCH_OUTPUT_CHARS = 4500
MCP_SNAPSHOT_OUTPUT_CHARS = 3500
# 原文超过该阈值且确实被截断时才落盘（更小的截断靠缩小参数/重试即可）
TOOL_OUTPUT_PERSIST_THRESHOLD = 4000
# 单个服务器 max_output_chars 覆盖的合法区间
_MCP_OVERRIDE_MAX_CHARS = 50000
_ERROR_TAIL_CHARS = 200

_MCP_SEARCH_TOOL_RE = re.compile(
    r"(search|fetch|crawl|scrape|query|retrieve|lookup|read)", re.IGNORECASE
)
_SAFE_SEGMENT_RE = re.compile(r"[^0-9A-Za-z_.-]+")
_SLIM_STRING_FIELDS = ("content", "output", "entries", "matches")


def mcp_output_limit(
    server_cfg: dict | None,
    tool_name: str,
    default_limit: int = DEFAULT_MCP_OUTPUT_CHARS,
) -> int:
    """解析某个 MCP 工具的输出字符上限。

    优先级：服务器配置 max_output_chars > 工具类型分级（快照 3500 /
    搜索·抓取·读取类 4500）> 全局默认 mcp_output_max_chars（2500）。
    工具类型分级用 `max(全局默认, 分级常量)`，保证调高全局上限时不会反而被压低。
    """
    try:
        base = int(default_limit or DEFAULT_MCP_OUTPUT_CHARS)
    except (TypeError, ValueError):
        base = DEFAULT_MCP_OUTPUT_CHARS
    base = max(1, base)
    override = (server_cfg or {}).get("max_output_chars")
    if override not in (None, "", 0, "0"):
        try:
            value = int(override)
            if value > 0:
                return max(1, min(value, _MCP_OVERRIDE_MAX_CHARS))
        except (TypeError, ValueError):
            pass
    name = str(tool_name or "")
    if name == "browser_snapshot":
        return max(base, MCP_SNAPSHOT_OUTPUT_CHARS)
    if _MCP_SEARCH_TOOL_RE.search(name):
        return max(base, MCP_SEARCH_OUTPUT_CHARS)
    return base


def format_truncated_output(
    text: str,
    limit: int,
    *,
    path_hint: str = "",
    keep_tail: int = 0,
) -> str:
    """生成带显式标记的截断文本（固定格式、无时间戳，逐字节可复现）。"""
    raw = str(text or "").strip()
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = DEFAULT_MCP_OUTPUT_CHARS
    if lim <= 0 or len(raw) <= lim:
        return raw
    original = len(raw)
    tail_chars = min(int(keep_tail), lim // 2) if keep_tail and keep_tail > 0 else 0
    if tail_chars > 0:
        head_len = lim - tail_chars
        body = f"{raw[:head_len]}\n…\n{raw[-tail_chars:]}"
        kept_desc = f"保留前 {head_len} 字符与末尾 {tail_chars} 字符"
    else:
        body = raw[:lim]
        kept_desc = f"仅保留前 {lim} 字符"
    parts = [f"输出已截断：原文 {original} 字符，{kept_desc}"]
    if path_hint:
        parts.append(f"完整输出已保存到 {path_hint}，可用 read_file 分段读取")
    else:
        parts.append("请缩小参数（如 numResults）或分段重试")
    return f"{body}\n…（{'；'.join(parts)}）…"


def _safe_segment(value: Any, fallback: str) -> str:
    raw = str(value or "")
    cleaned = _SAFE_SEGMENT_RE.sub("_", raw).strip("._-")
    cleaned = cleaned[:80].strip("._-")
    return cleaned or fallback


def persist_tool_output(
    settings,
    conv_id: Any,
    tool_call_id: Any,
    text: str,
    *,
    project_dir: str | None = None,
    suffix: str = "txt",
) -> str:
    """把完整输出写到 data_dir/tool_results/<conv>/<call_id>.<suffix>。

    返回给模型/轨迹展示的路径：落在工作目录内返回相对路径，否则返回绝对路径
    （read_file 对 tool_results 目录有单独只读放行）。失败返回空串，不抛异常。
    """
    data_dir = getattr(settings, "data_dir", None)
    if not data_dir:
        return ""
    try:
        base = Path(data_dir)
        try:
            conv_num = int(conv_id)
        except (TypeError, ValueError):
            conv_num = None
        scope = f"conv_{conv_num}" if conv_num is not None else "adhoc"
        safe_id = _safe_segment(tool_call_id, uuid.uuid4().hex[:12])
        safe_suffix = _safe_segment(suffix, "txt") or "txt"
        target = base / "tool_results" / scope / f"{safe_id}.{safe_suffix}"
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(str(text or ""), encoding="utf-8")
        tmp.replace(target)
    except Exception as exc:  # noqa: BLE001 - 落盘失败只降级为无路径提示
        logger.warning("保存工具完整输出失败：%s", exc)
        return ""
    try:
        from .tools_extra.common import _resolve_workspace

        workspace = _resolve_workspace(settings, project_dir).resolve()
        rel = target.resolve().relative_to(workspace)
        return rel.as_posix()
    except Exception:
        try:
            return str(target.resolve())
        except Exception:
            return str(target)


def prepare_tool_result_output(
    result: dict,
    *,
    name: str,
    tool_call_id: Any = "",
    conv_id: Any = None,
    settings=None,
    project_dir: str | None = None,
) -> dict:
    """统一处理一条工具结果（就地修改 result），返回轨迹元数据。

    - MCP 工具（make_mcp_tool 附带 `_output_limit`）：按限额截断 output/error，
      补显式标记、按需落盘；
    - 通用工具：若 `_slim_tool_result` 将截断的字符串字段原文 > 落盘阈值，
      先落盘完整 JSON，并返回 persist_hint 供 slim 标记引用。
    返回字段：truncated_chars / original_chars / full_output_path / persist_hint。
    """
    meta: dict = {}
    if not isinstance(result, dict):
        return meta

    if "_output_limit" in result:
        try:
            limit = max(1, int(result.pop("_output_limit")))
        except (TypeError, ValueError):
            limit = DEFAULT_MCP_OUTPUT_CHARS
        from .mcp_manager import _append_error_hint

        for key in ("output", "error"):
            value = result.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            text = value.strip()
            if len(text) > limit:
                path_hint = ""
                if settings is not None and len(text) > TOOL_OUTPUT_PERSIST_THRESHOLD:
                    path_hint = persist_tool_output(
                        settings,
                        conv_id,
                        tool_call_id,
                        text,
                        project_dir=project_dir,
                        suffix="txt",
                    )
                formatted = format_truncated_output(
                    text,
                    limit,
                    path_hint=path_hint,
                    keep_tail=_ERROR_TAIL_CHARS if key == "error" else 0,
                )
                result[key] = _append_error_hint(formatted)
                meta["truncated_chars"] = int(meta.get("truncated_chars") or 0) + (
                    len(text) - limit
                )
                meta["original_chars"] = max(
                    int(meta.get("original_chars") or 0), len(text)
                )
                if path_hint:
                    if key == "output" or "full_output_path" not in meta:
                        meta["full_output_path"] = path_hint
            else:
                result[key] = _append_error_hint(text)
        return meta

    # 通用工具：与 _slim_tool_result 的阈值口径保持一致
    try:
        from .agent.utils import tool_content_limit

        limit = tool_content_limit(str(name or ""))
    except Exception:
        limit = 2500
    if limit is None:
        return meta
    oversized = [
        key
        for key in _SLIM_STRING_FIELDS
        if isinstance(result.get(key), str)
        and len(result[key]) > limit
        and len(result[key]) > TOOL_OUTPUT_PERSIST_THRESHOLD
    ]
    if not oversized:
        return meta
    try:
        payload = json.dumps(result, ensure_ascii=False)
    except Exception:
        payload = str(result)
    path_hint = ""
    if settings is not None:
        path_hint = persist_tool_output(
            settings,
            conv_id,
            tool_call_id,
            payload,
            project_dir=project_dir,
            suffix="json",
        )
    head_len = int(limit * 0.6)
    tail_len = int(limit * 0.3)
    omitted = sum(
        max(0, len(result[key]) - head_len - tail_len) for key in oversized
    )
    meta["truncated_chars"] = omitted
    meta["original_chars"] = max(len(result[key]) for key in oversized)
    if path_hint:
        meta["full_output_path"] = path_hint
        meta["persist_hint"] = path_hint
    return meta

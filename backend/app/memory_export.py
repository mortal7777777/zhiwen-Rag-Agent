"""长期记忆的只读 Markdown 快照（meta_dir/memory/）。

记忆库（MySQL `memories` 表）是唯一权威；这里生成的是**覆盖式只读快照**，
供全量审阅与 grep，不支持导入，文件修改不会回写记忆库（面板上有明确告知）。

结构：
- index.md：概览（条数/画像摘要/最近整合）+ 每分类文件链接 + 一行一条的条目；
- <category>.md：六个分类各一个文件，条目含 id/状态/来源会话/命中/时间/正文。

触发点（sync_memory_files）：记忆增删改、整合、后台自动提取后自动刷新；
也可通过 POST /api/memories/export 手动导出。
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path

from .agent.context import MEMORY_CATEGORIES
from .db import repository as repo
from .memory_limits import MEMORY_BULK_SCAN_LIMIT

logger = logging.getLogger(__name__)

CATEGORY_ORDER: tuple[str, ...] = tuple(MEMORY_CATEGORIES)
INDEX_FILE = "index.md"
_ENTRY_LIMIT = 120
_MAX_MEMORIES = MEMORY_BULK_SCAN_LIMIT

_export_lock = threading.Lock()

_READONLY_NOTE = (
    "> 本文件由「知问」自动生成，是记忆库（MySQL `memories` 表）的只读快照。\n"
    "> 修改本目录下的文件**不会**同步回记忆库——记忆库才是唯一权威。\n"
    "> 记忆新增/编辑/归档/删除/整合后自动刷新，也可在设置页「记忆」手动导出。"
)


def _meta_root(settings) -> Path:
    base = getattr(settings, "meta_dir", None)
    if base is None:
        return Path(__file__).resolve().parents[1] / "opensearch_meta"
    return Path(base)


def memory_export_dir(settings) -> Path:
    return _meta_root(settings) / "memory"


def memory_audit_dir(settings) -> Path:
    return _meta_root(settings) / "memory_audit"


def _fmt_time(value) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    text = str(value)
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return text[:16]


def _date_of(value) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    text = str(value or "")
    return text[:10] if len(text) >= 10 else "未知"


def _sort_key(value) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


def _one_line(text, limit: int = _ENTRY_LIMIT) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _content_signature(content: str) -> str:
    """去掉仅表示"本次导出时刻"的生成时间行，用于判断内容是否真的变了。

    旧实现直接比较全文：快照头部带分钟级 `生成时间`，跨分钟调用必然判定有变化，
    "无变化不写盘"的短路形同虚设（每次同步都会重写 index/分类文件）。
    只归一化 `> 生成时间：...` 片段，正文里的记忆内容与时间字段仍参与比较。
    """
    return re.sub(r"(?m)^> 生成时间：[^；\n]+", "> 生成时间：<ts>", content)


def _write_if_changed(path: Path, content: str) -> bool:
    """内容无变化不写盘（避免自动刷新时反复重写未变的文件）。"""
    try:
        if path.exists() and _content_signature(
            path.read_text(encoding="utf-8")
        ) == _content_signature(content):
            return False
    except Exception:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp, path)
    return True


def _render_index(
    memories: list[dict],
    summary: str | None,
    last_consolidated: str | None,
    generated_at: str,
) -> str:
    by_category: dict[str, list[dict]] = {cat: [] for cat in CATEGORY_ORDER}
    for m in memories:
        by_category.setdefault(str(m.get("category") or "other"), []).append(m)
    counts = Counter(str(m.get("status") or "active") for m in memories)
    total = len(memories)

    lines = [
        "# 长期记忆快照（只读）",
        "",
        _READONLY_NOTE,
        f"> 生成时间：{generated_at}",
        "",
        "## 概览",
        "",
        f"- 共 {total} 条：生效 {counts.get('active', 0)} / 已归档 {counts.get('archived', 0)}",
        f"- 用户画像摘要：{summary or '（暂无，可通过对话积累或手动整合生成）'}",
    ]
    if last_consolidated:
        lines.append(f"- 最近整合：{_fmt_time(last_consolidated)}")
    lines += ["", "## 分类文件", ""]
    for cat in CATEGORY_ORDER:
        rows = by_category.get(cat, [])
        lines.append(f"- [{MEMORY_CATEGORIES[cat]}]({cat}.md)：{len(rows)} 条")

    lines += ["", "## 全部条目", ""]
    if not memories:
        lines.append("（暂无记忆）")
    for cat in CATEGORY_ORDER:
        for m in by_category.get(cat, []):
            status = "（已归档）" if str(m.get("status")) == "archived" else ""
            lines.append(
                f"- [{cat}|{_date_of(m.get('created_at'))}|#{m.get('id')}] "
                f"{_one_line(m.get('content'))}{status}"
            )
    return "\n".join(lines) + "\n"


def _render_category(cat: str, rows: list[dict], generated_at: str) -> str:
    label = MEMORY_CATEGORIES[cat]
    archived = sum(1 for m in rows if str(m.get("status")) == "archived")
    lines = [
        f"# {label}（{cat}）",
        "",
        _READONLY_NOTE,
        f"> 生成时间：{generated_at}；本分类共 {len(rows)} 条"
        f"（生效 {len(rows) - archived} / 已归档 {archived}）。",
        "",
    ]
    if not rows:
        lines.append("（暂无）")
        return "\n".join(lines) + "\n"
    for m in rows:
        source = m.get("source_conversation_id")
        hit_count = int(m.get("hit_count") or 0)
        last_hit = m.get("last_hit_at")
        hit_line = f"- 命中次数：{hit_count}"
        if last_hit:
            hit_line += f"（最近 {_fmt_time(last_hit)}）"
        status_label = "已归档" if str(m.get("status")) == "archived" else "生效"
        lines += [
            f"## #{m.get('id')} · {status_label}",
            "",
            f"- 分类：{cat}（{label}）",
            f"- 来源会话：{'#' + str(source) if source else '手动录入或未知'}",
            hit_line,
            f"- 创建：{_fmt_time(m.get('created_at'))}；更新：{_fmt_time(m.get('updated_at'))}",
            "",
            str(m.get("content") or "").strip() or "（空）",
            "",
        ]
    return "\n".join(lines).rstrip() + "\n"


def export_memory_markdown(settings, db) -> dict:
    """覆盖生成 meta_dir/memory/ 下的只读快照，返回生成结果。"""
    directory = memory_export_dir(settings)
    try:
        memories = repo.list_all_memories(db, limit=_MAX_MEMORIES)
        if len(memories) >= _MAX_MEMORIES:
            logger.warning(
                "记忆快照达到扫描上限 %d 条，更早的条目未写入快照", _MAX_MEMORIES
            )
    except Exception as exc:
        logger.warning("读取长期记忆失败，快照未生成：%s", exc)
        return {"ok": False, "error": str(exc), "export_dir": str(directory)}
    try:
        summary = repo.get_meta(db, "memory_summary")
    except Exception:
        summary = None
    try:
        last_consolidated = repo.get_meta(db, "memory_last_consolidated_at")
    except Exception:
        last_consolidated = None

    by_category: dict[str, list[dict]] = {cat: [] for cat in CATEGORY_ORDER}
    for m in memories:
        by_category.setdefault(str(m.get("category") or "other"), []).append(m)
    for rows in by_category.values():
        # 录入时间新的在前；id 兜底保证并列时顺序稳定
        rows.sort(
            key=lambda m: (_sort_key(m.get("created_at")), int(m.get("id") or 0)),
            reverse=True,
        )

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    counts = Counter(str(m.get("status") or "active") for m in memories)
    written: list[str] = []
    with _export_lock:
        if _write_if_changed(
            directory / INDEX_FILE,
            _render_index(memories, summary, last_consolidated, generated_at),
        ):
            written.append(INDEX_FILE)
        for cat in CATEGORY_ORDER:
            name = f"{cat}.md"
            if _write_if_changed(
                directory / name,
                _render_category(cat, by_category.get(cat, []), generated_at),
            ):
                written.append(name)
    logger.info("记忆快照已导出：%s（%d 条，写入 %d 个文件）", directory, len(memories), len(written))
    return {
        "ok": True,
        "export_dir": str(directory),
        "updated_files": written,
        "count": len(memories),
        "active": counts.get("active", 0),
        "archived": counts.get("archived", 0),
        "generated_at": generated_at,
    }


def memory_export_info(settings) -> dict:
    """导出目录与整合审计目录的当前状态（只读，不生成文件）。"""
    directory = memory_export_dir(settings)
    files: list[dict] = []
    latest: float | None = None
    try:
        if directory.is_dir():
            for path in sorted(directory.glob("*.md")):
                stat = path.stat()
                files.append(
                    {
                        "name": path.name,
                        "size": stat.st_size,
                        "updated_at": datetime.fromtimestamp(stat.st_mtime).isoformat(
                            timespec="seconds"
                        ),
                    }
                )
                latest = stat.st_mtime if latest is None else max(latest, stat.st_mtime)
    except Exception as exc:
        logger.warning("读取记忆快照状态失败：%s", exc)
    return {
        "export_dir": str(directory),
        "audit_dir": str(memory_audit_dir(settings)),
        "exists": bool(files),
        "files": files,
        "last_export_at": (
            datetime.fromtimestamp(latest).isoformat(timespec="seconds")
            if latest is not None
            else None
        ),
    }


def sync_memory_files(settings, db) -> dict:
    """记忆变更后的文件同步：AGENTS.md 投影 + 只读 Markdown 快照。

    两个导出互不影响：任一失败只记日志，不拖垮记忆写操作本身。
    """
    results: dict[str, dict] = {}
    try:
        from .project_memory import export_project_memory

        results["project_memory"] = export_project_memory(settings, db)
    except Exception as exc:
        logger.warning("项目记忆导出失败：%s", exc)
        results["project_memory"] = {"ok": False, "error": str(exc)}
    try:
        results["memory_markdown"] = export_memory_markdown(settings, db)
    except Exception as exc:
        logger.warning("记忆快照导出失败：%s", exc)
        results["memory_markdown"] = {"ok": False, "error": str(exc)}
    return results

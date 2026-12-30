"""回答笔记：把助手回答（+引用来源）存成 Markdown 到工作区或知识库。

- storage="knowledge"（兼容旧调用缺省）：写到知识库数据目录根下
  `笔记-<标题>-<时间>.md` 并触发后台增量入库；
- storage="disk"：仅存盘不自动入库——传 directory 直接写到该目录下，
  传 workspace 写到 `<workspace>/zhiwen-notes/`。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..config import get_settings
from ..tools_extra.common import _atomic_write, _safe_path
from .deps import get_service
from .fs import require_local_or_token

logger = logging.getLogger(__name__)

router = APIRouter(tags=["notes"])


class NoteSource(BaseModel):
    index: int | None = None
    type: str | None = None
    source: str | None = None
    title: str | None = None
    page: int | None = None
    pages: list[int] | None = None
    content: str | None = None
    highlight: list[str] | None = None
    relative_path: str | None = None
    url: str | None = None


class NoteCreate(BaseModel):
    title: str = Field(default="", max_length=200)
    content: str = Field(..., min_length=1, max_length=1_000_000)
    sources: list[NoteSource] = Field(default_factory=list)
    storage: Literal["knowledge", "disk"] | None = None
    workspace: str | None = Field(default=None, max_length=500)
    directory: str | None = Field(default=None, max_length=1000)
    conversation_id: int | None = None


_SAFE_SLUG_RE = re.compile(r"[^\w\u4e00-\u9fff-]+", re.UNICODE)


def _clean_title(raw: str, content: str) -> str:
    title = re.sub(r"\s+", " ", str(raw or "").replace("\r", " ").replace("\n", " ")).strip()
    if not title:
        first_line = next(
            (line.strip("# ").strip() for line in str(content or "").splitlines() if line.strip()),
            "",
        )
        title = first_line[:60]
    return (title or "回答笔记")[:100]


def _slug(title: str) -> str:
    slug = _SAFE_SLUG_RE.sub("-", title).strip("-_")
    slug = re.sub(r"-+", "-", slug)
    return (slug or "回答笔记")[:32]


def _page_text(src: NoteSource) -> str:
    pages = [p for p in (src.pages or []) if isinstance(p, int)]
    if len(pages) == 1:
        return f"第 {pages[0]} 页"
    if len(pages) > 1:
        return f"第 {min(pages)}–{max(pages)} 页"
    if src.page is not None:
        return f"第 {int(src.page)} 页"
    return ""


def _render_note(title: str, content: str, sources: list[NoteSource], conversation_id: int | None) -> str:
    header = f"> 保存于 {datetime.now():%Y-%m-%d %H:%M} · 来源：知问 ZhiWen"
    if conversation_id:
        header += f" · 会话 #{conversation_id}"
    lines = [f"# {title}", "", header, "", str(content or "").strip()]
    if sources:
        lines += ["", "---", "", "## 引用来源", ""]
        for i, src in enumerate(sources, 1):
            idx = src.index if isinstance(src.index, int) else i
            kind = "联网" if src.type == "web" else "知识库"
            name = src.title or src.source or src.url or src.relative_path or f"来源 {idx}"
            parts = [f"{idx}. [{kind}] {name}"]
            page = _page_text(src)
            if page:
                parts.append(f" · {page}")
            ref = src.url or src.relative_path or ""
            if ref:
                parts.append(f" · {ref}")
            snippet = ""
            if src.highlight:
                snippet = " … ".join(str(x) for x in src.highlight if x)
            elif src.content:
                snippet = str(src.content)
            snippet = re.sub(r"\s+", " ", snippet).strip()
            if snippet:
                parts.append(f" — {snippet[:160]}{'…' if len(snippet) > 160 else ''}")
            lines.append("".join(parts))
    return "\n".join(lines).rstrip() + "\n"


def _note_data_dir(settings) -> Path:
    configured = getattr(settings, "data_dir", None) if settings is not None else None
    return Path(configured or get_settings().data_dir).expanduser().resolve()


def _existing_dir(raw: str, label: str) -> Path:
    text = str(raw or "").strip().strip('"')
    try:
        root = Path(text).expanduser().resolve()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"{label}路径无效：{exc}")
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"{label}目录不存在：{text}")
    return root


def _save_note_content(
    *,
    settings,
    service,
    payload: NoteCreate,
) -> dict:
    title = _clean_title(payload.title, payload.content)
    markdown = _render_note(title, payload.content, payload.sources, payload.conversation_id)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    filename = f"笔记-{_slug(title)}-{stamp}.md"

    workspace_raw = str(payload.workspace or "").strip().strip('"')
    directory_raw = str(payload.directory or "").strip().strip('"')
    storage = str(payload.storage or "").strip().lower()
    if not storage:
        # 兼容旧调用：传 workspace（或新字段 directory）视为仅存盘；否则入库
        storage = "disk" if (workspace_raw or directory_raw) else "knowledge"

    if storage == "disk":
        if directory_raw:
            root = _existing_dir(directory_raw, "保存")
            relative = filename
            try:
                target = _safe_path(root, relative)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            _atomic_write(target, markdown)
            return {
                "ok": True,
                "storage": "disk",
                "location": "directory",
                "title": title,
                "relative_path": relative,
                "path": str(target),
                "indexed": False,
            }
        if workspace_raw:
            root = _existing_dir(workspace_raw, "工作区")
            relative = f"zhiwen-notes/{filename}"
            try:
                target = _safe_path(root, relative)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            _atomic_write(target, markdown)
            return {
                "ok": True,
                "storage": "disk",
                "location": "workspace",
                "title": title,
                "relative_path": relative,
                "path": str(target),
                "indexed": False,
            }
        raise HTTPException(status_code=400, detail="仅存盘需要指定保存位置（工作区或目录）")

    data_dir = _note_data_dir(settings)
    target = (data_dir / filename).resolve()
    if data_dir not in target.parents:
        raise HTTPException(status_code=400, detail="笔记路径不在知识库数据目录内")
    _atomic_write(target, markdown)
    indexed = False
    start = getattr(service, "start_background_ingest", None)
    if callable(start):
        try:
            start(reason="note")
            indexed = True
        except Exception as exc:  # noqa: BLE001 - 入库失败不影响已落盘的笔记
            logger.warning("笔记已保存但触发入库失败：%s", exc)
    return {
        "ok": True,
        "storage": "knowledge",
        "location": "knowledge",
        "title": title,
        "relative_path": filename,
        "path": str(target),
        "indexed": indexed,
    }


@router.get("/notes/options")
def note_options(
    request: Request,
    service=Depends(get_service),
) -> dict:
    """笔记保存选项：入库目标的知识库数据目录。"""
    require_local_or_token(request)
    settings = getattr(service, "settings", None) or get_settings()
    return {"data_dir": str(_note_data_dir(settings))}


@router.post("/notes")
def save_note(
    payload: NoteCreate,
    request: Request,
    service=Depends(get_service),
) -> dict:
    """把助手回答存为 Markdown 笔记：可选入库（知识库数据目录）或仅存盘。"""
    require_local_or_token(request)
    settings = getattr(service, "settings", None) or get_settings()
    result = _save_note_content(settings=settings, service=service, payload=payload)
    logger.info("回答存为笔记：%s（%s / %s）", result["relative_path"], result["storage"], result["location"])
    return result

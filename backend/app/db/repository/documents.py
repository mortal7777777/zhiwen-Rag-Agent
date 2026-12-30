"""文档元数据与版本数据访问。"""

from __future__ import annotations

import logging
import re
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from ..models import DocumentMeta, DocumentVersion
from ..sanitize import sanitize_sources, sanitize_token_usage, truncate_tool_trace

logger = logging.getLogger(__name__)


def _meta_to_dict(row: DocumentMeta) -> dict:
    return {
        "category": row.category or "",
        "tags": row.tags or "",
        "notes": row.notes or "",
        "description": row.description or "",
        "auto_tags": row.auto_tags or "",
        "ai_category": row.ai_category or "",
        "ai_status": row.ai_status or "",
        "ai_error": row.ai_error or "",
        "ai_model": row.ai_model or "",
        "ai_updated_at": (
            row.ai_updated_at.isoformat(timespec="seconds")
            if row.ai_updated_at
            else ""
        ),
    }


def list_document_meta(db: Session) -> dict[str, dict]:
    """全部文档元数据：{relative_path: {category, tags, notes, AI 字段...}}。"""
    rows = db.execute(select(DocumentMeta)).scalars().all()
    return {row.relative_path: _meta_to_dict(row) for row in rows}


def get_document_meta(db: Session, relative_path: str) -> DocumentMeta | None:
    return (
        db.execute(
            select(DocumentMeta).where(DocumentMeta.relative_path == relative_path)
        )
        .scalar_one_or_none()
    )


def _get_or_create_document_meta(db: Session, relative_path: str) -> DocumentMeta:
    row = get_document_meta(db, relative_path)
    if row is None:
        row = DocumentMeta(relative_path=relative_path, category="", tags="")
        db.add(row)
    return row


def upsert_document_meta(
    db: Session,
    relative_path: str,
    category: str = "",
    tags: str = "",
    notes: str | None = None,
    description: str | None = None,
) -> None:
    """保存某个文档的分类/标签/备注/简介（存在则更新）。

    只写人工字段；description 为 None 表示不改，空串表示清空。
    AI 字段（auto_tags/ai_category/ai_status...）永不在此覆盖。
    """
    row = _get_or_create_document_meta(db, relative_path)
    row.category = category
    row.tags = tags
    if notes is not None:
        row.notes = notes
    if description is not None:
        row.description = description or None
    db.commit()


TAGS_MAX_CHARS = 500
TAG_MAX_CHARS = 50
_TAG_SPLIT_RE = re.compile(r"[,，\n]")


def normalize_tag_list(raw: str | list[str] | None) -> list[str]:
    """逗号串/标签列表 → 去重标签列表（保持首次出现顺序，单个标签上限 50 字）。"""
    items: list[str] = []
    if isinstance(raw, str):
        items = _TAG_SPLIT_RE.split(raw)
    else:
        for item in raw or []:
            items.extend(_TAG_SPLIT_RE.split(str(item)))
    tags: list[str] = []
    for item in items:
        tag = (item or "").strip()
        if not tag:
            continue
        if len(tag) > TAG_MAX_CHARS:
            raise ValueError(f"单个标签不能超过 {TAG_MAX_CHARS} 字符：{tag[:20]}…")
        if tag not in tags:
            tags.append(tag)
    return tags


def tags_to_str(tags: list[str]) -> str:
    joined = ", ".join(tags)
    if len(joined) > TAGS_MAX_CHARS:
        raise ValueError(f"单个文档的标签总长度不能超过 {TAGS_MAX_CHARS} 字符")
    return joined


def batch_update_document_meta(
    db: Session,
    relative_paths: list[str],
    *,
    category: str | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    replace_tags: list[str] | None = None,
) -> int:
    """批量维护人工字段（AI 字段不碰）。

    category=None 表示不改，空串表示清空；replace_tags 非 None 时整体替换标签，
    否则按 remove → add 的顺序在现有标签上增删（改名/合并即 remove 旧 + add 新）。
    不存在元数据行的文档只有实际有内容可写时才建行。返回更新的文档数。
    """
    add = normalize_tag_list(add_tags)
    remove = set(normalize_tag_list(remove_tags))
    replace = None if replace_tags is None else normalize_tag_list(replace_tags)
    updated = 0
    for path in relative_paths:
        row = get_document_meta(db, path)
        if row is None:
            if category is None and replace is None and not add:
                continue  # 只要求移除标签：本来就没有，跳过
            row = _get_or_create_document_meta(db, path)
        if category is not None:
            row.category = (category or "").strip()[:100]
        if replace is not None:
            tags = list(replace)
        else:
            tags = [tag for tag in normalize_tag_list(row.tags) if tag not in remove]
            for tag in add:
                if tag not in tags:
                    tags.append(tag)
        row.tags = tags_to_str(tags)
        updated += 1
    db.commit()
    return updated


def save_ai_meta(
    db: Session,
    relative_path: str,
    *,
    description: str,
    auto_tags: str,
    ai_category: str,
    ai_model: str,
    status: str,
    error: str | None = None,
    apply_category: str | None = None,
) -> None:
    """写入 AI 生成结果（只动 AI 字段；人工 category/tags/notes 不碰）。

    status="ok" 才覆盖 description/auto_tags/ai_category；失败保留上一次结果，
    只记 ai_status/ai_error，方便前端提示并重试。
    apply_category：已有分类命中且文档当前无分类时，由服务层决定是否自动回填。
    """
    row = _get_or_create_document_meta(db, relative_path)
    if status == "ok":
        row.description = description or None
        row.auto_tags = auto_tags or None
        row.ai_category = ai_category or None
        if apply_category and not (row.category or "").strip():
            row.category = apply_category[:100]
    row.ai_status = status
    row.ai_error = (error or "")[:500] or None
    row.ai_model = ai_model or None
    row.ai_updated_at = datetime.now()
    db.commit()


def adopt_ai_category(db: Session, relative_path: str) -> str:
    """采纳 AI 建议分类：category = ai_category；返回采纳后的分类（空=无建议）。"""
    row = get_document_meta(db, relative_path)
    if row is None or not (row.ai_category or "").strip():
        return ""
    row.category = row.ai_category.strip()[:100]
    db.commit()
    return row.category


def ignore_ai_category(db: Session, relative_path: str) -> bool:
    """忽略 AI 建议分类：只清 ai_category，人工 category 不动。"""
    row = get_document_meta(db, relative_path)
    if row is None or not (row.ai_category or "").strip():
        return False
    row.ai_category = None
    db.commit()
    return True


def rename_document_meta(db: Session, old_path: str, new_path: str) -> bool:
    """改名同步文档元数据：目标路径若有残留行先删，再 UPDATE 归属。"""
    if old_path == new_path:
        return False
    db.execute(delete(DocumentMeta).where(DocumentMeta.relative_path == new_path))
    result = db.execute(
        update(DocumentMeta)
        .where(DocumentMeta.relative_path == old_path)
        .values(relative_path=new_path)
    )
    db.commit()
    return bool(result.rowcount)


def delete_document_meta(db: Session, relative_path: str) -> bool:
    """删除某文档的元数据行（归档 / 删除文档时清理，避免残留分类"幽灵筛选"）。"""
    result = db.execute(
        delete(DocumentMeta).where(DocumentMeta.relative_path == relative_path)
    )
    db.commit()
    return bool(result.rowcount)


def _version_to_dict(row: DocumentVersion) -> dict:
    return {
        "id": row.id,
        "doc_relative_path": row.doc_relative_path,
        "version_no": row.version_no,
        "file_name": row.file_name,
        "original_name": row.original_name,
        "note": row.note or "",
        "size": int(row.size or 0),
        "created_at": row.created_at,
    }


def list_document_versions(db: Session, doc_relative_path: str) -> list[dict]:
    rows = (
        db.execute(
            select(DocumentVersion)
            .where(DocumentVersion.doc_relative_path == doc_relative_path)
            .order_by(DocumentVersion.created_at.desc(), DocumentVersion.id.desc())
        )
        .scalars()
        .all()
    )
    return [_version_to_dict(r) for r in rows]


def get_document_version(db: Session, version_id: int) -> DocumentVersion | None:
    return db.get(DocumentVersion, version_id)


def add_document_version(
    db: Session,
    *,
    doc_relative_path: str,
    version_no: str,
    file_name: str,
    original_name: str,
    size: int = 0,
    note: str = "",
) -> DocumentVersion:
    row = DocumentVersion(
        doc_relative_path=doc_relative_path,
        version_no=version_no,
        file_name=file_name,
        original_name=original_name,
        size=int(size or 0),
        note=note or None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def delete_document_version(db: Session, version_id: int) -> bool:
    row = db.get(DocumentVersion, version_id)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def version_no_exists(db: Session, doc_relative_path: str, version_no: str) -> bool:
    return (
        db.execute(
            select(DocumentVersion.id).where(
                DocumentVersion.doc_relative_path == doc_relative_path,
                DocumentVersion.version_no == version_no,
            )
        ).first()
        is not None
    )


def rename_document_versions(db: Session, old_path: str, new_path: str) -> int:
    """改名同步版本行归属（返回受影响行数）。"""
    if old_path == new_path:
        return 0
    result = db.execute(
        update(DocumentVersion)
        .where(DocumentVersion.doc_relative_path == old_path)
        .values(doc_relative_path=new_path)
    )
    db.commit()
    return int(result.rowcount or 0)


def delete_document_versions_all(db: Session, doc_relative_path: str) -> int:
    """删除某主文档的全部版本行（配合 purge 删除归档目录）。"""
    result = db.execute(
        delete(DocumentVersion).where(
            DocumentVersion.doc_relative_path == doc_relative_path
        )
    )
    db.commit()
    return int(result.rowcount or 0)

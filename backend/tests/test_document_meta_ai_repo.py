"""DocumentMeta AI 字段的 repository 契约（SQLite 内存库，不依赖 MySQL）。"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models  # noqa: F401 - 注册全部表
from app.db import repository as repo
from app.db.database import Base


def _session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _save_ok(db, path: str, **overrides):
    params = dict(
        description="一本讲解判断推理的讲义。",
        auto_tags="国考,判断推理",
        ai_category="国考资源",
        ai_model="deepseek-v4.1-flash",
        status="ok",
    )
    params.update(overrides)
    repo.save_ai_meta(db, path, **params)


def test_save_ai_meta_only_touches_ai_fields():
    db = _session()
    repo.upsert_document_meta(
        db, "a.pdf", category="人工分类", tags="人工标签", notes="人工备注"
    )
    _save_ok(db, "a.pdf", apply_category="国考资源")

    meta = repo.list_document_meta(db)["a.pdf"]
    # 人工字段原样保留（即使 apply_category 命中，人工分类也不被覆盖）
    assert meta["category"] == "人工分类"
    assert meta["tags"] == "人工标签"
    assert meta["notes"] == "人工备注"
    # AI 字段写入
    assert meta["description"] == "一本讲解判断推理的讲义。"
    assert meta["auto_tags"] == "国考,判断推理"
    assert meta["ai_category"] == "国考资源"
    assert meta["ai_model"] == "deepseek-v4.1-flash"
    assert meta["ai_status"] == "ok"
    assert meta["ai_updated_at"]


def test_existing_category_autofill_only_when_empty():
    db = _session()
    _save_ok(db, "empty.pdf", apply_category="国考资源")
    _save_ok(db, "manual.pdf", apply_category="国考资源")
    repo.upsert_document_meta(db, "manual.pdf", category="我自己定的")

    metas = repo.list_document_meta(db)
    assert metas["empty.pdf"]["category"] == "国考资源"
    assert metas["manual.pdf"]["category"] == "我自己定的"


def test_ai_error_keeps_previous_result():
    db = _session()
    repo.upsert_document_meta(db, "a.pdf", category="", tags="")
    _save_ok(db, "a.pdf")
    repo.save_ai_meta(
        db,
        "a.pdf",
        description="",
        auto_tags="",
        ai_category="",
        ai_model="m",
        status="error",
        error="timeout",
    )

    meta = repo.list_document_meta(db)["a.pdf"]
    assert meta["ai_status"] == "error"
    assert meta["ai_error"] == "timeout"
    # 失败不清空上一次成功结果
    assert meta["description"] == "一本讲解判断推理的讲义。"
    assert meta["auto_tags"] == "国考,判断推理"


def test_adopt_and_ignore_ai_category():
    db = _session()
    repo.upsert_document_meta(db, "a.pdf", category="", tags="")
    _save_ok(db, "a.pdf", ai_category="全新分类")
    assert repo.list_document_meta(db)["a.pdf"]["category"] == ""

    assert repo.adopt_ai_category(db, "a.pdf") == "全新分类"
    assert repo.list_document_meta(db)["a.pdf"]["category"] == "全新分类"

    _save_ok(db, "a.pdf", ai_category="另一个建议")
    assert repo.ignore_ai_category(db, "a.pdf") is True
    meta = repo.list_document_meta(db)["a.pdf"]
    assert meta["ai_category"] == ""
    assert meta["category"] == "全新分类"  # 人工分类不受忽略影响


def test_upsert_description_semantics():
    db = _session()
    repo.upsert_document_meta(db, "a.pdf", category="", tags="", description="初版")
    repo.upsert_document_meta(db, "a.pdf", category="", tags="")  # None=不改
    assert repo.list_document_meta(db)["a.pdf"]["description"] == "初版"
    repo.upsert_document_meta(db, "a.pdf", category="", tags="", description="")
    assert repo.list_document_meta(db)["a.pdf"]["description"] == ""

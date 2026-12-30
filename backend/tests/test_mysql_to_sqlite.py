"""MySQL→SQLite 一次性拷贝脚本测试（用 SQLite 文件库模拟源库）。

覆盖：dry-run 不创建目标、全表按外键顺序拷贝、行数一致、Alembic head 标记、
拷贝后自增继续、覆盖保护与 --overwrite、源库缺表跳过、CLI --json 输出。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.db import database
from app.db.models import (
    AgentRun,
    AppMeta,
    Conversation,
    DocumentMeta,
    DocumentVersion,
    Memory,
    Message,
    PromptFragment,
    PromptTemplate,
)

HEAD = "c3e5a7b9d1f2"  # P2-13 learning_records llm_ms/llm_tokens（上一版 a7c9d1e3f5b2）
SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "dev" / "mysql_to_sqlite.py"
)


def _load_script():
    spec = importlib.util.spec_from_file_location("mysql_to_sqlite_testmod", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _seed_source(db_file: Path) -> dict:
    url = f"sqlite:///{db_file.as_posix()}"
    engine = create_engine(url)
    database.Base.metadata.create_all(engine)
    S = sessionmaker(bind=engine)
    with S() as db:
        conv = Conversation(title="源会话", summary="摘要")
        db.add(conv)
        db.flush()
        db.add_all(
            [
                Message(
                    conversation_id=conv.id,
                    role="user",
                    content="你好",
                    sources=json.dumps([{"url": "http://a"}], ensure_ascii=False),
                ),
                Message(conversation_id=conv.id, role="assistant", content="回答"),
                AgentRun(
                    conversation_id=conv.id,
                    question="你好",
                    plan=json.dumps(["step"], ensure_ascii=False),
                    token_usage=json.dumps({"input_tokens": 3}),
                    status="ok",
                ),
                DocumentMeta(
                    relative_path="notes/a.md",
                    category="笔记",
                    tags="x,y",
                    description="简介",
                ),
                DocumentVersion(
                    doc_relative_path="notes/a.md",
                    version_no="v1",
                    file_name="a_v1.md",
                    original_name="a.md",
                    note="初始",
                    size=12,
                ),
                Memory(content="用户喜欢简洁回答", category="preference"),
                AppMeta(key="mem_last_consolidate", value="12345"),
                PromptTemplate(
                    name="自定义模板",
                    category="general",
                    content="模板内容",
                    is_system=False,
                ),
                PromptFragment(
                    key="custom_frag",
                    title="片段",
                    content="片段内容",
                    editable=True,
                ),
            ]
        )
        db.commit()
        counts = {
            "conversations": 1,
            "messages": 2,
            "agent_runs": 1,
            "document_meta": 1,
            "document_versions": 1,
            "memories": 1,
            "prompt_templates": 1,
            "prompt_fragments": 1,
        }
    engine.dispose()
    return counts


def test_copy_database_dry_run_full_and_incremental_ids(tmp_path):
    mod = _load_script()
    src = tmp_path / "source.db"
    dst = tmp_path / "out" / "target.db"
    expected = _seed_source(src)
    src_url = f"sqlite:///{src.as_posix()}"
    dst_url = f"sqlite:///{dst.as_posix()}"

    # dry-run：只统计，不创建目标
    dry = mod.copy_database(src_url, dst_url, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["total"] >= 10
    for name, count in expected.items():
        assert dry["tables"][name] == count
    assert not dst.exists()

    result = mod.copy_database(src_url, dst_url)
    assert result["dry_run"] is False
    assert result["total"] == dry["total"]
    assert dst.exists()
    assert not Path(str(dst) + ".importing").exists()

    engine = database.create_db_engine(dst_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            assert [r[0] for r in rows] == [HEAD]
            assert conn.execute(text("SELECT COUNT(*) FROM messages")).scalar() == 2
            assert conn.execute(text("SELECT COUNT(*) FROM agent_runs")).scalar() == 1
            assert (
                conn.execute(
                    text("SELECT token_usage FROM agent_runs")
                ).scalar()
                == '{"input_tokens": 3}'
            )
            assert (
                conn.execute(
                    text("SELECT description FROM document_meta WHERE relative_path='notes/a.md'")
                ).scalar()
                == "简介"
            )
            assert (
                conn.execute(
                    text("SELECT note FROM document_versions WHERE version_no='v1'")
                ).scalar()
                == "初始"
            )

        # 拷贝后自增继续（显式写入大 id 后 SQLite 接着 max+1）
        S = sessionmaker(bind=engine)
        with S() as db:
            run = AgentRun(question="new")
            ver = DocumentVersion(
                doc_relative_path="notes/b.md",
                version_no="v1",
                file_name="b_v1.md",
                original_name="b.md",
                size=1,
            )
            db.add_all([run, ver])
            db.flush()
            assert run.id >= 2
            assert ver.id >= 2
            db.rollback()
    finally:
        engine.dispose()

    # 目标已存在且非空：默认拒绝；--overwrite 成功覆盖
    with pytest.raises(FileExistsError):
        mod.copy_database(src_url, dst_url)
    overwritten = mod.copy_database(src_url, dst_url, overwrite=True)
    assert overwritten["tables"]["messages"] == 2


def test_copy_database_skips_missing_source_tables(tmp_path):
    mod = _load_script()
    src = tmp_path / "source_partial.db"
    dst = tmp_path / "target.db"
    src_url = f"sqlite:///{src.as_posix()}"
    dst_url = f"sqlite:///{dst.as_posix()}"
    engine = create_engine(src_url)
    database.Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE agent_types"))
        conn.execute(
            text(
                "INSERT INTO conversations (title, summary_up_to_id, created_at, updated_at) "
                "VALUES ('only conv', 0, '2026-12-16 10:00:00', '2026-12-16 10:00:00')"
            )
        )
    engine.dispose()

    result = mod.copy_database(src_url, dst_url, dry_run=True)
    assert "agent_types" in result["skipped"]
    assert result["tables"]["conversations"] == 1
    full = mod.copy_database(src_url, dst_url)
    assert "agent_types" in full["skipped"]
    assert full["tables"]["conversations"] == 1


def test_cli_json_output(tmp_path, capsys):
    mod = _load_script()
    src = tmp_path / "source.db"
    dst = tmp_path / "target.db"
    _seed_source(src)
    rc = mod.main(
        [
            "--source",
            f"sqlite:///{src.as_posix()}",
            "--target",
            dst.as_posix(),
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["tables"]["messages"] == 2
    assert not dst.exists()

"""本地 SQLite 默认数据库（阶段 2A）：主键自增、方言选择、PRAGMA、并发冒烟。

覆盖：
- 全部 ORM 模型主键在 SQLite 下自增（DocumentVersion / AgentRun 等回归点）；
- 空 SQLite 库走 Alembic baseline → head 后同样可自增插入；
- database_url 解析：显式 MYSQL_URL → MySQL；未配置或 DB_BACKEND=sqlite → data_dir/zhiwen.db；
- init_db(Settings(...)) 全流程：建表 + 种子 + stamp head + WAL/busy_timeout/外键；
- 并发读写：长读事务/长会话持有期间后台线程写入不报 database is locked；
- 流式端点不再用 Depends(get_db) 跨整个回答持会话。
"""

from __future__ import annotations

import inspect
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import database
from app.db.models import (
    AgentRun,
    AgentType,
    AppMeta,
    Conversation,
    DocumentMeta,
    DocumentVersion,
    Memory,
    Message,
    PromptFragment,
    PromptFragmentVersion,
    PromptTemplate,
    PromptTemplateVersion,
    PromptTrial,
)

HEAD = "c3e5a7b9d1f2"  # P2-13 learning_records llm_ms/llm_tokens（上一版 a7c9d1e3f5b2）


@pytest.fixture
def restore_database_globals():
    """init_db 会改写模块全局 engine/SessionLocal/db_ready，测试后恢复。"""
    saved = (database.engine, database.SessionLocal, database.db_ready)
    try:
        yield
    finally:
        if database.engine is not None:
            try:
                database.engine.dispose()
            except Exception:
                pass
        database.engine, database.SessionLocal, database.db_ready = saved


def _sqlite_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        db_backend="sqlite",
    )


def test_all_model_primary_keys_autoincrement_on_sqlite():
    engine = create_engine("sqlite://")
    try:
        database.Base.metadata.create_all(engine)
        S = sessionmaker(bind=engine)
        with S() as db:
            conv = Conversation(title="t")
            db.add(conv)
            db.flush()
            assert isinstance(conv.id, int) and conv.id >= 1

            msg = Message(conversation_id=conv.id, role="user", content="hi")
            db.add(msg)
            db.flush()
            assert isinstance(msg.id, int)

            meta = DocumentMeta(relative_path="a.md", category="", tags="")
            db.add(meta)
            db.flush()
            assert isinstance(meta.id, int)

            ver = DocumentVersion(
                doc_relative_path="a.md",
                version_no="v1",
                file_name="a_v1.md",
                original_name="a.md",
                size=3,
            )
            db.add(ver)
            db.flush()
            assert isinstance(ver.id, int)

            run = AgentRun(question="q")
            db.add(run)
            db.flush()
            assert isinstance(run.id, int)

            mem = Memory(content="m")
            db.add(mem)
            db.flush()
            assert isinstance(mem.id, int)

            tpl = PromptTemplate(name="t", content="c")
            db.add(tpl)
            db.flush()
            assert isinstance(tpl.id, int)
            tv = PromptTemplateVersion(
                template_id=tpl.id,
                version_no=1,
                content="c",
                content_hash="0" * 64,
            )
            db.add(tv)
            db.flush()
            assert isinstance(tv.id, int)

            frag = PromptFragment(key="k", content="c")
            db.add(frag)
            db.flush()
            assert isinstance(frag.id, int)
            fv = PromptFragmentVersion(
                fragment_id=frag.id,
                version_no=1,
                content="c",
                content_hash="0" * 64,
            )
            db.add(fv)
            db.flush()
            assert isinstance(fv.id, int)

            trial = PromptTrial(kind="ab", template_id=tpl.id)
            db.add(trial)
            db.flush()
            assert isinstance(trial.id, int)

            atype = AgentType(key="k", name="n")
            db.add(atype)
            db.flush()
            assert isinstance(atype.id, int)

            db.add(AppMeta(key="k", value="v"))
            db.flush()
            db.commit()
    finally:
        engine.dispose()


def test_empty_sqlite_alembic_upgrade_head_supports_autoincrement(tmp_path):
    db_file = tmp_path / "empty.db"
    engine = database.create_db_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        database._upgrade_alembic_head(engine)
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).fetchall()
        assert [r[0] for r in rows] == [HEAD]

        S = sessionmaker(bind=engine)
        with S() as db:
            run = AgentRun(question="q")
            ver = DocumentVersion(
                doc_relative_path="a.md",
                version_no="v1",
                file_name="f.md",
                original_name="f.md",
                size=1,
            )
            db.add_all([run, ver])
            db.flush()
            assert run.id == 1
            assert ver.id == 1
            db.commit()
    finally:
        engine.dispose()


def test_database_url_resolution(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    default = Settings(data_dir=data_dir, meta_dir=tmp_path / "meta")
    parsed = make_url(database.database_url(default))
    assert parsed.get_backend_name() == "sqlite"
    assert Path(parsed.database).resolve() == (data_dir / "zhiwen.db").resolve()

    mysql_url = "mysql+pymysql://root:pw@127.0.0.1:3306/rag_assistant?charset=utf8mb4"
    explicit = Settings(
        data_dir=data_dir, meta_dir=tmp_path / "meta", mysql_url=mysql_url
    )
    assert database.database_url(explicit) == mysql_url

    forced_sqlite = Settings(
        data_dir=data_dir,
        meta_dir=tmp_path / "meta",
        mysql_url=mysql_url,
        db_backend="sqlite",
    )
    assert make_url(database.database_url(forced_sqlite)).get_backend_name() == "sqlite"

    forced_mysql = Settings(
        data_dir=data_dir, meta_dir=tmp_path / "meta", db_backend="mysql"
    )
    with pytest.raises(ValueError):
        database.database_url(forced_mysql)

    # from_env：未配置 MYSQL_URL 时默认 SQLite；显式配置时走 MySQL
    monkeypatch.delenv("MYSQL_URL", raising=False)
    monkeypatch.delenv("DB_BACKEND", raising=False)
    env_default = Settings.from_env()
    assert env_default.mysql_url == ""
    assert env_default.db_backend == ""
    assert make_url(database.database_url(env_default)).get_backend_name() == "sqlite"

    monkeypatch.setenv("MYSQL_URL", mysql_url)
    env_mysql = Settings.from_env()
    assert database.database_url(env_mysql) == mysql_url

    monkeypatch.setenv("DB_BACKEND", "sqlite")
    env_forced = Settings.from_env()
    assert make_url(database.database_url(env_forced)).get_backend_name() == "sqlite"


def test_explicit_mysql_url_keeps_mysql_engine_options():
    mysql_url = "mysql+pymysql://root:pw@127.0.0.1:3306/rag_assistant?charset=utf8mb4"
    engine = database.create_db_engine(mysql_url)
    try:
        assert engine.dialect.name == "mysql"
        assert engine.pool.size() == 5
        assert engine.pool._max_overflow == 10
    finally:
        engine.dispose()


def test_migrate_is_noop_on_non_mysql():
    engine = create_engine("sqlite://")
    try:
        assert database._migrate(engine) == []
    finally:
        engine.dispose()


def test_legacy_sqlite_matching_metadata_stamps_head_directly(monkeypatch, tmp_path):
    db_file = tmp_path / "current_no_stamp.db"
    engine = database.create_db_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        database.Base.metadata.create_all(engine)
        calls = {"upgrade": 0}

        def _fail_upgrade(_engine):
            calls["upgrade"] += 1
            raise AssertionError("结构已齐全的 SQLite 旧库不应再跑 upgrade")

        monkeypatch.setattr(database, "_upgrade_alembic_head", _fail_upgrade)
        database._legacy_migrate_if_unmanaged(engine)
        assert calls["upgrade"] == 0
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).fetchall()
        assert [r[0] for r in rows] == [HEAD]
    finally:
        engine.dispose()


def test_init_db_sqlite_full_flow_idempotent(restore_database_globals, tmp_path):
    settings = _sqlite_settings(tmp_path)
    assert database.init_db(settings) is True
    try:
        assert database.db_ready is True
        assert database.engine.dialect.name == "sqlite"
        db_file = tmp_path / "data" / "zhiwen.db"
        assert db_file.exists()
        assert Path(database.engine.url.database).resolve() == db_file.resolve()

        with database.engine.connect() as conn:
            assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert conn.execute(text("PRAGMA busy_timeout")).scalar() >= 30000
            assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
            rows = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).fetchall()
        assert [r[0] for r in rows] == [HEAD]

        with database.SessionLocal() as db:
            assert db.query(PromptTemplate).count() > 0
            assert db.query(PromptFragment).count() > 0
            assert db.query(AgentType).count() > 0
            conv = Conversation(title="SQLite 本地会话")
            db.add(conv)
            db.flush()
            db.add(Message(conversation_id=conv.id, role="user", content="你好"))
            run = AgentRun(question="你好", status="ok")
            ver = DocumentVersion(
                doc_relative_path="notes/a.md",
                version_no="v1",
                file_name="a_v1.md",
                original_name="a.md",
                size=10,
            )
            db.add_all([run, ver])
            db.commit()
            conv_id, run_id, ver_id = conv.id, run.id, ver.id

        # 再次 init（模拟重启已有库）：不重复建表/报列已存在，数据保留
        assert database.init_db(settings) is True
        with database.SessionLocal() as db:
            assert db.get(Conversation, conv_id).title == "SQLite 本地会话"
            assert db.get(AgentRun, run_id).question == "你好"
            assert db.get(DocumentVersion, ver_id).version_no == "v1"
            # 自增继续
            next_run = AgentRun(question="q2")
            db.add(next_run)
            db.flush()
            assert next_run.id > run_id
            db.rollback()
    finally:
        if database.engine is not None:
            database.engine.dispose()


def test_sqlite_concurrent_read_write_smoke(restore_database_globals, tmp_path):
    """长读事务 / 打开的长会话期间，多线程并发写入不报 database is locked。"""
    settings = _sqlite_settings(tmp_path)
    assert database.init_db(settings) is True
    db_file = tmp_path / "data" / "zhiwen.db"
    SessionLocal = database.SessionLocal

    # 持有显式读事务的原始连接（模拟分析/长读）
    reader = sqlite3.connect(str(db_file), check_same_thread=False)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM conversations").fetchall()
    try:
        # 同时保持一个 ORM 读会话（未关闭）
        orm_reader = SessionLocal()
        orm_reader.execute(text("SELECT COUNT(*) FROM conversations")).scalar()

        workers = 4
        iterations = 8
        errors: list[BaseException] = []
        lock = threading.Lock()
        barrier = threading.Barrier(workers)

        def writer(idx: int) -> None:
            try:
                barrier.wait(timeout=10)
                for n in range(iterations):
                    db = SessionLocal()
                    try:
                        conv = Conversation(title=f"c-{idx}-{n}")
                        db.add(conv)
                        db.flush()
                        db.add(
                            Message(
                                conversation_id=conv.id,
                                role="user",
                                content=f"msg-{idx}-{n}-" + "x" * 200,
                            )
                        )
                        db.add(
                            AgentRun(
                                conversation_id=conv.id,
                                question=f"q-{idx}-{n}",
                                answer_len=n,
                            )
                        )
                        db.merge(
                            AppMeta(
                                key=f"worker-{idx}",
                                value=f"{n}",
                            )
                        )
                        db.add(
                            DocumentVersion(
                                doc_relative_path=f"doc-{idx}.md",
                                version_no=f"v{n}",
                                file_name=f"f-{idx}-{n}.md",
                                original_name=f"doc-{idx}.md",
                                size=n,
                            )
                        )
                        db.commit()
                    except BaseException as exc:  # noqa: BLE001
                        db.rollback()
                        with lock:
                            errors.append(exc)
                        return
                    finally:
                        db.close()
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(writer, i) for i in range(workers)]
            for f in futures:
                f.result(timeout=60)

        assert errors == [], f"并发写入出错：{errors!r}"
        total = workers * iterations
        with SessionLocal() as db:
            assert db.query(Conversation).count() == total
            assert db.query(Message).count() == total
            assert db.query(AgentRun).count() == total
            assert db.query(DocumentVersion).count() == total
            assert db.query(AppMeta).filter(AppMeta.key.like("worker-%")).count() == workers
        # 显式 BEGIN 的长读事务保持初始快照（WAL 快照隔离）；未显式开事务的
        # ORM 读会话（pysqlite 默认不在 SELECT 前 BEGIN）会读到已提交新数据。
        assert reader.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
        assert orm_reader.execute(text("SELECT COUNT(*) FROM conversations")).scalar() == total
        orm_reader.close()
    finally:
        reader.rollback()
        reader.close()


def test_streaming_agent_endpoints_do_not_hold_db_dependency(monkeypatch):
    from app.api import agent as agent_api

    for fn in (agent_api.agent_chat, agent_api.agent_stream):
        assert "db" not in inspect.signature(fn).parameters

    # 短会话 helpers 用完即关（即使预算检查路径未触达 DB）
    closed = []

    class _FakeSession:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(database, "db_ready", True)
    monkeypatch.setattr(database, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(agent_api, "_reject_if_over_budget", lambda db: None)
    agent_api._reject_if_over_budget_short()
    assert closed == [True]

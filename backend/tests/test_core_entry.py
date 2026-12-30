"""冻结核心 sidecar 相关纯逻辑单测（阶段 2B，不依赖 PyInstaller 构建产物）。

覆盖：
- core_entry.apply_frozen_env_defaults：冻结模式下 data/meta/logs 默认落 userData，
  显式环境变量不被覆盖；非冻结模式不注入；
- database._alembic_versions_dir：冻结后指向 _MEIPASS/alembic/versions；
- logging_config.ZHIWEN_LOG_DIR 覆盖应用日志目录（可写 userData）。
"""

from __future__ import annotations

import importlib
import sys

import core_entry
from app.db import database


def test_frozen_env_defaults_use_user_data(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    env = {"ZHIWEN_USER_DATA": str(tmp_path)}
    core_entry.apply_frozen_env_defaults(env)
    assert env["DATA_DIR"] == str(tmp_path / "data")
    assert env["META_DIR"] == str(tmp_path / "meta")
    assert env["ZHIWEN_LOG_DIR"] == str(tmp_path / "logs")

    # 显式值优先（不覆盖）
    explicit = {
        "ZHIWEN_USER_DATA": str(tmp_path / "u"),
        "DATA_DIR": str(tmp_path / "custom-data"),
        "META_DIR": str(tmp_path / "custom-meta"),
        "ZHIWEN_LOG_DIR": str(tmp_path / "custom-logs"),
    }
    core_entry.apply_frozen_env_defaults(explicit)
    assert explicit["DATA_DIR"] == str(tmp_path / "custom-data")
    assert explicit["META_DIR"] == str(tmp_path / "custom-meta")
    assert explicit["ZHIWEN_LOG_DIR"] == str(tmp_path / "custom-logs")


def test_frozen_env_defaults_noop_when_not_frozen(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    env = {}
    core_entry.apply_frozen_env_defaults(env)
    assert "DATA_DIR" not in env and "ZHIWEN_LOG_DIR" not in env


def _write_kb_extension(user_data, *, config=None, meta=None):
    import json

    ext_dir = user_data / "extensions" / "knowledge_base"
    ext_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 1,
        "id": "knowledge_base",
        "version": "1.1.0",
        "kind": "external",
        "config": {
            "url": "http://127.0.0.1:9200",
            "allow_external_paths": True,
            **(config or {}),
        },
    }
    (ext_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    if meta is not None:
        (ext_dir / "install-meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )


def test_frozen_env_defaults_prefer_kb_workspace_manifest(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    user_data = tmp_path / "userdata"
    repo = tmp_path / "repo"
    data_dir = repo / "data"
    meta_dir = repo / "opensearch_meta"
    data_dir.mkdir(parents=True)
    meta_dir.mkdir(parents=True)
    _write_kb_extension(
        user_data,
        config={"data_dir": str(data_dir), "meta_dir": str(meta_dir)},
    )

    env = {"ZHIWEN_USER_DATA": str(user_data)}
    core_entry.apply_frozen_env_defaults(env)
    assert env["DATA_DIR"] == str(data_dir)
    assert env["META_DIR"] == str(meta_dir)
    assert env["ZHIWEN_LOG_DIR"] == str(user_data / "logs")

    # 显式环境变量仍然优先
    explicit = {
        "ZHIWEN_USER_DATA": str(user_data),
        "DATA_DIR": str(tmp_path / "custom-data"),
        "META_DIR": str(tmp_path / "custom-meta"),
    }
    core_entry.apply_frozen_env_defaults(explicit)
    assert explicit["DATA_DIR"] == str(tmp_path / "custom-data")
    assert explicit["META_DIR"] == str(tmp_path / "custom-meta")


def test_frozen_env_defaults_legacy_attached_repo_root(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    user_data = tmp_path / "userdata"
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    (repo / "opensearch_meta").mkdir(parents=True)
    _write_kb_extension(
        user_data,
        meta={"attached_repo_root": str(repo), "source": "attached"},
    )
    env = {"ZHIWEN_USER_DATA": str(user_data)}
    core_entry.apply_frozen_env_defaults(env)
    assert env["DATA_DIR"] == str(repo / "data")
    assert env["META_DIR"] == str(repo / "opensearch_meta")


def test_frozen_env_defaults_missing_manifest_paths_fall_back(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    user_data = tmp_path / "userdata"
    _write_kb_extension(
        user_data,
        config={
            "data_dir": str(tmp_path / "missing-data"),
            "meta_dir": str(tmp_path / "missing-meta"),
        },
    )
    env = {"ZHIWEN_USER_DATA": str(user_data)}
    core_entry.apply_frozen_env_defaults(env)
    assert env["DATA_DIR"] == str(user_data / "data")
    assert env["META_DIR"] == str(user_data / "meta")


def test_default_user_data_dir(monkeypatch, tmp_path):
    assert core_entry.default_user_data_dir({"ZHIWEN_USER_DATA": str(tmp_path / "x")}) == (
        tmp_path / "x"
    )
    if sys.platform == "win32":
        assert core_entry.default_user_data_dir({"APPDATA": str(tmp_path)}) == (
            tmp_path / "zhiwen-desktop"
        )
    else:
        assert core_entry.default_user_data_dir({"XDG_DATA_HOME": str(tmp_path)}) == (
            tmp_path / "zhiwen-desktop"
        )


def test_alembic_versions_dir_frozen_uses_meipass(monkeypatch, tmp_path):
    source_dir = database._alembic_versions_dir()
    assert source_dir.name == "versions" and source_dir.parent.name == "alembic"
    assert (source_dir / "6018474f2912_baseline_schema.py").exists()

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    frozen_dir = database._alembic_versions_dir()
    assert frozen_dir == tmp_path / "alembic" / "versions"


def test_logging_dir_env_override(monkeypatch, tmp_path):
    from app import logging_config

    monkeypatch.setenv("ZHIWEN_LOG_DIR", str(tmp_path / "logs"))
    try:
        reloaded = importlib.reload(logging_config)
        assert reloaded.LOG_FILE == tmp_path / "logs" / "app.log"
    finally:
        monkeypatch.delenv("ZHIWEN_LOG_DIR", raising=False)
        importlib.reload(logging_config)

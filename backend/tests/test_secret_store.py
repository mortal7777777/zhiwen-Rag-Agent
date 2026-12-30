"""密钥 OS 凭据库存储（Phase 3）：编解码、迁移/回迁、MCP、API 与 DPAPI。"""

from __future__ import annotations

import base64
import json
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config as rc
from app import secret_store as ss
from app.db import get_db
from app.db import repository as repo
from app.db.database import Base


class FakeBackend:
    name = "fake"

    def __init__(self):
        self.items: dict[str, str] = {}
        self.available_flag = True

    def available(self) -> bool:
        return self.available_flag

    def put(self, name: str, plaintext: str) -> str:
        token = "enc:" + base64.b64encode(f"{name}|{plaintext}".encode("utf-8")).decode("ascii")
        self.items[name] = token
        return token

    def get(self, name: str, token: str) -> str:
        if self.items.get(name) != token:
            raise ValueError("no such secret")
        raw = base64.b64decode(token[4:]).decode("utf-8")
        stored_name, _, plaintext = raw.partition("|")
        if stored_name != name:
            raise ValueError("name mismatch")
        return plaintext


class UnavailableBackend:
    name = "none"

    def available(self) -> bool:
        return False

    def put(self, name, plaintext):  # pragma: no cover
        raise RuntimeError("unavailable")

    def get(self, name, token):  # pragma: no cover
        raise RuntimeError("unavailable")


@pytest.fixture
def fake_backend():
    backend = FakeBackend()
    ss.set_backend_for_tests(backend)
    yield backend
    ss.reset_backend()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    yield
    ss.reset_backend()


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _settings(tmp_path, **overrides):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    meta = tmp_path / "meta"
    meta.mkdir(exist_ok=True)
    base = dict(
        tool_workspace=str(ws),
        data_dir=data,
        meta_dir=meta,
        command_timeout=60,
        tool_permission_mode="auto",
        command_sandbox="subprocess",
        command_allowlist="",
        credential_store_mode="db",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _raw_overrides(db):
    return json.loads(repo.get_meta(db, "runtime_overrides") or "{}")


def _raw_mcp(db):
    return json.loads(repo.get_meta(db, "mcp_servers") or "[]")


def _assert_no_plaintext(raw_text: str, secrets: list[str]):
    for secret in secrets:
        assert secret not in raw_text, f"明文密钥泄漏到 DB：{secret}"


# ---------------- 编解码 ----------------


def test_encode_decode_overrides_roundtrip_and_no_plaintext(db, fake_backend):
    data = {
        "deepseek_api_key": "sk-top-secret",
        "embedding_api_key": "sk-embed-legacy",
        "providers": [
            {
                "id": "p1",
                "api_key": "sk-provider",
                "headers": {"Authorization": "Bearer hdr-secret", "X-Custom": "plain"},
            }
        ],
        "embedding_models": [{"id": "e1", "api_key": "sk-embed-entry"}],
        "reranker_models": [{"id": "r1", "api_key": "sk-rerank-entry"}],
        "chat_temperature": 0.3,
    }
    encoded = ss.encode_overrides(db, data)
    # 不改原对象
    assert data["deepseek_api_key"] == "sk-top-secret"
    assert ss.is_ref(encoded["deepseek_api_key"])
    assert ss.is_ref(encoded["embedding_api_key"])
    assert ss.is_ref(encoded["providers"][0]["api_key"])
    assert ss.is_ref(encoded["providers"][0]["headers"]["Authorization"])
    assert encoded["providers"][0]["headers"]["X-Custom"] == "plain"
    assert ss.is_ref(encoded["embedding_models"][0]["api_key"])
    assert ss.is_ref(encoded["reranker_models"][0]["api_key"])
    assert encoded["chat_temperature"] == 0.3
    _assert_no_plaintext(
        json.dumps(encoded, ensure_ascii=False),
        ["sk-top-secret", "sk-embed-legacy", "sk-provider", "hdr-secret", "sk-embed-entry", "sk-rerank-entry"],
    )
    assert len(fake_backend.items) == 6
    decoded = ss.decode_overrides(db, encoded)
    assert decoded == data


def test_decode_missing_or_broken_ref_returns_empty(db, fake_backend):
    data = {"deepseek_api_key": ss.make_ref("overrides:deepseek_api_key")}
    assert ss.decode_overrides(db, data)["deepseek_api_key"] == ""
    # 密文损坏也不抛异常
    fake_backend.items["overrides:deepseek_api_key"] = "enc:broken"
    assert ss.decode_overrides(db, data)["deepseek_api_key"] == ""


# ---------------- runtime_overrides 持久化 ----------------


def test_save_overrides_os_mode_stores_refs_and_load_decodes(db, fake_backend, tmp_path):
    settings = _settings(tmp_path)
    rc.save_overrides(
        db,
        {
            "credential_store_mode": "os",
            "deepseek_api_key": "sk-ds-1",
            "providers": [
                {
                    "id": "p1",
                    "name": "P1",
                    "type": "chat",
                    "base_url": "https://x.invalid",
                    "api_key": "sk-p1",
                    "model": "m1",
                    "models": ["m1"],
                }
            ],
            "embedding_models": [
                {
                    "id": "e1",
                    "name": "E1",
                    "provider": "api",
                    "base_url": "https://e.invalid",
                    "api_key": "sk-e1",
                    "model": "emb",
                }
            ],
        },
        settings=settings,
    )
    raw = _raw_overrides(db)
    assert raw["credential_store_mode"] == "os"
    assert ss.is_ref(raw["deepseek_api_key"])
    assert ss.is_ref(raw["providers"][0]["api_key"])
    assert ss.is_ref(raw["embedding_models"][0]["api_key"])
    _assert_no_plaintext(
        json.dumps(raw, ensure_ascii=False), ["sk-ds-1", "sk-p1", "sk-e1"]
    )
    # 进程内仍是明文
    assert rc.get_overrides()["deepseek_api_key"] == "sk-ds-1"
    assert rc.get_overrides()["providers"][0]["api_key"] == "sk-p1"
    assert rc.get_providers(settings)[0]["api_key"] == "sk-p1"

    # 模拟进程重启：清空内存后从 DB 重新加载 → 明文恢复
    rc._overrides = {}
    loaded = rc.load_overrides(db)
    assert loaded["deepseek_api_key"] == "sk-ds-1"
    assert loaded["providers"][0]["api_key"] == "sk-p1"
    assert rc.get_overrides()["embedding_models"][0]["api_key"] == "sk-e1"

    # 前端掩码回传（****）不丢密钥、库里也不落明文
    rc.save_overrides(
        db,
        {"providers": [{"id": "p1", "api_key": "****", "model": "m1", "type": "chat"}]},
        settings=settings,
    )
    assert rc.get_overrides()["providers"][0]["api_key"] == "sk-p1"
    raw2 = _raw_overrides(db)
    _assert_no_plaintext(json.dumps(raw2, ensure_ascii=False), ["sk-ds-1", "sk-p1", "sk-e1"])

    status = ss.store_status(db, settings)
    assert status["mode"] == "os"
    assert status["plaintext"]["total"] == 0
    assert status["refs"]["overrides"] >= 3
    assert status["stored_secrets"] >= 3
    assert "sk-" not in json.dumps(status, ensure_ascii=False)

    # 切回 db：明文写回并清空密文
    rc.save_overrides(db, {"credential_store_mode": "db"}, settings=settings)
    raw3 = _raw_overrides(db)
    assert raw3["credential_store_mode"] == "db"
    assert raw3["deepseek_api_key"] == "sk-ds-1"
    assert raw3["providers"][0]["api_key"] == "sk-p1"
    assert ss._load_meta(db)["items"] == {}
    after = ss.store_status(db, settings)
    assert after["mode"] == "db" and after["refs"]["total"] == 0


def test_unavailable_backend_keeps_plaintext_and_blocks_os_mode(db, tmp_path):
    ss.set_backend_for_tests(UnavailableBackend())
    settings = _settings(tmp_path)
    merged = rc.save_overrides(
        db,
        {"credential_store_mode": "os", "deepseek_api_key": "sk-plain"},
        settings=settings,
    )
    assert "credential_store_mode" not in merged  # 无可用凭据库 → 忽略 os
    raw = _raw_overrides(db)
    assert raw["deepseek_api_key"] == "sk-plain"
    assert "credential_store_mode" not in raw
    with pytest.raises(RuntimeError):
        ss.migrate_to_os(db)


# ---------------- MCP 服务器配置 ----------------


def test_mcp_servers_encode_decode_and_api_masking(db, fake_backend, monkeypatch):
    from app.agent.service.mcp import McpMixin
    from app.api import advanced as advanced_api
    from app.api.advanced import router as advanced_router
    from app.mcp_secrets import SECRET_MASK

    store = {"mcp_servers": "[]"}
    monkeypatch.setattr(
        "app.api.advanced.repo.get_meta", lambda _db, key: store.get(key)
    )
    monkeypatch.setattr(
        "app.api.advanced.repo.set_meta", lambda _db, key, value: store.__setitem__(key, value)
    )
    # secret_store 通过 `app.db.repository` 访问 meta；让它与上面的 store 同源
    monkeypatch.setattr("app.db.repository.get_meta", lambda _db, key: store.get(key))
    monkeypatch.setattr(
        "app.db.repository.set_meta", lambda _db, key, value: store.__setitem__(key, value)
    )
    monkeypatch.setattr(rc, "_overrides", {"credential_store_mode": "os"})

    class _FakeAgent:
        def mcp_status(self):
            return {}

        def refresh(self):
            pass

        def connect_mcp_servers(self, _db, ids=None):
            return {"status": {}}

    app = FastAPI()
    app.include_router(advanced_router)
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[advanced_api.get_agent_service] = lambda: _FakeAgent()
    client = TestClient(app)

    payload = {
        "servers": [
            {
                "id": "github",
                "name": "GitHub",
                "type": "http",
                "url": "https://example.invalid/mcp",
                "enabled": True,
                "env": {"GITHUB_TOKEN": "ghp_secret", "MODE": "fast"},
                "headers": {"Authorization": "Bearer hdr_secret"},
            }
        ]
    }
    saved = client.put("/mcp", json=payload)
    assert saved.status_code == 200
    assert saved.json()["servers"][0]["headers"]["Authorization"] == SECRET_MASK
    persisted = json.loads(store["mcp_servers"])
    srv = persisted[0]
    assert ss.is_ref(srv["headers"]["Authorization"])
    assert ss.is_ref(srv["env"]["GITHUB_TOKEN"])
    assert srv["env"]["MODE"] == "fast"
    _assert_no_plaintext(store["mcp_servers"], ["ghp_secret", "hdr_secret"])

    listed = client.get("/mcp").json()["servers"]
    assert listed[0]["headers"]["Authorization"] == SECRET_MASK
    assert listed[0]["env"]["GITHUB_TOKEN"] == SECRET_MASK
    assert listed[0]["env"]["MODE"] == "fast"

    # 掩码回传：保留原密钥且仍以引用落库
    listed[0]["env"]["MODE"] = "slow"
    saved2 = client.put("/mcp", json={"servers": listed})
    assert saved2.status_code == 200
    persisted2 = json.loads(store["mcp_servers"])
    assert persisted2[0]["env"]["MODE"] == "slow"
    assert ss.is_ref(persisted2[0]["headers"]["Authorization"])
    _assert_no_plaintext(store["mcp_servers"], ["ghp_secret", "hdr_secret"])

    # MCP 连接加载时解回明文
    loaded = McpMixin._load_mcp_servers(object())
    assert loaded[0]["headers"]["Authorization"] == "Bearer hdr_secret"
    assert loaded[0]["env"]["GITHUB_TOKEN"] == "ghp_secret"


# ---------------- 迁移 / 回迁 / GC ----------------


def test_migrate_to_os_and_back_idempotent(db, fake_backend):
    repo.set_meta(
        db,
        "runtime_overrides",
        json.dumps({"deepseek_api_key": "sk-a", "chat_temperature": 0.5}),
    )
    repo.set_meta(
        db,
        "mcp_servers",
        json.dumps(
            [
                {
                    "id": "s1",
                    "type": "http",
                    "url": "https://x.invalid",
                    "env": {"API_KEY": "mcp-secret"},
                    "headers": {},
                }
            ]
        ),
    )
    before = ss.store_status(db)
    assert before["plaintext"]["overrides"] == 1
    assert before["plaintext"]["mcp_servers"] == 1
    assert before["mode"] == "db"

    migrated = ss.migrate_to_os(db)
    assert migrated == {"overrides": 1, "mcp_servers": 1}
    raw_ov = _raw_overrides(db)
    raw_mcp = _raw_mcp(db)
    assert ss.is_ref(raw_ov["deepseek_api_key"])
    assert raw_ov["chat_temperature"] == 0.5
    assert ss.is_ref(raw_mcp[0]["env"]["API_KEY"])
    _assert_no_plaintext(repo.get_meta(db, "runtime_overrides"), ["sk-a"])
    _assert_no_plaintext(repo.get_meta(db, "mcp_servers"), ["mcp-secret"])
    # 幂等
    again = ss.migrate_to_os(db)
    assert again == {"overrides": 0, "mcp_servers": 0}
    assert ss.decode_overrides(db, raw_ov)["deepseek_api_key"] == "sk-a"
    assert ss.decode_mcp_servers(db, raw_mcp)[0]["env"]["API_KEY"] == "mcp-secret"

    decoded = ss.migrate_to_db(db)
    assert decoded == {"overrides": 1, "mcp_servers": 1}
    assert _raw_overrides(db)["deepseek_api_key"] == "sk-a"
    assert _raw_mcp(db)[0]["env"]["API_KEY"] == "mcp-secret"
    assert ss._load_meta(db)["items"] == {}


def test_gc_orphans_removes_unreferenced_blobs(db, fake_backend):
    data = {"deepseek_api_key": "sk-1", "exa_api_key": "sk-2"}
    encoded = ss.encode_overrides(db, data)
    assert len(ss._load_meta(db)["items"]) == 2
    # 去掉 exa_api_key 引用后 GC
    encoded.pop("exa_api_key")
    repo.set_meta(db, "runtime_overrides", json.dumps(encoded))
    removed = ss.gc_orphans(db)
    assert removed == 1
    assert list(ss._load_meta(db)["items"].keys()) == ["overrides:deepseek_api_key"]


# ---------------- API ----------------


def test_secret_store_api_status_migrate_revert(db, fake_backend, tmp_path):
    from app.api import settings as settings_api
    from app.api.settings import router as settings_router
    from app.api_auth import get_active_token

    settings = _settings(tmp_path)
    repo.set_meta(
        db,
        "runtime_overrides",
        json.dumps({"deepseek_api_key": "sk-api-1", "tool_permission_mode": "auto"}),
    )
    app = FastAPI()
    app.include_router(settings_router)
    app.dependency_overrides[get_db] = lambda: db
    original = settings_api.get_settings
    settings_api.get_settings = lambda: settings
    try:
        client = TestClient(app)
        status = client.get("/settings/secret-store")
        assert status.status_code == 200
        body = status.json()
        assert body["available"] is True and body["backend"] == "fake"
        assert body["mode"] == "db"
        assert body["plaintext"]["overrides"] == 1
        assert "sk-api-1" not in status.text

        token = get_active_token()
        headers = {"X-Zhiwen-Token": token} if token else {}
        # conftest 给 TestClient 默认注入了测试令牌；显式清空 Authorization 验证 401
        unauth = client.post(
            "/settings/secret-store/migrate", headers={"Authorization": ""}
        )
        assert unauth.status_code == 401
        migrated = client.post("/settings/secret-store/migrate", headers=headers)
        assert migrated.status_code == 200
        payload = migrated.json()
        assert payload["ok"] is True
        assert payload["migrated"]["overrides"] == 1
        assert payload["status"]["mode"] == "os"
        assert payload["status"]["plaintext"]["total"] == 0
        assert payload["status"]["refs"]["overrides"] == 1
        raw = _raw_overrides(db)
        assert ss.is_ref(raw["deepseek_api_key"])
        assert "sk-api-1" not in json.dumps(raw, ensure_ascii=False)
        # 内存里仍是明文（迁移后重新加载过）
        assert rc.get_overrides()["deepseek_api_key"] == "sk-api-1"

        reverted = client.post("/settings/secret-store/revert", headers=headers)
        assert reverted.status_code == 200
        assert reverted.json()["status"]["mode"] == "db"
        assert _raw_overrides(db)["deepseek_api_key"] == "sk-api-1"
        assert ss._load_meta(db)["items"] == {}
    finally:
        settings_api.get_settings = original
        rc._overrides = {}


# ---------------- Windows DPAPI ----------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_dpapi_roundtrip_and_name_binding():
    backend = ss._DpapiBackend()
    assert backend.available()
    token = backend.put("overrides:deepseek_api_key", "sk-秘密-123")
    assert token and token != "sk-秘密-123"
    assert backend.get("overrides:deepseek_api_key", token) == "sk-秘密-123"
    with pytest.raises(Exception):
        backend.get("overrides:other_key", token)
    with pytest.raises(Exception):
        backend.get("overrides:deepseek_api_key", "not-base64!!")
    with pytest.raises(Exception):
        backend.get("overrides:deepseek_api_key", base64.b64encode(b"junk").decode())

"""本地模型运行时测试：Worker HTTP 接口、Runtime 客户端、注册表回退选择。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.documents import Document


def _load_worker():
    path = Path(__file__).resolve().parents[1] / "scripts" / "dev" / "local_model_worker.py"
    spec = importlib.util.spec_from_file_location("zhiwen_local_model_worker_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeArray:
    def __init__(self, rows):
        self._rows = rows

    def tolist(self):
        return self._rows


class _FakeEmbedder:
    def __init__(self):
        self.calls = []

    def encode(
        self,
        texts,
        *,
        normalize_embeddings=True,
        batch_size=32,
        show_progress_bar=False,
        convert_to_numpy=True,
    ):
        self.calls.append(
            {
                "texts": list(texts),
                "normalize": normalize_embeddings,
                "batch_size": batch_size,
            }
        )
        return _FakeArray([[float(len(t)), 1.0, 0.5] for t in texts])


class _FakeReranker:
    def __init__(self):
        self.calls = []

    def predict(self, pairs, *, batch_size=8, show_progress_bar=False):
        self.calls.append(list(pairs))
        return [float(len(doc)) for _query, doc in pairs]


def test_worker_http_endpoints_with_fake_models(monkeypatch):
    from fastapi.testclient import TestClient

    worker = _load_worker()
    embedder = _FakeEmbedder()
    reranker = _FakeReranker()
    monkeypatch.setitem(worker._state, "embedding_model", embedder)
    monkeypatch.setitem(worker._state, "reranker_model", reranker)
    monkeypatch.setitem(worker._state, "embedding_error", "")
    worker.configure(
        embedding_model_dir="/models/embed", reranker_cache_dir="/models/rerank"
    )
    client = TestClient(worker.app)

    health = client.get("/health")
    assert health.status_code == 200
    data = health.json()
    assert data["status"] == "ok" and data["model_ready"] is True
    assert data["embedding_loaded"] is True and data["reranker_loaded"] is True
    assert data["embedding_model_dir"] == "/models/embed"
    assert data["reranker_cache_dir"] == "/models/rerank"

    single = client.post("/embed_query", json={"text": "abc"})
    assert single.status_code == 200
    vector = single.json()["embedding"]
    expected_text = worker.QUERY_PREFIX + "abc"
    assert vector == [float(len(expected_text)), 1.0, 0.5]
    assert embedder.calls[-1]["texts"] == [expected_text]
    assert embedder.calls[-1]["normalize"] is True
    assert embedder.calls[-1]["batch_size"] == 1

    queries = client.post("/embed_queries", json={"texts": ["a", " "], "batch_size": 2})
    assert queries.status_code == 200
    rows = queries.json()["embeddings"]
    assert rows == [
        [float(len(worker.QUERY_PREFIX + "a")), 1.0, 0.5],
        [float(len(worker.QUERY_PREFIX + " ")), 1.0, 0.5],
    ]
    assert embedder.calls[-1]["batch_size"] == 2

    docs = client.post("/embed_documents", json={"texts": ["文档一", "文档二"]})
    assert docs.status_code == 200
    assert docs.json()["embeddings"] == [
        [float(len("文档一")), 1.0, 0.5],
        [float(len("文档二")), 1.0, 0.5],
    ]
    assert embedder.calls[-1]["texts"] == ["文档一", "文档二"]

    reranked = client.post(
        "/rerank",
        json={"query": "q", "documents": ["短", "更长一些的文档", "中等长度文本"], "top_k": 2},
    )
    assert reranked.status_code == 200
    results = reranked.json()["results"]
    assert [r["index"] for r in results] == [1, 2]
    assert results[0]["relevance_score"] == float(len("更长一些的文档"))
    assert len(results) == 2

    assert client.post("/rerank", json={"query": "q", "documents": []}).json() == {
        "results": []
    }

    # 模型未配置/加载失败 → 503（不是 500）
    monkeypatch.setitem(worker._state, "embedding_model", None)
    monkeypatch.setitem(worker._state, "embedding_model_dir", "")
    failed = client.post("/embed_query", json={"text": "x"})
    assert failed.status_code == 503
    assert "本地嵌入失败" in failed.json()["detail"]
    monkeypatch.setitem(worker._state, "reranker_model", None)
    monkeypatch.setitem(worker._state, "reranker_cache_dir", "")
    failed_rerank = client.post("/rerank", json={"query": "q", "documents": ["a"]})
    assert failed_rerank.status_code == 503
    assert "本地重排失败" in failed_rerank.json()["detail"]


def test_worker_resolve_snapshot_dir(tmp_path):
    worker = _load_worker()
    cache = tmp_path / "models--BAAI--bge-reranker-v2-m3"
    snapshot = cache / "snapshots" / "abc123"
    snapshot.mkdir(parents=True)
    (cache / "refs").mkdir()
    (cache / "refs" / "main").write_text("abc123", encoding="utf-8")
    assert worker._resolve_snapshot_dir(cache) == snapshot
    (cache / "refs" / "main").unlink()
    assert worker._resolve_snapshot_dir(cache) == snapshot
    (cache / "snapshots" / "abc123").rename(cache / "snapshots" / "other")
    assert worker._resolve_snapshot_dir(cache) == cache / "snapshots" / "other"
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError):
        worker._resolve_snapshot_dir(empty)


def _mock_runtime_transport(monkeypatch, state: dict):
    from app import network

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(
            (request.url.path, json.loads(request.content.decode("utf-8") or "{}"))
        )
        if state.get("fail_first") and len(state["requests"]) == 1:
            return httpx.Response(500, json={"detail": "loading"})
        path = request.url.path
        payload = json.loads(request.content.decode("utf-8") or "{}")
        if path == "/embed_query":
            return httpx.Response(200, json={"embedding": [0.1, 0.2, 0.3]})
        if path == "/embed_documents":
            texts = payload.get("texts") or []
            return httpx.Response(
                200,
                json={"embeddings": [[float(len(t)), 1.0] for t in texts]},
            )
        if path == "/embed_queries":
            texts = payload.get("texts") or []
            return httpx.Response(
                200,
                json={"embeddings": [[float(len(t)), 2.0] for t in texts]},
            )
        if path == "/rerank":
            docs = payload.get("documents") or []
            results = [
                {"index": i, "relevance_score": float(len(d))}
                for i, d in enumerate(docs)
                if len(d) >= 2
            ]
            results.sort(key=lambda item: item["relevance_score"], reverse=True)
            return httpx.Response(
                200, json={"results": results[: int(payload.get("top_k") or 4)]}
            )
        return httpx.Response(404, json={"detail": "not found"})

    def factory(*, timeout=300.0, follow_redirects=False, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(network, "make_local_client", factory)
    monkeypatch.setattr(network, "make_httpx_client", factory)


def test_runtime_embeddings_and_reranker_clients(monkeypatch):
    from app.rag.embeddings import RuntimeBGEEmbeddings
    from app.rag.reranker import RuntimeReranker

    state = {"requests": [], "fail_first": False}
    _mock_runtime_transport(monkeypatch, state)

    embeddings = RuntimeBGEEmbeddings("http://127.0.0.1:8091", timeout=30)
    assert embeddings.device == "local-runtime"
    assert embeddings.dimension == 3
    assert embeddings.embed_query("hi") == [0.1, 0.2, 0.3]
    assert embeddings.embed_documents(["a", "bb", "ccc"], batch_size=2) == [
        [1.0, 1.0],
        [2.0, 1.0],
        [3.0, 1.0],
    ]
    # 分批：batch_size=2 → 两次 /embed_documents
    doc_calls = [p for p in state["requests"] if p[0] == "/embed_documents"]
    assert [len(c[1]["texts"]) for c in doc_calls] == [2, 1]
    assert embeddings.embed_queries(["q", "wwww"], batch_size=1) == [
        [1.0, 2.0],
        [4.0, 2.0],
    ]
    assert embeddings.embed_documents([]) == []
    assert embeddings.embed_queries([]) == []

    reranker = RuntimeReranker("http://127.0.0.1:8091", timeout=30)
    docs = [
        Document(page_content="a", metadata={"id": 0}),
        Document(page_content="longer", metadata={"id": 1}),
        Document(page_content="mid", metadata={"id": 2}),
    ]
    out = reranker.rerank("q", docs, top_k=2)
    assert [d.metadata["id"] for d in out] == [1, 2]
    assert out[0].metadata["rerank_score"] == 6.0
    assert out[1].metadata["rerank_score"] == 3.0
    assert reranker.rerank("q", [], top_k=2) == []
    # 服务端结果不足 top_k 时用未打分文档补齐
    out_fill = reranker.rerank("q", docs, top_k=3)
    assert len(out_fill) == 3
    assert all("rerank_score" in d.metadata for d in out_fill[:2])

    # 首次失败自动 kick 运行时并重试
    kicks: list[bool] = []

    class _FakeSup:
        def ensure_local_model_runtime(self, enabled=True):
            kicks.append(bool(enabled))
            return {"action": "reused"}

    monkeypatch.setattr(
        "app.extension_supervisor.get_supervisor_if_started", lambda: _FakeSup()
    )
    monkeypatch.setattr("time.sleep", lambda _s: None)
    state2 = {"requests": [], "fail_first": True}
    _mock_runtime_transport(monkeypatch, state2)
    embeddings2 = RuntimeBGEEmbeddings("http://127.0.0.1:8091", timeout=30)
    assert embeddings2.embed_query("retry") == [0.1, 0.2, 0.3]
    assert kicks == [True]
    assert len(state2["requests"]) == 2


def _write_kb_manifest_with_runtime(tmp_path, monkeypatch):
    ext_root = tmp_path / "extensions"
    ext_dir = ext_root / "knowledge_base"
    (ext_dir / "models" / "bge-base-zh-v1.5").mkdir(parents=True)
    (ext_dir / "models" / "bge-base-zh-v1.5" / "config.json").write_text("{}", encoding="utf-8")
    (ext_dir / "models" / "models--BAAI--bge-reranker-v2-m3").mkdir(parents=True)
    (
        ext_dir / "models" / "models--BAAI--bge-reranker-v2-m3" / "config.json"
    ).write_text("{}", encoding="utf-8")
    (ext_dir / "runtime" / "python").mkdir(parents=True)
    (ext_dir / "runtime" / "python" / "python.exe").write_text("x", encoding="utf-8")
    (ext_dir / "local_model_worker.py").write_text("print('worker')", encoding="utf-8")
    (ext_dir / "opensearch" / "bin").mkdir(parents=True)
    (ext_dir / "opensearch" / "bin" / "opensearch.bat").write_text("x", encoding="utf-8")
    manifest = {
        "schema": 1,
        "id": "knowledge_base",
        "name": "KB",
        "version": "1.1.0",
        "kind": "local",
        "config": {
            "opensearch_home": "opensearch",
            "embedding_model_dir": "models/bge-base-zh-v1.5",
            "reranker_cache_dir": "models/models--BAAI--bge-reranker-v2-m3",
            "local_model_runtime_python": "runtime/python/python.exe",
            "local_model_runtime_script": "local_model_worker.py",
        },
        "health": {"type": "http", "url": "http://127.0.0.1:9200/_cluster/health"},
    }
    (ext_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root))
    settings = SimpleNamespace(
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        embedding_model_dir=ext_dir / "models" / "bge-base-zh-v1.5",
        reranker_cache_dir=ext_dir / "models" / "models--BAAI--bge-reranker-v2-m3",
        embedding_fp16=False,
    )
    return settings, ext_dir


def test_model_registry_selects_runtime_when_declared(tmp_path, monkeypatch):
    from app import runtime_config
    from app.rag import model_registry

    monkeypatch.setattr(runtime_config, "_overrides", {})
    for key in (
        "LOCAL_MODEL_RUNTIME_URL",
        "ZHIWEN_LOCAL_MODEL_RUNTIME_FORCE",
        "EMBEDDING_MODEL_DIR",
        "RERANKER_CACHE_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    settings, _ = _write_kb_manifest_with_runtime(tmp_path, monkeypatch)

    # 进程内有 sentence-transformers → 默认仍走进程内本地模型（开发环境）
    monkeypatch.setattr(model_registry, "_inprocess_st_available", lambda: True)
    monkeypatch.setattr(
        model_registry,
        "LocalBGEEmbeddings",
        lambda *a, **k: SimpleNamespace(device="cpu", dimension=768),
    )
    monkeypatch.setattr(model_registry, "LocalReranker", lambda *a, **k: "local-rerank")
    local_emb = model_registry.build_embeddings({}, settings)
    assert local_emb.device == "cpu" and local_emb.dimension == 768
    assert model_registry.build_reranker({}, settings) == "local-rerank"

    # 冻结核心（无 sentence-transformers）→ 自动走扩展目录内的本地模型运行时
    monkeypatch.setattr(model_registry, "_inprocess_st_available", lambda: False)
    emb = model_registry.build_embeddings({}, settings)
    rerank = model_registry.build_reranker({}, settings)
    assert isinstance(emb, model_registry.RuntimeBGEEmbeddings)
    assert isinstance(rerank, model_registry.RuntimeReranker)
    assert emb.base_url == "http://127.0.0.1:8091"

    # 强制开关 + 显式运行时 URL
    monkeypatch.setenv("ZHIWEN_LOCAL_MODEL_RUNTIME_FORCE", "1")
    monkeypatch.setenv("LOCAL_MODEL_RUNTIME_URL", "http://127.0.0.1:9999")
    emb2 = model_registry.build_embeddings({}, settings)
    assert isinstance(emb2, model_registry.RuntimeBGEEmbeddings)
    assert emb2.base_url == "http://127.0.0.1:9999"

    # API 条目始终优先（不受运行时影响）
    api_emb = model_registry.build_embeddings(
        {"provider": "api", "base_url": "https://api.example.com/v1", "api_key": "k"}, settings
    )
    assert isinstance(api_emb, model_registry.APIBGEEmbeddings)


def test_supervisor_ensure_local_model_runtime(tmp_path, monkeypatch):
    from app import extension_supervisor as sup_mod
    from app import runtime_config
    from app.extension_supervisor import ExtensionSupervisor

    settings, ext_dir = _write_kb_manifest_with_runtime(tmp_path, monkeypatch)
    for key, value in {
        "opensearch_url": "http://127.0.0.1:19200",
        "paddle_ocr_url": "http://127.0.0.1:18090",
        "paddle_ocr_lazy_start": True,
        "paddle_ocr_prewarm_on_start": False,
        "paddle_ocr_device": "cpu",
        "paddle_ocr_idle_timeout_s": 600,
        "paddle_ocr_pages_per_process": 300,
    }.items():
        setattr(settings, key, value)
    monkeypatch.setattr(runtime_config, "_overrides", {"knowledge_base_enabled": True})
    env = {"ZHIWEN_EXTENSIONS_DIR": str(ext_dir.parent)}
    sup = ExtensionSupervisor(settings, env=env, platform="win32", reconcile_interval_s=60)

    probe_state = {"ok": False}
    monkeypatch.setattr(
        sup,
        "_probe_local_model_runtime",
        lambda url=None, timeout=1.5: {"ok": probe_state["ok"], "detail": "" if probe_state["ok"] else "down"},
    )
    spawned: list[dict] = []
    fake_proc = SimpleNamespace(pid=4242, poll=lambda: None)
    monkeypatch.setattr(
        sup,
        "_spawn_local_model_runtime",
        lambda info: spawned.append(info) or fake_proc,
    )

    first = sup.ensure_local_model_runtime(True)
    assert first["action"] == "started" and first["pid"] == 4242
    assert len(spawned) == 1
    assert str(spawned[0]["embedding_model_dir"]).endswith("bge-base-zh-v1.5")
    assert str(spawned[0]["reranker_cache_dir"]).endswith("models--BAAI--bge-reranker-v2-m3")
    assert sup.status_for("local_models")["state"] == "starting"

    # 启动中不重复拉起
    assert sup.ensure_local_model_runtime(True)["action"] == "starting"
    assert len(spawned) == 1

    # 就绪后复用
    probe_state["ok"] = True
    assert sup.ensure_local_model_runtime(True)["action"] == "reused"
    assert sup.status_for("local_models")["state"] == "running"

    # 停止自有进程（mock taskkill，绝不触碰真实 PID）
    killed: list[list[str]] = []
    monkeypatch.setattr(
        sup_mod.subprocess,
        "run",
        lambda cmd, **kwargs: killed.append(list(cmd)) or SimpleNamespace(returncode=0),
    )
    stopped = sup.ensure_local_model_runtime(False)
    assert stopped["action"] == "stopped" and stopped["ok"] is True
    assert sup.status_for("local_models")["state"] == "disabled"
    assert killed and "taskkill" in killed[0][0]

    # 未声明运行时（无 manifest）→ none，不拉起
    empty_env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "no-ext")}
    sup_none = ExtensionSupervisor(settings, env=empty_env, platform="win32", reconcile_interval_s=60)
    spawned_none: list[dict] = []
    monkeypatch.setattr(
        sup_none, "_spawn_local_model_runtime", lambda info: spawned_none.append(info)
    )
    none_result = sup_none.ensure_local_model_runtime(True)
    assert none_result["action"] == "none" and spawned_none == []
    assert sup_none.status_for("local_models")["state"] == "none"

"""扩展交付补齐：镜像设置、目录验签/远程获取、取消/断点续传、接入已有服务。"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import extension_attach
from app import extension_installer as installer
from app import extension_provisioning as provisioning
from app import runtime_config
from app.extensions import (
    extensions_dir,
    load_catalog,
    manifest_entry_detail,
    read_manifest_state,
    resolve_knowledge_base_workspace,
    resolve_local_model_runtime,
    resolve_opensearch_url,
)


# ---------------------------------------------------------------------- 工具


class _State:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.hits: dict[str, int] = {}
        self.ranges: list[str] = []
        self.truncate_once: set[str] = set()
        self.slow: set[str] = set()


@pytest.fixture
def http_server():
    state = _State()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            state.hits[path] = state.hits.get(path, 0) + 1
            if path == "/_cluster/health":
                self._json(200, {"cluster_name": "test", "status": "green"})
                return
            if path == "/health":
                self._json(200, {"status": "ok", "model_ready": True})
                return
            data = state.files.get(path)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            range_header = self.headers.get("Range")
            start = 0
            if range_header:
                state.ranges.append(range_header)
                if range_header.startswith("bytes="):
                    start = int(range_header[6:].split("-", 1)[0] or 0)
                if start >= len(data):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(data)}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
            body = data[start:]
            try:
                if path in state.slow:
                    for i in range(0, len(body), 65536):
                        self.wfile.write(body[i : i + 65536])
                        self.wfile.flush()
                        time.sleep(0.03)
                elif path in state.truncate_once:
                    state.truncate_once.discard(path)
                    cut = len(body) // 2 if len(body) > 1024 * 1024 else max(1, len(body) // 3)
                    self.wfile.write(body[:cut])
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _json(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, state, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _load_sign_script():
    path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "dev"
        / "sign_extension_catalog.py"
    )
    spec = importlib.util.spec_from_file_location("zhiwen_sign_catalog_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _catalog_payload():
    return {
        "schema": 1,
        "extensions": [
            {
                "id": "ocr",
                "version": "1.2.0",
                "url": "https://example.com/ocr-1.2.0.zip",
                "sha256": "a" * 64,
                "name": "OCR 扩展",
            }
        ],
    }


# ---------------------------------------------------------------------- 目录验签 / 远程获取


def test_catalog_signature_valid_and_rejected(tmp_path, monkeypatch):
    signer = _load_sign_script()
    private_b64, public_b64 = signer.generate_keypair()
    signed = signer.sign_catalog(_catalog_payload(), private_b64)
    assert signer.verify_catalog(signed, public_b64) is True
    catalog_file = tmp_path / "catalog.json"
    catalog_file.write_text(json.dumps(signed, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG", str(catalog_file))
    monkeypatch.delenv("ZHIWEN_EXTENSION_CATALOG_URL", raising=False)
    monkeypatch.delenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", raising=False)
    # 未配置公钥：不验签，照常读取
    entries = load_catalog()
    assert [e["id"] for e in entries] == ["ocr"]
    assert entries[0]["version"] == "1.2.0"

    # 配置正确公钥（env）：验签通过
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", public_b64)
    assert len(load_catalog()) == 1

    # 通过 settings 配置公钥同样生效
    monkeypatch.delenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", raising=False)
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = SimpleNamespace(extension_catalog_public_key=public_b64)
    assert len(load_catalog(settings=settings)) == 1

    # 篡改内容 → 拒收
    tampered = dict(signed)
    tampered["extensions"] = [dict(signed["extensions"][0], version="9.9.9")]
    catalog_file.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", public_b64)
    assert load_catalog() == []

    # 缺少 signature → 拒收
    catalog_file.write_text(json.dumps(_catalog_payload(), ensure_ascii=False), encoding="utf-8")
    assert load_catalog() == []

    # 错误公钥 / 畸形公钥 → 拒收（不崩溃）
    catalog_file.write_text(json.dumps(signed, ensure_ascii=False), encoding="utf-8")
    _, other_public = signer.generate_keypair()
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", other_public)
    assert load_catalog() == []
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", "not-base64!!!")
    assert load_catalog() == []

    # PEM 格式公钥也可用
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64

    raw_priv = base64.b64decode(private_b64)
    pem_pub = (
        Ed25519PrivateKey.from_private_bytes(raw_priv)
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", pem_pub)
    assert len(load_catalog()) == 1


def test_catalog_remote_fetch_with_settings_and_cache(http_server, monkeypatch):
    from app import extensions as ext_mod

    base, state, _server = http_server
    signer = _load_sign_script()
    private_b64, public_b64 = signer.generate_keypair()
    signed = signer.sign_catalog(_catalog_payload(), private_b64)
    state.files["/catalog.json"] = json.dumps(signed, ensure_ascii=False).encode("utf-8")
    url = f"{base}/catalog.json"

    ext_mod._catalog_remote_cache.clear()
    for key in (
        "ZHIWEN_EXTENSION_CATALOG",
        "ZHIWEN_EXTENSION_CATALOG_URL",
        "ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(runtime_config, "_overrides", {})

    settings = SimpleNamespace(
        extension_catalog_url=url,
        extension_catalog_public_key=public_b64,
    )
    entries = load_catalog(settings=settings)
    assert [e["id"] for e in entries] == ["ocr"]
    assert state.hits["/catalog.json"] == 1

    # TTL 内命中缓存（不再请求）
    assert len(load_catalog(settings=settings)) == 1
    assert state.hits["/catalog.json"] == 1

    # 环境变量优先于设置页
    state.files["/other.json"] = json.dumps(
        signer.sign_catalog(
            {"extensions": [{"id": "ocr", "version": "2.0.0", "url": f"{base}/x.zip"}]},
            private_b64,
        ),
        ensure_ascii=False,
    ).encode("utf-8")
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_URL", f"{base}/other.json")
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_PUBLIC_KEY", public_b64)
    entries_env = load_catalog(settings=settings)
    assert entries_env[0]["version"] == "2.0.0"

    # 远程不可达且无缓存 → 空目录（不抛异常）
    ext_mod._catalog_remote_cache.clear()
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG_URL", f"{base}/missing.json")
    assert load_catalog() == []

    # 配置页存了非法 URL（非 http/https）→ 空目录
    bad_settings = SimpleNamespace(extension_catalog_url="ftp://x/catalog.json")
    monkeypatch.delenv("ZHIWEN_EXTENSION_CATALOG_URL", raising=False)
    assert load_catalog(settings=bad_settings) == []


# ---------------------------------------------------------------------- 镜像 / 设置项


def test_provisioning_settings_mirrors_and_str_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    monkeypatch.delenv("ZHIWEN_PROVISION_PIP_INDEX_URL", raising=False)
    monkeypatch.delenv("ZHIWEN_PROVISION_PADDLE_INDEX_URL", raising=False)
    monkeypatch.delenv("ZHIWEN_PROVISION_TORCH_INDEX_URL", raising=False)
    settings = SimpleNamespace(
        provisioning_opensearch_url="https://os.mirror/opensearch.zip",
        provisioning_python_url="https://py.mirror/python.tar.gz",
        provisioning_pip_index_url="https://pip.mirror/simple",
        provisioning_paddle_index_url="https://paddle.mirror/cpu",
        provisioning_torch_index_url="https://torch.mirror/whl/cpu",
        provisioning_model_sources="huggingface",
        provisioning_hf_endpoint="https://hf.mirror",
        provisioning_modelscope_endpoint="https://ms.mirror",
        provisioning_paddle_model_source="modelscope",
    )
    pypi, paddle, torch = provisioning._default_index_urls(
        {}, None, None, settings=settings
    )
    assert (pypi, paddle, torch) == (
        "https://pip.mirror/simple",
        "https://paddle.mirror/cpu",
        "https://torch.mirror/whl/cpu",
    )
    # 环境变量优先级高于设置页
    pypi2, _, _ = provisioning._default_index_urls(
        {"ZHIWEN_PROVISION_PIP_INDEX_URL": "https://env.mirror/simple"},
        None,
        None,
        settings=settings,
    )
    assert pypi2 == "https://env.mirror/simple"

    os_spec = provisioning._opensearch_component_spec({}, settings=settings)
    assert os_spec["url"] == "https://os.mirror/opensearch.zip"
    assert provisioning._python_archive_url({}, settings) == "https://py.mirror/python.tar.gz"
    rt_spec = provisioning._local_model_runtime_component_spec(
        {},
        settings=settings,
        pypi_url=pypi,
        torch_index_url=torch,
    )
    assert rt_spec["url"] == "https://py.mirror/python.tar.gz"
    assert rt_spec["bootstrap_index_url"] == "https://torch.mirror/whl/cpu"
    assert rt_spec["index_url"] == "https://pip.mirror/simple"

    # _provision_models 使用设置页的源顺序/端点
    captured: list[dict] = []

    class _Downloader:
        REPOS = {
            "embedding": {"repo": "BAAI/bge-base-zh-v1.5", "dir_name": "bge-base-zh-v1.5"}
        }

        def sync_repo(self, key, spec, target_root, source, hf, ms, timeout, *args, **kwargs):
            captured.append(
                {"key": key, "source": source, "hf": hf, "ms": ms, "timeout": timeout}
            )
            dest = Path(target_root) / spec["dir_name"]
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "download_manifest.json").write_text("{}", encoding="utf-8")
            return 0

    monkeypatch.setattr(provisioning, "_load_model_downloader", lambda: _Downloader())
    package_dir = tmp_path / "pkg"
    work_dir = tmp_path / "work"
    package_dir.mkdir()
    work_dir.mkdir()
    job = SimpleNamespace(
        update=lambda **k: None,
        cancel_requested=False,
        raise_if_cancelled=lambda: None,
    )
    model_specs = provisioning._model_component_specs({})[:1]
    provisioning._provision_models(
        package_dir,
        work_dir,
        model_specs,
        job=job,
        progress_base=0.1,
        progress_span=0.5,
        env={},
        settings=settings,
    )
    assert captured == [
        {
            "key": "embedding",
            "source": "huggingface",
            "hf": "https://hf.mirror",
            "ms": "https://ms.mirror",
            "timeout": 60.0,
        }
    ]


def test_runtime_config_str_and_enum_save(monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    saved = {}
    monkeypatch.setattr(
        "app.db.repository.set_meta", lambda db, key, value: saved.__setitem__(key, value)
    )
    merged = runtime_config.save_overrides(
        None,
        {
            "provisioning_pip_index_url": "  https://mirror.example/simple  ",
            "provisioning_paddle_model_source": "modelscope",
            "provisioning_torch_index_url": 123,  # 非字符串：跳过该键
            "provisioning_hf_endpoint": "x" * 3000,  # 超长：跳过该键
        },
        settings=None,
    )
    assert merged["provisioning_pip_index_url"] == "https://mirror.example/simple"
    assert merged["provisioning_paddle_model_source"] == "modelscope"
    assert "provisioning_torch_index_url" not in merged
    assert "provisioning_hf_endpoint" not in merged
    merged2 = runtime_config.save_overrides(
        None, {"provisioning_paddle_model_source": "bogus"}, settings=None
    )
    assert merged2["provisioning_paddle_model_source"] == "modelscope"
    assert "runtime_overrides" in saved


# ---------------------------------------------------------------------- 断点续传 / 取消


def test_installer_download_resume_with_range(http_server, monkeypatch):
    base, state, _server = http_server
    data = bytes(range(256)) * 10240  # ~2.5 MB
    state.files["/pkg.zip"] = data
    state.truncate_once.add("/pkg.zip")

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        dest_dir = Path(td)
        with installer._JobContext("ocr", "install") as job:
            dest, sha = installer._download_to_file(
                f"{base}/pkg.zip",
                dest_dir,
                expected_sha=hashlib.sha256(data).hexdigest(),
                job=job,
                env={},
            )
            job.succeed("下载完成")
        assert dest.is_file() and dest.read_bytes() == data
        assert sha == hashlib.sha256(data).hexdigest()
        assert "bytes=" in " ".join(state.ranges)
        assert state.hits["/pkg.zip"] == 2
        job_state = installer.current_job("ocr")
        assert job_state["state"] == "succeeded"
        assert job_state["bytes_done"] == len(data)


def test_provisioning_download_resume_and_clean_validation(http_server, monkeypatch, tmp_path):
    base, state, _server = http_server
    data = b"Z" * (2 * 1024 * 1024 + 12345)
    state.files["/artifact.zip"] = data
    state.truncate_once.add("/artifact.zip")
    partial_dir = tmp_path / "cache" / "downloads"

    class _Job:
        cancel_requested = False

        def __init__(self):
            self.updates = {}

        def update(self, **fields):
            self.updates.update(fields)

        def raise_if_cancelled(self):
            return None

    job = _Job()
    progress = provisioning._ProgressWindow(job, 0.0, 0.5)
    dest = tmp_path / "out.zip"
    provisioning._download_artifact(
        f"{base}/artifact.zip",
        dest,
        job=job,
        progress=progress,
        label="测试归档",
        expected_sha256=hashlib.sha256(data).hexdigest(),
        expected_size=len(data),
        env={},
        partial_dir=partial_dir,
    )
    assert dest.read_bytes() == data
    assert state.hits["/artifact.zip"] == 2
    assert any(r.startswith("bytes=") for r in state.ranges)
    # 校验失败：清理 .part 与空缓存目录
    bad_dest = tmp_path / "bad.zip"
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning._download_artifact(
            f"{base}/artifact.zip",
            bad_dest,
            job=job,
            progress=progress,
            label="测试归档",
            expected_sha256="0" * 64,
            expected_size=len(data),
            env={},
            partial_dir=partial_dir,
        )
    assert exc.value.status_code == 400 and "sha256" in exc.value.detail
    assert not bad_dest.exists()
    assert not any(partial_dir.glob("*")) if partial_dir.exists() else True


def test_provisioning_cancel_keeps_partial_and_cleans_staging(http_server, monkeypatch, tmp_path):
    base, state, _server = http_server
    data = b"Y" * (3 * 1024 * 1024)
    state.files["/opensearch.zip"] = data
    state.slow.add("/opensearch.zip")
    monkeypatch.setenv("ZHIWEN_PROVISION_OPENSEARCH_URL", f"{base}/opensearch.zip")
    monkeypatch.setenv(
        "ZHIWEN_PROVISION_OPENSEARCH_SHA512", hashlib.sha512(data).hexdigest()
    )
    monkeypatch.setenv("ZHIWEN_PROVISION_OPENSEARCH_SIZE", str(len(data)))
    monkeypatch.setenv("ZHIWEN_PROVISION_SKIP_DISK_CHECK", "1")
    for key in (
        "ZHIWEN_PROVISION_MODEL_SOURCES",
        "ZHIWEN_PROVISION_PIP_INDEX_URL",
        "ZHIWEN_PROVISION_PADDLE_INDEX_URL",
        "ZHIWEN_PROVISION_PYTHON_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    ext_root = tmp_path / "extensions"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root))
    settings = SimpleNamespace(
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        embedding_model_dir="",
        reranker_cache_dir="",
        opensearch_url="http://127.0.0.1:9200",
        paddle_ocr_url="http://127.0.0.1:8090",
        paddle_ocr_lazy_start=True,
        paddle_ocr_prewarm_on_start=False,
        paddle_ocr_device="cpu",
        paddle_ocr_idle_timeout_s=600,
        paddle_ocr_pages_per_process=300,
    )
    result: dict = {}

    def run():
        try:
            provisioning.provision_extension(
                "knowledge_base", include_models=False, settings=settings
            )
        except Exception as exc:  # noqa: BLE001
            result["exc"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        job = installer.current_job("knowledge_base")
        if (
            job
            and job.get("state") == "running"
            and job.get("phase") == "download"
            and job.get("bytes_done", 0) > 0
        ):
            break
        time.sleep(0.05)
    cancel_result = installer.cancel_job("knowledge_base")
    assert cancel_result["requested"] is True
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert isinstance(result.get("exc"), installer.ExtensionInstallCancelled)
    assert result["exc"].status_code == 409
    assert installer.current_job("knowledge_base")["state"] == "cancelled"
    assert not (ext_root / "knowledge_base").exists()
    assert not list(ext_root.glob(".staging-knowledge_base-*"))
    # 断点 .part 保留供续传
    partials = list((ext_root / ".cache-knowledge_base" / "downloads").glob("*.part"))
    assert partials and partials[0].stat().st_size > 0


def test_installer_cancel_end_to_end(http_server, monkeypatch, tmp_path):
    base, state, _server = http_server
    data = b"W" * (3 * 1024 * 1024)
    state.files["/pkg.zip"] = data
    state.slow.add("/pkg.zip")
    ext_root = tmp_path / "extensions"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root))
    result: dict = {}

    def run():
        try:
            installer.install_extension(
                "ocr",
                {
                    "source": "url",
                    "url": f"{base}/pkg.zip",
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                env={},
            )
        except Exception as exc:  # noqa: BLE001
            result["exc"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        job = installer.current_job("ocr")
        if job and job.get("state") == "running" and job.get("bytes_done", 0) > 0:
            break
        time.sleep(0.03)
    assert installer.cancel_job("ocr")["requested"] is True
    thread.join(timeout=10)
    assert isinstance(result.get("exc"), installer.ExtensionInstallCancelled)
    assert installer.current_job("ocr")["state"] == "cancelled"
    assert not (ext_root / "ocr").exists()
    assert not list(ext_root.glob(".staging-ocr-*"))


# ---------------------------------------------------------------------- 接入已有服务


def _make_repo_with_assets(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    workspace = tmp_path / "workspace"
    repo_root = workspace / "rag_knowledge_base"
    scripts = repo_root / "backend" / "scripts" / "dev"
    scripts.mkdir(parents=True)
    ocr_script = scripts / "paddle_ocr_worker.py"
    ocr_script.write_text("# ocr worker", encoding="utf-8")
    model_script = scripts / "local_model_worker.py"
    model_script.write_text("# model worker", encoding="utf-8")
    local_models = workspace / "local_models"
    embedding = local_models / "bge-base-zh-v1.5"
    reranker = local_models / "models--BAAI--bge-reranker-v2-m3"
    embedding.mkdir(parents=True)
    reranker.mkdir(parents=True)
    (embedding / "config.json").write_text("{}", encoding="utf-8")
    (reranker / "config.json").write_text("{}", encoding="utf-8")
    # 既有知识库工作区（接入时应写入 manifest 的 data_dir / meta_dir）
    (repo_root / "data").mkdir(parents=True, exist_ok=True)
    (repo_root / "opensearch_meta").mkdir(parents=True, exist_ok=True)
    (repo_root / "data_versions").mkdir(parents=True, exist_ok=True)
    py_dir = tmp_path / "conda" / "pytorch_env"
    py_exe = py_dir / "python.exe"
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_text("fake", encoding="utf-8")
    sp = py_dir / "Lib" / "site-packages"
    for dist in ("paddle", "paddleocr", "torch", "sentence_transformers"):
        (sp / dist).mkdir(parents=True, exist_ok=True)
        (sp / dist / "__init__.py").write_text("", encoding="utf-8")
    return repo_root, py_exe, embedding, reranker


def _base_settings(tmp_path: Path, **attrs):
    base = dict(
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
        embedding_model_dir="",
        reranker_cache_dir="",
        opensearch_url="http://127.0.0.1:19200",
        paddle_ocr_url="http://127.0.0.1:18090",
        paddle_ocr_lazy_start=True,
        paddle_ocr_prewarm_on_start=False,
        paddle_ocr_device="cpu",
        paddle_ocr_idle_timeout_s=600,
        paddle_ocr_pages_per_process=300,
    )
    base.update(attrs)
    return SimpleNamespace(**base)


def test_discover_and_attach_existing_services(http_server, monkeypatch, tmp_path):
    base, state, _server = http_server
    repo_root, py_exe, embedding, reranker = _make_repo_with_assets(tmp_path)
    ext_root = tmp_path / "extensions"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root))
    monkeypatch.setattr(runtime_config, "_overrides", {})
    for key in (
        "OPENSEARCH_URL",
        "PADDLE_OCR_URL",
        "OCR_WORKER_PYTHON",
        "OCR_WORKER_SCRIPT",
        "EMBEDDING_MODEL_DIR",
        "RERANKER_CACHE_DIR",
        "ZHIWEN_OPENSEARCH_HOME",
        "OPENSEARCH_HOME",
        "ZHIWEN_PROJECT_ROOT",
        "ZHIWEN_REPO_ROOT",
        "LOCAL_MODEL_RUNTIME_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    settings = _base_settings(
        tmp_path,
        opensearch_url=base,  # mock http_server 上 /_cluster/health 可用
        paddle_ocr_url="http://127.0.0.1:1",  # 未运行 → 走本机解释器 + 脚本
    )
    env = {
        "ZHIWEN_EXTENSIONS_DIR": str(ext_root),
        "OCR_WORKER_PYTHON": str(py_exe),
        "ZHIWEN_LOCAL_MODEL_PYTHON": str(py_exe),
    }
    monkeypatch.setattr(extension_attach, "_probe_ocr_worker", lambda url: False)

    found = extension_attach.discover_existing_services(
        repo_root=str(repo_root), settings=settings, env=env
    )
    detected = found["detected"]
    assert detected["opensearch"]["available"] is True
    assert detected["opensearch"]["running"] is True
    assert detected["opensearch"]["mode"] == "external"
    assert detected["workspace"]["available"] is True
    assert detected["workspace"]["data_dir"] == str((repo_root / "data").resolve())
    assert detected["workspace"]["meta_dir"] == str((repo_root / "opensearch_meta").resolve())
    assert detected["workspace"]["data_versions_dir"] == str(
        (repo_root / "data_versions").resolve()
    )
    assert detected["ocr"]["available"] is True
    assert detected["ocr"]["mode"] == "local"
    assert detected["ocr"]["python"] == str(py_exe)
    assert detected["ocr"]["script"] == str(
        repo_root / "backend" / "scripts" / "dev" / "paddle_ocr_worker.py"
    )
    models = detected["local_models"]
    assert models["available"] is True
    assert models["embedding_model_dir"] == str(embedding)
    assert models["reranker_cache_dir"] == str(reranker)
    assert models["runtime_python"] == str(py_exe)
    assert models["runtime_script"].endswith("local_model_worker.py")

    attached = extension_attach.attach_existing_extensions(
        {"repo_root": str(repo_root), "knowledge_base": True, "ocr": True, "local_models": True},
        settings=settings,
        env=env,
    )
    assert set(attached["attached"]) == {"knowledge_base", "ocr"}
    assert attached["skipped"] == {}

    kb_state = read_manifest_state("knowledge_base", env=env, settings=settings)
    assert kb_state.valid and kb_state.manifest["kind"] == "external"
    kb_config = kb_state.manifest["config"]
    assert kb_config["url"] == base
    assert kb_config["allow_external_paths"] is True
    assert kb_config["embedding_model_dir"] == str(embedding)
    assert kb_config["reranker_cache_dir"] == str(reranker)
    assert kb_config["local_model_runtime_python"] == str(py_exe)
    assert kb_config["local_model_runtime_script"].endswith("local_model_worker.py")
    assert kb_config["data_dir"] == str((repo_root / "data").resolve())
    assert kb_config["meta_dir"] == str((repo_root / "opensearch_meta").resolve())
    assert resolve_opensearch_url(settings, env=env) == base
    workspace = resolve_knowledge_base_workspace(env=env, settings=settings)
    assert workspace["source"] == "manifest"
    assert workspace["data_dir"] == (repo_root / "data").resolve()
    assert workspace["meta_dir"] == (repo_root / "opensearch_meta").resolve()
    runtime = resolve_local_model_runtime(settings, env=env)
    assert runtime["declared"] is True
    assert runtime["python"] == str(py_exe)
    assert runtime["embedding_model_dir"] == embedding
    kb_meta = json.loads(
        (ext_root / "knowledge_base" / "install-meta.json").read_text(encoding="utf-8")
    )
    assert kb_meta["source"] == "attached"
    assert provisioning.models_installed(kb_meta["components"]) is True
    assert manifest_entry_detail(
        "knowledge_base", kb_state.manifest, ext_root / "knowledge_base"
    )[0] is True

    ocr_state = read_manifest_state("ocr", env=env, settings=settings)
    assert ocr_state.valid and ocr_state.manifest["kind"] == "local"
    ocr_config = ocr_state.manifest["config"]
    assert ocr_config["allow_external_paths"] is True
    assert ocr_config["ocr_worker_python"] == str(py_exe)
    assert ocr_config["ocr_worker_script"].endswith("paddle_ocr_worker.py")
    assert manifest_entry_detail("ocr", ocr_state.manifest, ext_root / "ocr")[0] is True

    # 已安装时默认拒绝覆盖（409）；force=True 可覆盖
    with pytest.raises(installer.ExtensionInstallError) as exc:
        extension_attach.attach_existing_extensions(
            {"repo_root": str(repo_root), "knowledge_base": True, "ocr": False},
            settings=settings,
            env=env,
        )
    assert exc.value.status_code == 409
    overwritten = extension_attach.attach_existing_extensions(
        {"repo_root": str(repo_root), "knowledge_base": True, "ocr": False, "force": True},
        settings=settings,
        env=env,
    )
    assert overwritten["attached"] == ["knowledge_base"]

    # 卸载后清理标记，发现接口 installed=False
    installer.uninstall_extension("ocr", env=env, settings=settings)
    assert not (ext_root / "ocr").exists()


def test_discover_uses_repo_pointer_files(monkeypatch, tmp_path):
    repo_root, py_exe, _embedding, _reranker = _make_repo_with_assets(tmp_path)
    os_home = tmp_path / "opensearch-home"
    (os_home / "bin").mkdir(parents=True)
    (os_home / "bin" / "opensearch.bat").write_text("@echo off\n", encoding="utf-8")
    (repo_root / ".zhiwen-python").write_text(str(py_exe) + "\n", encoding="utf-8")
    (repo_root / ".zhiwen-opensearch").write_text("﻿" + str(os_home) + "\n", encoding="utf-8")
    ext_root = tmp_path / "extensions"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root))
    monkeypatch.setattr(runtime_config, "_overrides", {})
    for key in (
        "OPENSEARCH_URL",
        "PADDLE_OCR_URL",
        "OCR_WORKER_PYTHON",
        "ZHIWEN_LOCAL_MODEL_PYTHON",
        "ZHIWEN_OPENSEARCH_HOME",
        "OPENSEARCH_HOME",
        "EMBEDDING_MODEL_DIR",
        "RERANKER_CACHE_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(extension_attach, "_probe_opensearch", lambda url: False)
    monkeypatch.setattr(extension_attach, "_probe_ocr_worker", lambda url: False)
    settings = _base_settings(tmp_path)
    env = {"ZHIWEN_EXTENSIONS_DIR": str(ext_root)}
    found = extension_attach.discover_existing_services(
        repo_root=str(repo_root), settings=settings, env=env
    )
    os_info = found["detected"]["opensearch"]
    assert os_info["available"] is True
    assert os_info["mode"] == "local"
    assert os_info["home"] == str(os_home)
    assert found["detected"]["ocr"]["python"] == str(py_exe)
    assert found["detected"]["local_models"]["runtime_python"] == str(py_exe)


def test_attach_external_running_ocr_and_skip_missing(monkeypatch, tmp_path):
    ext_root = tmp_path / "extensions"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root))
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _base_settings(tmp_path)
    env = {"ZHIWEN_EXTENSIONS_DIR": str(ext_root)}
    monkeypatch.setattr(extension_attach, "_probe_opensearch", lambda url: False)
    monkeypatch.setattr(extension_attach, "_probe_ocr_worker", lambda url: True)
    monkeypatch.setattr(
        extension_attach,
        "_python_candidates",
        lambda *a, **k: [],
    )

    attached = extension_attach.attach_existing_extensions(
        {"knowledge_base": False, "ocr": True, "local_models": False},
        settings=settings,
        env=env,
    )
    assert attached["attached"] == ["ocr"]
    ocr_state = read_manifest_state("ocr", env=env, settings=settings)
    assert ocr_state.valid and ocr_state.manifest["kind"] == "external"
    assert ocr_state.manifest["config"]["url"] == "http://127.0.0.1:18090"
    assert manifest_entry_detail("ocr", ocr_state.manifest, ext_root / "ocr")[0] is True

    # 什么都没探测到：跳过（不写空目录）
    ext_root2 = tmp_path / "extensions2"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root2))
    env2 = {"ZHIWEN_EXTENSIONS_DIR": str(ext_root2)}
    monkeypatch.setattr(extension_attach, "_probe_ocr_worker", lambda url: False)
    skipped = extension_attach.attach_existing_extensions(
        {"knowledge_base": True, "ocr": True, "local_models": True},
        settings=settings,
        env=env2,
    )
    assert skipped["attached"] == []
    assert "knowledge_base" in skipped["skipped"] and "ocr" in skipped["skipped"]
    assert not (ext_root2 / "knowledge_base").exists()


def test_api_cancel_discover_and_attach(http_server, monkeypatch, tmp_path):
    from app.api import extensions as ext_api
    from app.api.extensions import ExtensionAttachIn, ExtensionDiscoverIn

    base, _state, _server = http_server
    repo_root, py_exe, _embedding, _reranker = _make_repo_with_assets(tmp_path)
    ext_root = tmp_path / "extensions"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(ext_root))
    monkeypatch.setenv("OCR_WORKER_PYTHON", str(py_exe))
    monkeypatch.setenv("ZHIWEN_LOCAL_MODEL_PYTHON", str(py_exe))
    monkeypatch.setattr(runtime_config, "_overrides", {})
    settings = _base_settings(tmp_path, opensearch_url=base, paddle_ocr_url="http://127.0.0.1:1")
    monkeypatch.setattr(ext_api, "get_settings", lambda: settings)
    monkeypatch.setattr(extension_attach, "_probe_ocr_worker", lambda url: False)
    monkeypatch.setattr(
        "app.capabilities._probe_health",
        lambda _s: {
            "mysql": {"ok": True},
            "opensearch": {"ok": True},
            "ocr_worker": {"ok": False, "status": "stopped"},
        },
    )

    discovered = ext_api.discover_extensions(
        ExtensionDiscoverIn(repo_root=str(repo_root))
    )
    assert discovered["ok"] is True
    assert discovered["detected"]["opensearch"]["available"] is True
    assert discovered["detected"]["ocr"]["available"] is True
    assert discovered["detected"]["local_models"]["available"] is True

    refreshed: list[str] = []
    service = SimpleNamespace(refresh=lambda: refreshed.append("rag"))
    out = ext_api.attach_existing(
        ExtensionAttachIn(repo_root=str(repo_root)),
        service=service,
    )
    assert out["ok"] is True and set(out["attached"]) == {"knowledge_base", "ocr"}
    assert refreshed == ["rag"]
    assert out["extensions"]["knowledge_base"]["installed"] is True
    assert out["extensions"]["knowledge_base"]["source"] == "attached"
    assert out["extensions"]["knowledge_base"]["models_installed"] is True

    # 取消接口：无运行任务时 requested=False，有任务时可请求取消
    cancelled = ext_api.cancel_extension("knowledge_base")
    assert cancelled["ok"] is True and cancelled["requested"] is False

    # 安装锁被占用时 cancel_job 也安全
    lock = installer._lock_for("knowledge_base")
    lock.acquire()
    try:
        assert ext_api.cancel_extension("knowledge_base")["requested"] is False
    finally:
        lock.release()
    with pytest.raises(Exception):
        ext_api.cancel_extension("unknown")

"""官方源安装配方测试（不联网：本地 HTTP 服务 + 假 pip/模型下载器）。

覆盖：
- 知识库：仅 OpenSearch / 同时下载模型 / 已装后补下本地模型（组件复用）/ 失败重试缓存复用；
- OCR：独立 Python 下载解压 + pip 依赖装配 / 升级复用运行时与模型缓存 / get-pip 兜底；
- 校验和/大小/HTTP 失败清理与任务状态；uninstall 清理 .cache-<id>；
- API：official 来源分发、download-models 端点、扩展条目的配方与模型状态字段。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import extension_installer as installer
from app import extension_provisioning as provisioning
from app import runtime_config
from app.extensions import (
    extension_model_dir,
    manifest_entry_detail,
    read_manifest_state,
    resolve_ocr_worker_env,
    resolve_ocr_worker_python,
    resolve_ocr_worker_script,
)


# ---------------------------------------------------------------------- 夹具与构造


class _ServerState:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.hits: dict[str, int] = {}


@pytest.fixture
def file_server():
    state = _ServerState()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            state.hits[path] = state.hits.get(path, 0) + 1
            data = state.files.get(path)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args) -> None:  # noqa: D401
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _settings(tmp_path: Path, **attrs):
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


@pytest.fixture
def ext_root(tmp_path, monkeypatch):
    root = tmp_path / "extensions"
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(root))
    for key in (
        "OCR_WORKER_PYTHON",
        "OCR_WORKER_SCRIPT",
        "PADDLE_OCR_URL",
        "EMBEDDING_MODEL_DIR",
        "RERANKER_CACHE_DIR",
        "ZHIWEN_PROVISION_MODEL_SOURCES",
        "ZHIWEN_PROVISION_PIP_INDEX_URL",
        "ZHIWEN_PROVISION_PADDLE_INDEX_URL",
        "ZHIWEN_PROVISION_PADDLE_MODEL_SOURCE",
        "ZHIWEN_PROVISION_GET_PIP_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    # 普通用例走真实磁盘即可，但 CI 磁盘可能很小：统一跳过磁盘预检；
    # 预检本身由 test_official_preflight_disk_space 专门覆盖。
    monkeypatch.setenv("ZHIWEN_PROVISION_SKIP_DISK_CHECK", "1")
    return root


def _launcher_name() -> str:
    return "opensearch.bat" if os.name == "nt" else "opensearch"


def _python_exe_rel() -> str:
    return "runtime/python/python.exe" if os.name == "nt" else "runtime/python/bin/python"


def _opensearch_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"opensearch-3.5.0/bin/{_launcher_name()}",
            b"@echo off\r\n" if os.name == "nt" else b"#!/bin/sh\n",
        )
        zf.writestr("opensearch-3.5.0/config/opensearch.yml", b"cluster.name: test\n")
        zf.writestr("opensearch-3.5.0/plugins/.keep", b"")
    return buf.getvalue()


def _python_tar_gz() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        entries = (
            ("python/python.exe" if os.name == "nt" else "python/bin/python", b"MZfake", 0o755),
            ("python/lib/site.py", b"# fake stdlib\n", 0o644),
        )
        for name, data, mode in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _point_opensearch_at(monkeypatch, base: str, data: bytes, *, sha512: str | None = None, size: int | None = None, path: str = "/opensearch.zip") -> None:
    monkeypatch.setenv("ZHIWEN_PROVISION_OPENSEARCH_URL", f"{base}{path}")
    monkeypatch.setenv(
        "ZHIWEN_PROVISION_OPENSEARCH_SHA512",
        sha512 if sha512 is not None else hashlib.sha512(data).hexdigest(),
    )
    monkeypatch.setenv(
        "ZHIWEN_PROVISION_OPENSEARCH_SIZE",
        str(len(data) if size is None else size),
    )


def _point_python_at(monkeypatch, base: str, data: bytes, *, sha256: str | None = None, size: int | None = None, path: str = "/python.tar.gz") -> None:
    monkeypatch.setenv("ZHIWEN_PROVISION_PYTHON_URL", f"{base}{path}")
    monkeypatch.setenv(
        "ZHIWEN_PROVISION_PYTHON_SHA256",
        sha256 if sha256 is not None else hashlib.sha256(data).hexdigest(),
    )
    monkeypatch.setenv(
        "ZHIWEN_PROVISION_PYTHON_SIZE",
        str(len(data) if size is None else size),
    )


class _FakeModelDownloader:
    REPOS = {
        "embedding": {"repo": "BAAI/bge-base-zh-v1.5", "dir_name": "bge-base-zh-v1.5"},
        "reranker": {
            "repo": "BAAI/bge-reranker-v2-m3",
            "dir_name": "models--BAAI--bge-reranker-v2-m3",
        },
    }

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_keys: set[str] = set()
        self.fail_sources: set[tuple[str, str]] = set()

    def sync_repo(
        self,
        key,
        spec,
        target_root,
        source,
        hf_endpoint,
        ms_endpoint,
        timeout,
        check_only,
        force,
        deep,
        *,
        progress_cb=None,
        verbose=True,
    ) -> int:
        self.calls.append((key, source))
        if key in self.fail_keys or (key, source) in self.fail_sources:
            if progress_cb is not None:
                progress_cb(
                    {
                        "phase": "file",
                        "index": 0,
                        "total": 1,
                        "path": "model.bin",
                        "bytes_total": 100,
                    }
                )
                progress_cb({"phase": "failed", "error": f"{source} 源不可用"})
            return 1
        dest = Path(target_root) / spec["dir_name"]
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "model.bin").write_bytes(b"weights-" + key.encode("ascii"))
        (dest / "download_manifest.json").write_text(
            json.dumps({"key": key, "source": source}), encoding="utf-8"
        )
        if progress_cb is not None:
            progress_cb({"phase": "start", "source": source})
            progress_cb(
                {
                    "phase": "file",
                    "index": 0,
                    "total": 1,
                    "path": "model.bin",
                    "bytes_total": 100,
                }
            )
            progress_cb(
                {
                    "phase": "bytes",
                    "index": 0,
                    "total": 1,
                    "path": "model.bin",
                    "bytes_done": 50,
                    "bytes_total": 100,
                }
            )
            progress_cb(
                {"phase": "file_done", "index": 0, "total": 1, "path": "model.bin"}
            )
        return 0


@pytest.fixture
def fake_models(monkeypatch):
    model = _FakeModelDownloader()
    monkeypatch.setattr(provisioning, "_load_model_downloader", lambda: model)
    return model


class _FakeRunner:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, args, *, cwd=None, env=None, timeout=1800.0):
        argv = [str(a) for a in args]
        self.calls.append({"args": argv, "cwd": cwd, "env": dict(env or {}), "timeout": timeout})
        if argv[1:4] == ["-m", "pip", "--version"]:
            return subprocess.CompletedProcess(argv, 0, "pip 24.0", "")
        if argv[1:3] == ["-m", "ensurepip"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1:4] == ["-m", "pip", "install"]:
            return subprocess.CompletedProcess(argv, 0, "Successfully installed", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    @property
    def install_calls(self) -> list[dict]:
        return [
            call
            for call in self.calls
            if call["args"][1:4] == ["-m", "pip", "install"]
        ]


@pytest.fixture(autouse=True)
def _default_fake_runner(monkeypatch):
    """任何到达 pip 步骤的测试默认都走假 runner，避免执行假归档里的假解释器。"""
    monkeypatch.setattr(provisioning, "run_command", _FakeRunner())


@pytest.fixture
def kb_runtime_archive(file_server, monkeypatch):
    """本地模型运行时所需的独立 Python 归档（不联网）。"""
    base, server = file_server
    tar_bytes = _python_tar_gz()
    server.files["/python.tar.gz"] = tar_bytes
    _point_python_at(monkeypatch, base, tar_bytes)
    return tar_bytes


# ---------------------------------------------------------------------- 知识库


def test_official_kb_install_without_models_then_download_models(
    tmp_path, monkeypatch, file_server, ext_root, fake_models, kb_runtime_archive
):
    base, server = file_server
    settings = _settings(tmp_path)
    zip_bytes = _opensearch_zip()
    server.files["/opensearch.zip"] = zip_bytes
    _point_opensearch_at(monkeypatch, base, zip_bytes)

    result = provisioning.provision_extension(
        "knowledge_base", include_models=False, settings=settings
    )
    assert result["ok"] is True and result["action"] == "installed"
    assert result["version"] == provisioning.KNOWLEDGE_BASE_EXTENSION_VERSION
    assert set(result["components"]) == {"opensearch"}
    assert server.hits["/opensearch.zip"] == 1

    ext_dir = ext_root / "knowledge_base"
    assert (ext_dir / "opensearch" / "bin" / _launcher_name()).is_file()
    state = read_manifest_state("knowledge_base", settings=settings)
    assert state.valid
    assert state.manifest["config"]["opensearch_home"] == "opensearch"
    assert "embedding_model_dir" not in state.manifest["config"]
    assert "reranker_cache_dir" not in state.manifest["config"]
    assert manifest_entry_detail("knowledge_base", state.manifest, ext_dir)[0] is True
    meta = json.loads((ext_dir / "install-meta.json").read_text(encoding="utf-8"))
    assert meta["source"] == "official"
    assert meta["include_models"] is False
    assert meta["source"] == "official"
    assert meta["components"]["opensearch"]["version"] == provisioning.OPENSEARCH_VERSION
    assert meta["components"]["opensearch"]["sha512"] == hashlib.sha512(zip_bytes).hexdigest()
    assert not (ext_root / ".cache-knowledge_base").exists()
    assert not list(ext_root.glob(".staging-knowledge_base-*"))

    # 已安装后重复 install 拒绝（409），升级同版本拒绝（409）
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_extension("knowledge_base", include_models=False, settings=settings)
    assert exc.value.status_code == 409
    with pytest.raises(installer.ExtensionInstallError) as exc2:
        provisioning.provision_extension("knowledge_base", upgrade=True, settings=settings)
    assert exc2.value.status_code == 409

    # 补下本地模型：复用已有 OpenSearch（不再下载/不改动），只下载两个模型
    res_models = provisioning.provision_knowledge_base_models(settings=settings)
    assert res_models["action"] == "models"
    assert res_models["components"]["opensearch"]["reused_from"] == "existing"
    assert res_models["components"]["runtime"]["version"].startswith(
        provisioning.PYTHON_STANDALONE_VERSION
    )
    assert res_models["components"]["worker"]["version"] == provisioning.KNOWLEDGE_BASE_EXTENSION_VERSION
    assert res_models["components"]["embedding"]["version"] == "BAAI/bge-base-zh-v1.5"
    assert res_models["components"]["reranker"]["version"] == "BAAI/bge-reranker-v2-m3"
    assert server.hits["/opensearch.zip"] == 1
    assert fake_models.calls == [("embedding", "modelscope"), ("reranker", "modelscope")]

    state2 = read_manifest_state("knowledge_base", settings=settings)
    assert state2.valid
    assert state2.manifest["version"] == provisioning.KNOWLEDGE_BASE_EXTENSION_VERSION
    assert state2.manifest["config"]["embedding_model_dir"] == provisioning.EMBEDDING_DEST
    assert state2.manifest["config"]["reranker_cache_dir"] == provisioning.RERANKER_DEST
    assert state2.manifest["config"]["local_model_runtime_python"] == _python_exe_rel()
    assert state2.manifest["config"]["local_model_runtime_script"] == "local_model_worker.py"
    assert manifest_entry_detail("knowledge_base", state2.manifest, ext_dir)[0] is True
    assert (ext_dir / _python_exe_rel()).is_file()
    assert (ext_dir / "runtime" / "pip-installed.json").is_file()
    marker = json.loads((ext_dir / "runtime" / "pip-installed.json").read_text(encoding="utf-8"))
    assert marker["torch"] == provisioning.TORCH_REQUIREMENT_DEFAULT
    assert marker["torch_index_url"] == provisioning.TORCH_INDEX_URL_DEFAULT
    assert marker["requirements"] == provisioning.LOCAL_MODEL_REQUIREMENTS
    repo_worker = (
        Path(__file__).resolve().parents[1] / "scripts" / "dev" / "local_model_worker.py"
    )
    assert (ext_dir / "local_model_worker.py").read_bytes() == repo_worker.read_bytes()
    assert (ext_dir / "models" / "bge-base-zh-v1.5" / "download_manifest.json").is_file()
    assert (
        ext_dir
        / "models"
        / "models--BAAI--bge-reranker-v2-m3"
        / "download_manifest.json"
    ).is_file()

    # runtime_config 解析默认本地模型目录 → 扩展 manifest 路径
    assert runtime_config.default_embedding_model_dir(settings) == (
        ext_dir / "models" / "bge-base-zh-v1.5"
    )
    assert runtime_config.default_reranker_cache_dir(settings) == (
        ext_dir / "models" / "models--BAAI--bge-reranker-v2-m3"
    )
    assert extension_model_dir("knowledge_base", "embedding_model_dir", settings=settings) == (
        ext_dir / "models" / "bge-base-zh-v1.5"
    )

    # 再次补下模型：全部复用，不再调用下载器
    calls_before = list(fake_models.calls)
    res_again = provisioning.provision_knowledge_base_models(settings=settings)
    assert res_again["components"]["runtime"]["reused_from"] == "existing"
    assert res_again["components"]["embedding"]["reused_from"] == "existing"
    assert res_again["components"]["reranker"]["reused_from"] == "existing"
    assert fake_models.calls == calls_before
    assert not (ext_root / ".cache-knowledge_base").exists()

    # 卸载：扩展目录与残留 .cache-<id> 一并清理
    cache_junk = ext_root / ".cache-knowledge_base" / "opensearch" / "fp"
    cache_junk.mkdir(parents=True)
    (cache_junk / "x").write_text("x", encoding="utf-8")
    uninstalled = installer.uninstall_extension("knowledge_base", settings=settings)
    assert uninstalled["ok"] is True
    assert not ext_dir.exists()
    assert not (ext_root / ".cache-knowledge_base").exists()


def test_official_kb_install_models_failure_keeps_cache_and_retry_reuses(
    tmp_path, monkeypatch, file_server, ext_root, fake_models, kb_runtime_archive
):
    base, server = file_server
    settings = _settings(tmp_path)
    zip_bytes = _opensearch_zip()
    server.files["/opensearch.zip"] = zip_bytes
    _point_opensearch_at(monkeypatch, base, zip_bytes)

    # 第一次：OpenSearch + embedding 成功，reranker 两源皆失败
    fake_models.fail_keys = {"reranker"}
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_extension(
            "knowledge_base", include_models=True, settings=settings
        )
    assert exc.value.status_code == 502
    assert "reranker" in exc.value.detail or "BAAI/bge-reranker-v2-m3" in exc.value.detail
    assert not (ext_root / "knowledge_base").exists()
    assert not list(ext_root.glob(".staging-knowledge_base-*"))
    cache_root = ext_root / ".cache-knowledge_base"
    assert cache_root.is_dir()
    assert any((cache_root / "opensearch").iterdir())
    assert any((cache_root / "embedding").iterdir())
    if (cache_root / "reranker").exists():
        assert not any((cache_root / "reranker").iterdir())
    job = installer.current_job("knowledge_base")
    assert job["state"] == "failed" and job["error"]
    assert server.hits["/opensearch.zip"] == 1

    # 重试：打开 reranker，OpenSearch 与 embedding 从组件缓存复用，仅重新下载 reranker
    fake_models.fail_keys = set()
    calls_before = list(fake_models.calls)
    assert ("reranker", "modelscope") in calls_before
    result = provisioning.provision_extension(
        "knowledge_base", include_models=True, settings=settings
    )
    assert result["ok"] is True
    assert result["components"]["opensearch"]["reused_from"] == "cache"
    assert result["components"]["runtime"]["reused_from"] == "cache"
    assert result["components"]["embedding"]["reused_from"] == "cache"
    assert "reused_from" not in result["components"]["reranker"]
    assert server.hits["/opensearch.zip"] == 1
    new_calls = fake_models.calls[len(calls_before):]
    assert all(key == "reranker" for key, _src in new_calls)
    assert ("reranker", "modelscope") in new_calls
    # 成功安装后组件缓存清理
    assert not cache_root.exists()
    state = read_manifest_state("knowledge_base", settings=settings)
    assert state.valid and state.manifest["version"] == provisioning.KNOWLEDGE_BASE_EXTENSION_VERSION
    assert manifest_entry_detail(
        "knowledge_base", state.manifest, ext_root / "knowledge_base"
    )[0] is True


def test_official_models_fallback_source_and_validation(
    tmp_path, monkeypatch, file_server, ext_root, fake_models, kb_runtime_archive
):
    base, server = file_server
    settings = _settings(tmp_path)
    zip_bytes = _opensearch_zip()
    server.files["/opensearch.zip"] = zip_bytes
    _point_opensearch_at(monkeypatch, base, zip_bytes)

    # 未安装知识库时不能补下模型
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_knowledge_base_models(settings=settings)
    assert exc.value.status_code == 404

    provisioning.provision_extension("knowledge_base", include_models=False, settings=settings)
    # embedding modelscope 失败 → 自动改用 huggingface；reranker 正常
    fake_models.fail_sources = {("embedding", "modelscope")}
    result = provisioning.provision_knowledge_base_models(settings=settings)
    assert result["ok"] is True
    embedding_calls = [src for key, src in fake_models.calls if key == "embedding"]
    assert embedding_calls == ["modelscope", "huggingface"]
    manifest = json.loads(
        (ext_root / "knowledge_base" / "models" / "bge-base-zh-v1.5" / "download_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["source"] == "huggingface"


def test_official_kb_download_validation_failures_clean_staging(
    tmp_path, monkeypatch, file_server, ext_root
):
    settings = _settings(tmp_path)
    zip_bytes = _opensearch_zip()
    base, server = file_server
    _point_opensearch_at(monkeypatch, base, zip_bytes, sha512="0" * 128)
    server.files["/opensearch.zip"] = zip_bytes
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_extension("knowledge_base", include_models=False, settings=settings)
    assert exc.value.status_code == 400 and "sha512" in exc.value.detail
    assert not (ext_root / "knowledge_base").exists()
    assert not list(ext_root.glob(".staging-knowledge_base-*"))
    assert not (ext_root / ".cache-knowledge_base").exists()
    assert installer.current_job("knowledge_base")["state"] == "failed"

    # 大小不符
    _point_opensearch_at(monkeypatch, base, zip_bytes, size=len(zip_bytes) + 10)
    with pytest.raises(installer.ExtensionInstallError) as exc2:
        provisioning.provision_extension("knowledge_base", include_models=False, settings=settings)
    assert exc2.value.status_code == 400 and "大小" in exc2.value.detail

    # HTTP 404
    _point_opensearch_at(monkeypatch, base, zip_bytes, path="/missing.zip")
    with pytest.raises(installer.ExtensionInstallError) as exc3:
        provisioning.provision_extension("knowledge_base", include_models=False, settings=settings)
    assert exc3.value.status_code == 502 and "HTTP 404" in exc3.value.detail
    assert not (ext_root / "knowledge_base").exists()


def test_official_kb_archive_without_launcher_rejected(
    tmp_path, monkeypatch, file_server, ext_root
):
    base, server = file_server
    settings = _settings(tmp_path)
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("opensearch-3.5.0/README.md", b"no bin")
    data = bad.getvalue()
    server.files["/bad.zip"] = data
    _point_opensearch_at(monkeypatch, base, data, path="/bad.zip")
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_extension("knowledge_base", include_models=False, settings=settings)
    assert exc.value.status_code == 400
    assert not (ext_root / "knowledge_base").exists()


# ---------------------------------------------------------------------- OCR


def test_official_ocr_install_custom_mirrors_and_upgrade_reuses_runtime(
    tmp_path, monkeypatch, file_server, ext_root
):
    base, server = file_server
    settings = _settings(tmp_path)
    tar_bytes = _python_tar_gz()
    server.files["/python.tar.gz"] = tar_bytes
    _point_python_at(monkeypatch, base, tar_bytes)
    runner = _FakeRunner()
    monkeypatch.setattr(provisioning, "run_command", runner)

    result = provisioning.provision_extension(
        "ocr",
        index_url="https://mirror.example/simple",
        paddle_index_url="https://paddle.example/cpu",
        paddle_model_source="modelscope",
        settings=settings,
    )
    assert result["ok"] is True and result["action"] == "installed"
    assert result["version"] == provisioning.OCR_EXTENSION_VERSION
    assert set(result["components"]) >= {"runtime", "model_cache", "worker"}
    assert result["components"]["runtime"]["version"] == provisioning.PYTHON_STANDALONE_VERSION

    ext_dir = ext_root / "ocr"
    assert (ext_dir / _python_exe_rel()).is_file()
    assert (ext_dir / "runtime" / "pip-installed.json").is_file()
    assert (ext_dir / "cache").is_dir()
    assert (ext_dir / "paddle_ocr_worker.py").is_file()
    req_text = (ext_dir / provisioning.OCR_REQUIREMENTS_FILENAME).read_text(encoding="utf-8")
    assert "paddleocr[doc-parser]==3.7.0" in req_text
    # worker 脚本应与仓库源脚本一致（独立运行时自带降级）
    repo_worker = Path(__file__).resolve().parents[1] / "scripts" / "dev" / "paddle_ocr_worker.py"
    assert (ext_dir / "paddle_ocr_worker.py").read_bytes() == repo_worker.read_bytes()

    install_calls = runner.install_calls
    assert len(install_calls) == 2
    paddle_cmd = install_calls[0]["args"]
    assert "paddlepaddle==3.2.2" in paddle_cmd
    assert "--index-url" in paddle_cmd
    assert paddle_cmd[paddle_cmd.index("--index-url") + 1] == "https://paddle.example/cpu"
    assert paddle_cmd[paddle_cmd.index("--extra-index-url") + 1] == "https://mirror.example/simple"
    deps_cmd = install_calls[1]["args"]
    assert deps_cmd[deps_cmd.index("-r") + 1].endswith(provisioning.OCR_REQUIREMENTS_FILENAME)
    assert deps_cmd[deps_cmd.index("--index-url") + 1] == "https://mirror.example/simple"

    state = read_manifest_state("ocr", settings=settings)
    assert state.valid
    config = state.manifest["config"]
    assert config["ocr_worker_script"] == "paddle_ocr_worker.py"
    assert config["ocr_worker_python"] == _python_exe_rel()
    assert config["model_cache_dir"] == "cache"
    assert config["env"]["PADDLE_PDX_MODEL_SOURCE"] == "modelscope"
    assert manifest_entry_detail("ocr", state.manifest, ext_dir)[0] is True
    assert resolve_ocr_worker_script(settings=settings) == ext_dir / "paddle_ocr_worker.py"
    assert resolve_ocr_worker_python(settings=settings) == str(ext_dir / _python_exe_rel())
    worker_env = resolve_ocr_worker_env(settings=settings)
    assert worker_env["PADDLE_PDX_MODEL_SOURCE"] == "modelscope"
    assert worker_env["PADDLE_PDX_CACHE_HOME"] == str(ext_dir / "cache")
    meta = json.loads((ext_dir / "install-meta.json").read_text(encoding="utf-8"))
    assert meta["source"] == "official"
    assert meta["components"]["runtime"]["sha256"] == hashlib.sha256(tar_bytes).hexdigest()
    assert meta["components"]["worker"]["sha256"]

    # 模拟模型缓存已下载文件 + 新版本配方 → 升级复用 runtime 与 cache，不再 pip 安装/下载 Python
    sentinel = ext_dir / "cache" / "official_models" / "model.bin"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"model-cache")
    old_version = provisioning.OCR_EXTENSION_VERSION
    monkeypatch.setattr(provisioning, "OCR_EXTENSION_VERSION", "1.1.0")
    runner2 = _FakeRunner()
    monkeypatch.setattr(provisioning, "run_command", runner2)
    hits_before = dict(server.hits)
    upgraded = provisioning.provision_extension(
        "ocr",
        upgrade=True,
        index_url="https://mirror.example/simple",
        paddle_index_url="https://paddle.example/cpu",
        settings=settings,
    )
    assert upgraded["ok"] is True and upgraded["action"] == "upgraded"
    assert upgraded["version"] == "1.1.0"
    assert upgraded["previous_version"] == old_version
    assert upgraded["components"]["runtime"]["reused_from"] == "existing"
    assert upgraded["components"]["model_cache"]["reused_from"] == "existing"
    assert server.hits.get("/python.tar.gz") == hits_before.get("/python.tar.gz")
    assert runner2.calls == []
    state2 = read_manifest_state("ocr", settings=settings)
    assert state2.valid and state2.manifest["version"] == "1.1.0"
    assert (ext_root / "ocr" / "cache" / "official_models" / "model.bin").read_bytes() == b"model-cache"
    assert (ext_root / "ocr" / _python_exe_rel()).is_file()

    # 降到同版本之后再次 upgrade 应拒绝
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_extension("ocr", upgrade=True, settings=settings)
    assert exc.value.status_code == 409


def test_official_ocr_runtime_bootstraps_pip_via_get_pip(
    tmp_path, monkeypatch, file_server, ext_root
):
    base, server = file_server
    settings = _settings(tmp_path)
    tar_bytes = _python_tar_gz()
    get_pip = b"print('get-pip')"
    server.files["/python.tar.gz"] = tar_bytes
    server.files["/get-pip.py"] = get_pip
    _point_python_at(monkeypatch, base, tar_bytes)
    monkeypatch.setenv("ZHIWEN_PROVISION_GET_PIP_URL", f"{base}/get-pip.py")

    state = {"pip_ok": False}
    calls: list[list[str]] = []

    def runner(args, *, cwd=None, env=None, timeout=1800.0):
        argv = [str(a) for a in args]
        calls.append(argv)
        if argv[1:4] == ["-m", "pip", "--version"]:
            return subprocess.CompletedProcess(argv, 0 if state["pip_ok"] else 1, "", "")
        if argv[1:3] == ["-m", "ensurepip"]:
            return subprocess.CompletedProcess(argv, 1, "", "ensurepip unavailable")
        if len(argv) >= 2 and argv[1].endswith("get-pip.py"):
            state["pip_ok"] = True
            return subprocess.CompletedProcess(argv, 0, "installed pip", "")
        if argv[1:4] == ["-m", "pip", "install"]:
            return subprocess.CompletedProcess(argv, 0, "ok", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(provisioning, "run_command", runner)
    result = provisioning.provision_extension("ocr", settings=settings)
    assert result["ok"] is True
    assert server.hits.get("/get-pip.py") == 1
    assert any(len(argv) >= 2 and argv[1].endswith("get-pip.py") for argv in calls)
    assert len([c for c in calls if c[1:4] == ["-m", "pip", "install"]]) == 2
    assert (ext_root / "ocr" / "runtime" / "pip-installed.json").is_file()
    # 默认镜像与默认模型源
    state_manifest = read_manifest_state("ocr", settings=settings).manifest
    assert state_manifest["config"]["env"]["PADDLE_PDX_MODEL_SOURCE"] == "bos"


def test_official_ocr_pip_failure_rolls_cleanly(
    tmp_path, monkeypatch, file_server, ext_root
):
    base, server = file_server
    settings = _settings(tmp_path)
    tar_bytes = _python_tar_gz()
    server.files["/python.tar.gz"] = tar_bytes
    _point_python_at(monkeypatch, base, tar_bytes)

    def runner(args, *, cwd=None, env=None, timeout=1800.0):
        argv = [str(a) for a in args]
        if argv[1:4] == ["-m", "pip", "--version"]:
            return subprocess.CompletedProcess(argv, 0, "pip 24.0", "")
        if argv[1:4] == ["-m", "pip", "install"] and "paddlepaddle==3.2.2" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "ERROR: no matching distribution")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(provisioning, "run_command", runner)
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_extension("ocr", settings=settings)
    assert exc.value.status_code == 500
    assert "PaddlePaddle" in exc.value.detail
    assert not (ext_root / "ocr").exists()
    assert not list(ext_root.glob(".staging-ocr-*"))
    assert installer.current_job("ocr")["state"] == "failed"


def test_official_preflight_disk_space(
    tmp_path, monkeypatch, file_server, ext_root, fake_models, kb_runtime_archive
):
    monkeypatch.delenv("ZHIWEN_PROVISION_SKIP_DISK_CHECK")
    base, server = file_server
    settings = _settings(tmp_path)
    zip_bytes = _opensearch_zip()
    server.files["/opensearch.zip"] = zip_bytes
    _point_opensearch_at(monkeypatch, base, zip_bytes)

    # 空间不足：尚未开始下载即失败（507），不产生 staging/目标目录
    monkeypatch.setattr(provisioning, "_disk_free_bytes", lambda _p: 100 * 1024 ** 2)
    with pytest.raises(installer.ExtensionInstallError) as exc:
        provisioning.provision_extension(
            "knowledge_base", include_models=False, settings=settings
        )
    assert exc.value.status_code == 507
    assert "磁盘空间不足" in exc.value.detail and "OpenSearch" in exc.value.detail
    assert "GB" in exc.value.detail
    assert server.hits.get("/opensearch.zip", 0) == 0
    assert not (ext_root / "knowledge_base").exists()
    assert not list(ext_root.glob(".staging-knowledge_base-*"))
    assert installer.current_job("knowledge_base")["state"] == "failed"

    # 空间充足：仅装 OpenSearch
    monkeypatch.setattr(
        provisioning, "_disk_free_bytes", lambda _p: 10 * 1024 ** 3
    )
    provisioning.provision_extension(
        "knowledge_base", include_models=False, settings=settings
    )
    assert server.hits["/opensearch.zip"] == 1

    # 补下本地模型需要约 3GB：空间不足时失败且不调用下载器
    monkeypatch.setattr(provisioning, "_disk_free_bytes", lambda _p: 200 * 1024 ** 2)
    calls_before = list(fake_models.calls)
    with pytest.raises(installer.ExtensionInstallError) as exc2:
        provisioning.provision_knowledge_base_models(settings=settings)
    assert exc2.value.status_code == 507
    assert "BAAI/" in exc2.value.detail
    assert fake_models.calls == calls_before
    # 原安装保持完好
    assert read_manifest_state("knowledge_base", settings=settings).valid

    # 空间充足时补齐；之后即便空间很低，全部组件可复用则不再触发大空间预检
    monkeypatch.setattr(
        provisioning, "_disk_free_bytes", lambda _p: 10 * 1024 ** 3
    )
    provisioning.provision_knowledge_base_models(settings=settings)
    monkeypatch.setattr(provisioning, "_disk_free_bytes", lambda _p: 10 * 1024 ** 2)
    again = provisioning.provision_knowledge_base_models(settings=settings)
    assert again["ok"] is True

    # OCR：空间不足预检
    tar_bytes = _python_tar_gz()
    server.files["/python.tar.gz"] = tar_bytes
    _point_python_at(monkeypatch, base, tar_bytes)
    hits_before_ocr = dict(server.hits)
    monkeypatch.setattr(provisioning, "_disk_free_bytes", lambda _p: 200 * 1024 ** 2)
    with pytest.raises(installer.ExtensionInstallError) as exc3:
        provisioning.provision_extension("ocr", settings=settings)
    assert exc3.value.status_code == 507 and "OCR" in exc3.value.detail
    assert server.hits.get("/python.tar.gz", 0) == hits_before_ocr.get("/python.tar.gz", 0)


# ---------------------------------------------------------------------- 配方信息 / API


def test_recipe_info_and_update_flags():
    kb = provisioning.recipe_info("knowledge_base")
    ocr = provisioning.recipe_info("ocr")
    assert kb["version"] == provisioning.KNOWLEDGE_BASE_EXTENSION_VERSION
    assert kb["models_optional"] is True
    assert kb["local_models_supported"] is True
    assert kb["model_source_default"] == provisioning.MODEL_SOURCE_DEFAULT
    assert {c["name"] for c in kb["components"]} == {
        "opensearch",
        "runtime",
        "embedding",
        "reranker",
    }
    assert ocr["models_optional"] is True
    assert {c["name"] for c in ocr["components"]} == {"python", "pydeps", "worker"}
    assert provisioning.recipe_info("unknown") is None
    assert provisioning.official_update_available("knowledge_base", "0.9.0") is True
    assert provisioning.official_update_available("knowledge_base", "1.0.0") is True
    assert provisioning.official_update_available("knowledge_base", "1.1.0") is False
    assert provisioning.official_update_available("ocr", "not-a-version") is False
    assert provisioning.models_installed(
        {"embedding": {}, "reranker": {}, "runtime": {}}
    ) is True
    assert provisioning.models_installed({"embedding": {}, "reranker": {}}) is False
    assert provisioning.models_installed({"embedding": {}}) is False
    assert provisioning.models_installed(None) is False


def test_official_bundled_resources_resolve_and_load():
    worker = provisioning.find_worker_script_source()
    downloader_script = provisioning.find_model_downloader_script()
    assert worker.is_file() and worker.name == "paddle_ocr_worker.py"
    assert downloader_script.is_file() and downloader_script.name == "download_models.py"
    provisioning._downloader_cache.clear()
    module = provisioning._load_model_downloader()
    assert {"embedding", "reranker"} <= set(module.REPOS)
    assert callable(module.sync_repo)
    assert callable(module.download_file)


def test_ocr_requirement_recipe_matches_sidecar_file():
    req_path = Path(__file__).resolve().parents[1] / "requirements-ocr-service.txt"
    lines = [
        line.strip()
        for line in req_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines == provisioning.OCR_REQUIREMENTS
    assert provisioning.PADDLE_REQUIREMENT == "paddlepaddle==3.2.2"
    assert provisioning.PYTHON_STANDALONE_VERSION.startswith("3.12.")


def test_official_install_and_download_models_api(
    tmp_path, monkeypatch, file_server, ext_root, fake_models, kb_runtime_archive
):
    from app.api import extensions as ext_api

    base, server = file_server
    settings = _settings(tmp_path)
    monkeypatch.setattr(ext_api, "get_settings", lambda: settings)
    monkeypatch.setattr(
        "app.capabilities._probe_health",
        lambda _s: {
            "mysql": {"ok": True},
            "opensearch": {"ok": True},
            "ocr_worker": {"ok": False, "status": "stopped"},
        },
    )
    zip_bytes = _opensearch_zip()
    server.files["/opensearch.zip"] = zip_bytes
    _point_opensearch_at(monkeypatch, base, zip_bytes)

    out = ext_api.install_extension(
        "knowledge_base",
        ext_api.ExtensionInstallIn(source="official", include_models=False),
    )
    assert out["ok"] is True
    item = out["extension"]
    assert item["installed"] is True
    assert item["models_installed"] is False
    assert item["official_recipe"]["version"] == provisioning.KNOWLEDGE_BASE_EXTENSION_VERSION
    assert item["official_update_available"] is False
    assert item["components"]["opensearch"]["version"] == provisioning.OPENSEARCH_VERSION

    listed = ext_api.list_extensions()
    kb_item = next(e for e in listed["extensions"] if e["id"] == "knowledge_base")
    assert kb_item["official_recipe"]["models_optional"] is True
    assert kb_item["models_installed"] is False

    refreshed: list[str] = []
    service = SimpleNamespace(refresh=lambda: refreshed.append("rag"))
    out2 = ext_api.download_knowledge_base_models(
        ext_api.ExtensionInstallIn(), service=service
    )
    assert out2["ok"] is True and out2["action"] == "models"
    assert refreshed == ["rag"]
    assert out2["extension"]["models_installed"] is True
    assert {"embedding", "reranker", "runtime", "worker"} <= set(out2["extension"]["components"])

    with pytest.raises(HTTPException) as exc:
        ext_api.install_extension("nope", ext_api.ExtensionInstallIn(source="official"))
    assert exc.value.status_code == 404

    # 数据损坏（模拟）：官方源升级校验版本失败等错误映射为 HTTPException
    def _raise_conflict(*a, **k):
        raise installer.ExtensionInstallError("boom", 409)

    monkeypatch.setattr(provisioning, "provision_extension", _raise_conflict)
    with pytest.raises(HTTPException) as exc2:
        ext_api.upgrade_extension("knowledge_base", ext_api.ExtensionInstallIn(source="official"))
    assert exc2.value.status_code == 409 and exc2.value.detail == "boom"

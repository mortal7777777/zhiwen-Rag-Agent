"""阶段 3 扩展包机制测试（不联网、不依赖真实大包/MySQL/OpenSearch）。

覆盖：
- 3A：扩展目录/manifest 校验/坏清单容错、resolver 优先级（env > manifest > 默认）、
  无扩展包旧路径不回归、external 模式与 capabilities 新字段；
- 3B：本地归档（zip/tar.gz）/本地目录/URL 下载/上传/目录 catalog 安装成功与失败清理、
  sha256 校验、zip-slip/符号链接/体积上限、staging 原子替换、升级/回滚/同版本拒绝、
  并发 409 与任务进度、卸载（先停自有服务、标记、越界拒绝、保留 data/meta）、
  API 路由与鉴权（ZHIWEN_API_TOKEN）。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import extension_installer as installer
from app import runtime_config
from app.capabilities import capabilities_snapshot, ocr_worker_installed
from app.extension_supervisor import ExtensionSupervisor
from app.extensions import (
    DEFAULT_OPENSEARCH_HOME,
    ManifestError,
    catalog_entry_for,
    compare_versions,
    extensions_dir,
    load_catalog,
    read_manifest_state,
    resolve_ocr_url,
    resolve_ocr_worker_python,
    resolve_ocr_worker_script,
    resolve_opensearch_home,
    resolve_opensearch_url,
    validate_manifest,
)


# ---------------------------------------------------------------------- 夹具与构造


def _settings(tmp_path: Path, **attrs):
    base = dict(
        data_dir=tmp_path / "data",
        meta_dir=tmp_path / "meta",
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


def _manifest_bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def _kb_manifest(version="1.0.0", kind="local", config=None, **extra) -> dict:
    data = {
        "schema": 1,
        "id": "knowledge_base",
        "name": "知识库",
        "version": version,
        "kind": kind,
    }
    data["config"] = (
        config
        if config is not None
        else (
            {"opensearch_home": "opensearch"}
            if kind == "local"
            else {"url": "http://127.0.0.1:19200"}
        )
    )
    data.update(extra)
    return data


def _ocr_manifest(version="1.0.0", kind="local", config=None, **extra) -> dict:
    data = {"schema": 1, "id": "ocr", "name": "OCR", "version": version, "kind": kind}
    data["config"] = (
        config
        if config is not None
        else (
            {"ocr_worker_script": "worker.py", "ocr_worker_python": "runtime/python"}
            if kind == "local"
            else {"url": "http://127.0.0.1:18090"}
        )
    )
    data.update(extra)
    return data


def _zip_bytes(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            if isinstance(content, str):
                content = content.encode("utf-8")
            zf.writestr(name, content)
    return buf.getvalue()


def _ocr_files(version="1.0.0", manifest=None, prefix="") -> dict[str, bytes]:
    data = {
        "manifest.json": _manifest_bytes(manifest or _ocr_manifest(version)),
        "worker.py": f"# ocr worker {version}\n".encode("utf-8"),
        "runtime/python": b"stub-python",
    }
    if prefix:
        return {f"{prefix}/{name}": content for name, content in data.items()}
    return data


def _kb_files(version="1.0.0", manifest=None, prefix="") -> dict[str, bytes]:
    data = {
        "manifest.json": _manifest_bytes(manifest or _kb_manifest(version)),
        "opensearch/bin/opensearch.bat": b"@echo off\n",
        "opensearch/bin/opensearch": b"#!/bin/sh\n",
        "opensearch/README.txt": f"kb {version}".encode("utf-8"),
    }
    if prefix:
        return {f"{prefix}/{name}": content for name, content in data.items()}
    return data


def _write_zip(path: Path, files: dict[str, bytes | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_zip_bytes(files))
    return path


def _write_tar_gz(path: Path, files: dict[str, bytes | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tf:
        for name, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(raw))
    return path


def _sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    hasher.update(Path(path).read_bytes())
    return hasher.hexdigest()


def _local_payload(path: Path, sha: str | None = None) -> dict:
    return {
        "source": "local",
        "path": str(path),
        "sha256": _sha256(path) if sha is None else sha,
    }


@contextlib.contextmanager
def _serve(payload: bytes, status: int = 200):
    holder = {"requests": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            holder["requests"] += 1
            if status != 200:
                self.send_response(status)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):  # noqa: D401
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/ocr.zip", holder
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _write_extension_manifest(tmp_path: Path, ext_id: str, manifest: dict) -> Path:
    ext_dir = tmp_path / "extensions" / ext_id
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return ext_dir


# ---------------------------------------------------------------------- 3A 目录与清单


def test_extensions_dir_resolution_priority(monkeypatch, tmp_path):
    settings = _settings(tmp_path)
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(tmp_path / "explicit"))
    monkeypatch.setenv("ZHIWEN_USER_DATA", str(tmp_path / "ud"))
    assert extensions_dir(settings=settings) == tmp_path / "explicit"

    monkeypatch.delenv("ZHIWEN_EXTENSIONS_DIR")
    assert extensions_dir(settings=settings) == tmp_path / "ud" / "extensions"

    monkeypatch.delenv("ZHIWEN_USER_DATA")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    env = {"APPDATA": str(tmp_path / "appdata"), "XDG_DATA_HOME": str(tmp_path / "xdg")}
    frozen_dir = extensions_dir(env=env, settings=settings)
    assert frozen_dir.name == "extensions"
    assert frozen_dir.parent.name == "zhiwen-desktop"

    monkeypatch.delattr(sys, "frozen", raising=False)
    assert extensions_dir(env={}, settings=settings) == settings.data_dir / "extensions"
    assert extensions_dir(env={"DATA_DIR": str(tmp_path / "d")}) == (
        tmp_path / "d" / "extensions"
    )


def test_manifest_validation_variants(tmp_path):
    good = validate_manifest(
        _kb_manifest("1.2.3"), expected_id="knowledge_base", base_dir=tmp_path
    )
    assert good["version"] == "1.2.3"
    assert good["kind"] == "local"
    assert good["config"]["opensearch_home"] == "opensearch"

    ocr_ext = validate_manifest(
        _ocr_manifest("2.0.0", kind="external"), expected_id="ocr", base_dir=tmp_path
    )
    assert ocr_ext["kind"] == "external"
    assert ocr_ext["config"]["url"] == "http://127.0.0.1:18090"

    bad_cases = [
        ({"schema": 2, "id": "ocr", "version": "1.0.0", "config": {"ocr_worker_script": "w.py"}}, "schema"),
        (_kb_manifest(id="unknown"), "id"),
        (_kb_manifest(version="v1"), "version"),
        (_kb_manifest(kind="weird"), "kind"),
        (_kb_manifest(kind="external", config={}), "config.url"),
        (_kb_manifest(config={}), "opensearch_home"),
        (_kb_manifest(config={"opensearch_home": "../escape"}), "越界"),
        (_kb_manifest(config={"opensearch_home": str(tmp_path / "abs")}), "绝对路径"),
        (_kb_manifest(config="not-object"), "config"),
        (_kb_manifest(health={"type": "http", "port": 99999}), "port"),
        (_ocr_manifest(config={"ocr_worker_script": "w.py", "env": {"BAD KEY": "1"}}), "env"),
    ]
    for manifest, needle in bad_cases:
        with pytest.raises(ManifestError) as exc:
            validate_manifest(manifest, base_dir=tmp_path)
        assert needle in str(exc.value), (needle, str(exc.value))

    # 显式允许外部绝对路径后可通过
    allowed = validate_manifest(
        _kb_manifest(
            config={
                "opensearch_home": str(tmp_path / "abs"),
                "allow_external_paths": True,
            }
        ),
        base_dir=tmp_path,
    )
    assert allowed["config"]["allow_external_paths"] is True

    with pytest.raises(ManifestError):
        validate_manifest(_ocr_manifest(), expected_id="knowledge_base", base_dir=tmp_path)


def test_version_compare_semantics():
    assert compare_versions("1.2.0", "1.2.0") == 0
    assert compare_versions("1.10.0", "1.2.0") == 1
    assert compare_versions("2.0.0", "10.0.0") == -1
    assert compare_versions("1.0.0", "1.0.0-rc1") == 1
    assert compare_versions("1.0.0-rc1", "1.0.0") == -1


def test_bad_manifest_never_crashes_capabilities(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    ext_dir = tmp_path / "extensions" / "ocr"
    ext_dir.mkdir(parents=True)
    (ext_dir / "manifest.json").write_text("{not valid json", encoding="utf-8")

    state = read_manifest_state("ocr", settings=settings)
    assert state.exists is True
    assert state.valid is False
    assert "JSON" in state.error

    monkeypatch.setattr("app.capabilities._ocr_worker_reachable", lambda *a, **k: False)
    snap = capabilities_snapshot(settings, probe=False)
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert ocr["installed"] is False
    assert ocr["status"] == "not_installed"
    assert ocr["manifest_error"]
    assert "manifest" in ocr["detail"] or "JSON" in ocr["detail"]
    assert ocr["uninstallable"] is True

    # OCR manifest 指向错误 id / 缺字段同样只转为 detail
    (ext_dir / "manifest.json").write_text(
        json.dumps({"schema": 1, "id": "knowledge_base", "version": "1.0.0"}),
        encoding="utf-8",
    )
    state2 = read_manifest_state("ocr", settings=settings)
    assert state2.valid is False and "清单无效" in state2.error


def test_kb_invalid_manifest_reports_not_installed(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    ext_dir = tmp_path / "extensions" / "knowledge_base"
    ext_dir.mkdir(parents=True)
    (ext_dir / "manifest.json").write_text(
        json.dumps({"schema": 1, "id": "knowledge_base", "version": "1.0.0", "kind": "local", "config": {"opensearch_home": "missing"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("app.capabilities._ocr_worker_reachable", lambda *a, **k: False)
    snap = capabilities_snapshot(settings, probe=False)
    kb = next(e for e in snap["extensions"] if e["id"] == "knowledge_base")
    assert kb["installed"] is False
    assert kb["status"] == "not_installed"
    assert "OpenSearch" in kb["entry_detail"] or "缺少" in kb["entry_detail"]


# ---------------------------------------------------------------------- 3A resolver 优先级


def test_resolver_opensearch_env_manifest_default(tmp_path):
    settings = _settings(tmp_path)
    ext_dir = tmp_path / "extensions"
    os_home = ext_dir / "knowledge_base" / "opensearch"
    (os_home / "bin").mkdir(parents=True)
    (os_home / "bin" / "opensearch.bat").write_text("@echo off\n", encoding="utf-8")
    (os_home / "bin" / "opensearch").write_text("#!/bin/sh\n", encoding="utf-8")
    (ext_dir / "knowledge_base" / "manifest.json").write_text(
        json.dumps(_kb_manifest("1.0.0")), encoding="utf-8"
    )
    env = {"ZHIWEN_EXTENSIONS_DIR": str(ext_dir)}
    assert resolve_opensearch_home(env, settings=settings) == os_home.resolve()
    # 显式环境变量优先于 manifest
    assert resolve_opensearch_home(
        {**env, "ZHIWEN_OPENSEARCH_HOME": str(tmp_path / "env-os")}, settings=settings
    ) == tmp_path / "env-os"

    # 无扩展包：仓库指针 > 默认路径（旧行为不回归）
    empty = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "no-ext")}
    root = tmp_path / "repo"
    root.mkdir()
    assert resolve_opensearch_home(empty, root=root, settings=settings) == Path(
        DEFAULT_OPENSEARCH_HOME
    )
    pointer = root / ".zhiwen-opensearch"
    pointer.write_text("  " + str(tmp_path / "ptr-os") + "  \n", encoding="utf-8")
    assert resolve_opensearch_home(empty, root=root, settings=settings) == tmp_path / "ptr-os"


def test_resolver_ocr_script_python_and_env(tmp_path):
    settings = _settings(tmp_path)
    ext_dir = tmp_path / "extensions" / "ocr"
    (ext_dir / "runtime").mkdir(parents=True)
    (ext_dir / "worker.py").write_text("# stub", encoding="utf-8")
    (ext_dir / "runtime" / "python").write_text("stub", encoding="utf-8")
    (ext_dir / "manifest.json").write_text(
        json.dumps(_ocr_manifest("1.0.0")), encoding="utf-8"
    )
    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    assert resolve_ocr_worker_script(env, settings=settings) == (ext_dir / "worker.py").resolve()
    assert resolve_ocr_worker_python(env, settings=settings) == str(
        (ext_dir / "runtime" / "python").resolve()
    )
    # 显式环境变量优先于 manifest
    override_script = tmp_path / "custom_worker.py"
    override_python = tmp_path / "custom_python.exe"
    assert resolve_ocr_worker_script(
        {**env, "OCR_WORKER_SCRIPT": str(override_script)}, settings=settings
    ) == override_script
    assert resolve_ocr_worker_python(
        {**env, "OCR_WORKER_PYTHON": str(override_python)}, settings=settings
    ) == str(override_python)

    # 无扩展包：仓库默认脚本 + 后端解释器（非冻结）
    empty = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "no-ext")}
    default_script = resolve_ocr_worker_script(empty, settings=settings)
    assert default_script.name == "paddle_ocr_worker.py"
    assert default_script.is_file()
    assert resolve_ocr_worker_python(empty, settings=settings) == sys.executable


def test_resolver_external_urls(tmp_path):
    settings = _settings(tmp_path)
    ext_dir = tmp_path / "extensions"
    _write_extension_manifest(
        tmp_path,
        "knowledge_base",
        _kb_manifest("2.0.0", kind="external", config={"url": "http://search.ext:9200"}),
    )
    _write_extension_manifest(
        tmp_path,
        "ocr",
        _ocr_manifest("2.0.0", kind="external", config={"url": "http://ocr.ext:8090"}),
    )
    env = {"ZHIWEN_EXTENSIONS_DIR": str(ext_dir)}
    assert resolve_opensearch_url(settings, env=env) == "http://search.ext:9200"
    assert resolve_ocr_url(settings, env=env) == "http://ocr.ext:8090"
    # 显式 env 覆盖 manifest
    assert (
        resolve_opensearch_url(settings, env={**env, "OPENSEARCH_URL": "http://env-os:9200"})
        == "http://env-os:9200"
    )
    assert (
        resolve_ocr_url(settings, env={**env, "PADDLE_OCR_URL": "http://env-ocr:8090"})
        == "http://env-ocr:8090"
    )
    # 无扩展包 → 沿用设置
    empty = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "empty")}
    assert resolve_opensearch_url(settings, env=empty) == "http://127.0.0.1:19200"
    assert resolve_ocr_url(settings, env=empty) == "http://127.0.0.1:18090"


# ---------------------------------------------------------------------- 3B 安装成功


def test_install_ocr_zip_success_and_capabilities(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    pkg = _write_zip(tmp_path / "ocr-1.0.0.zip", _ocr_files("1.0.0"))
    sha = _sha256(pkg)
    result = installer.install_extension(
        "ocr",
        {"source": "local", "path": str(pkg), "sha256": sha},
        settings=settings,
    )
    assert result["ok"] is True
    assert result["action"] == "installed"
    assert result["version"] == "1.0.0"
    assert result["job"]["state"] == "succeeded"
    assert result["job"]["progress"] == 1.0

    ext_dir = tmp_path / "extensions" / "ocr"
    assert (ext_dir / "manifest.json").is_file()
    assert (ext_dir / "worker.py").is_file()
    meta = json.loads((ext_dir / "install-meta.json").read_text(encoding="utf-8"))
    assert meta["source"] == "local"
    assert meta["sha256"] == sha
    assert meta["installed_at"]
    assert list((tmp_path / "extensions").glob(".staging-*")) == []

    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    assert resolve_ocr_worker_script(env, settings=settings) == (ext_dir / "worker.py").resolve()
    assert resolve_ocr_worker_python(env, settings=settings) == str(
        (ext_dir / "runtime" / "python").resolve()
    )

    snap = capabilities_snapshot(settings, probe=False)
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert ocr["installed"] is True
    assert ocr["version"] == "1.0.0"
    assert ocr["source"] == "local"
    assert ocr["kind"] == "local"
    assert ocr["installed_at"] == meta["installed_at"]
    assert ocr["uninstallable"] is True
    assert ocr["update_available"] is False
    assert ocr["available_version"] is None
    assert ocr_worker_installed(settings) is True


def test_install_kb_zip_success_and_supervisor_resolution(tmp_path):
    settings = _settings(tmp_path)
    pkg = _write_zip(tmp_path / "kb-1.0.0.zip", _kb_files("1.0.0"))
    result = installer.install_extension(
        "knowledge_base", _local_payload(pkg), settings=settings
    )
    assert result["ok"] is True and result["version"] == "1.0.0"
    ext_dir = tmp_path / "extensions" / "knowledge_base"
    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    assert resolve_opensearch_home(env, settings=settings) == (ext_dir / "opensearch").resolve()

    snap = capabilities_snapshot(settings, probe=False)
    kb = next(e for e in snap["extensions"] if e["id"] == "knowledge_base")
    assert kb["installed"] is True
    assert kb["version"] == "1.0.0"
    assert kb["source"] == "local"
    assert kb["uninstallable"] is True
    assert kb["status"] != "not_installed"


def test_install_tar_gz_with_nested_root(tmp_path):
    settings = _settings(tmp_path)
    pkg = _write_tar_gz(
        tmp_path / "ocr.tar.gz", _ocr_files("1.2.0", prefix="ocr-ext")
    )
    result = installer.install_extension("ocr", _local_payload(pkg), settings=settings)
    assert result["ok"] is True and result["version"] == "1.2.0"
    ext_dir = tmp_path / "extensions" / "ocr"
    assert (ext_dir / "manifest.json").is_file()
    assert (ext_dir / "worker.py").is_file()


def test_install_from_directory_source(tmp_path):
    settings = _settings(tmp_path)
    src = tmp_path / "local-ocr-pkg"
    for name, content in _ocr_files("1.3.0").items():
        target = src / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    result = installer.install_extension(
        "ocr", {"source": "local", "path": str(src)}, settings=settings
    )
    assert result["ok"] is True and result["version"] == "1.3.0"
    meta = json.loads(
        (tmp_path / "extensions" / "ocr" / "install-meta.json").read_text(encoding="utf-8")
    )
    assert len(meta["sha256"]) == 64
    # 提供了错误期望值时拒绝
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension(
            "knowledge_base",
            {"source": "local", "path": str(src), "sha256": "0" * 64},
            settings=settings,
        )
    assert exc.value.status_code == 400


def test_install_from_url_success_and_errors(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    payload = _zip_bytes(_ocr_files("1.5.0"))
    sha = hashlib.sha256(payload).hexdigest()
    with _serve(payload) as (url, holder):
        # 缺 sha256 → 400 且不发起下载
        with pytest.raises(installer.ExtensionInstallError) as exc:
            installer.install_extension("ocr", {"source": "url", "url": url}, settings=settings)
        assert exc.value.status_code == 400 and "sha256" in exc.value.detail
        assert holder["requests"] == 0

        # sha 不匹配 → 400，不留下安装目录与 staging
        with pytest.raises(installer.ExtensionInstallError) as exc:
            installer.install_extension(
                "ocr", {"source": "url", "url": url, "sha256": "f" * 64}, settings=settings
            )
        assert exc.value.status_code == 400 and "sha256" in exc.value.detail
        assert holder["requests"] == 1
        assert not (tmp_path / "extensions" / "ocr").exists()
        assert list((tmp_path / "extensions").glob(".staging-*")) == []

        # 正确 sha → 安装成功
        result = installer.install_extension(
            "ocr", {"source": "url", "url": url, "sha256": sha}, settings=settings
        )
        assert result["ok"] is True and result["version"] == "1.5.0"
        meta = json.loads(
            (tmp_path / "extensions" / "ocr" / "install-meta.json").read_text(encoding="utf-8")
        )
        assert meta["source"] == "url" and meta["sha256"] == sha
        assert holder["requests"] == 2

    # 404 → 502
    with _serve(b"missing", status=404) as (url404, _holder):
        with pytest.raises(installer.ExtensionInstallError) as exc:
            installer.install_extension(
                "knowledge_base",
                {"source": "url", "url": url404, "sha256": "a" * 64},
                settings=settings,
            )
        assert exc.value.status_code == 502 and "404" in exc.value.detail


def test_install_upload_success_and_validation(tmp_path):
    settings = _settings(tmp_path)
    payload = _zip_bytes(_ocr_files("1.4.0"))
    sha = hashlib.sha256(payload).hexdigest()
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension_upload(
            "ocr", io.BytesIO(payload), "ocr.zip", None, settings=settings
        )
    assert exc.value.status_code == 400 and "sha256" in exc.value.detail

    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension_upload(
            "ocr", io.BytesIO(payload), "ocr.zip", "0" * 64, settings=settings
        )
    assert exc.value.status_code == 400

    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension_upload(
            "ocr", io.BytesIO(payload), "ocr.exe", sha, settings=settings
        )
    assert exc.value.status_code == 400

    result = installer.install_extension_upload(
        "ocr", io.BytesIO(payload), "ocr.zip", sha, settings=settings
    )
    assert result["ok"] is True and result["version"] == "1.4.0"
    meta = json.loads(
        (tmp_path / "extensions" / "ocr" / "install-meta.json").read_text(encoding="utf-8")
    )
    assert meta["source"] == "upload" and meta["sha256"] == sha
    assert list((tmp_path / "extensions").glob(".staging-*")) == []


def test_catalog_listing_update_flag_and_catalog_install(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    v1 = _write_zip(tmp_path / "ocr-1.0.0.zip", _ocr_files("1.0.0"))
    installer.install_extension("ocr", _local_payload(v1), settings=settings)

    packages = tmp_path / "packages"
    v2 = _write_zip(packages / "ocr-2.0.0.zip", _ocr_files("2.0.0"))
    catalog_file = tmp_path / "catalog.json"
    catalog_file.write_text(
        json.dumps(
            {
                "extensions": [
                    {
                        "id": "ocr",
                        "version": "2.0.0",
                        "name": "OCR 扩展",
                        "description": "OCR 扩展包",
                        "path": "packages/ocr-2.0.0.zip",
                        "sha256": _sha256(v2),
                        "size": v2.stat().st_size,
                    },
                    {"id": "unknown", "version": "1.0.0", "url": "http://x"},
                    {"id": "knowledge_base", "version": "bad-version", "path": "x"},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG", str(catalog_file))

    entries = load_catalog()
    assert len(entries) == 1
    assert entries[0]["id"] == "ocr"
    assert Path(entries[0]["path"]) == (packages / "ocr-2.0.0.zip").resolve()
    assert catalog_entry_for("ocr")["version"] == "2.0.0"

    snap = capabilities_snapshot(settings, probe=False)
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert ocr["version"] == "1.0.0"
    assert ocr["available_version"] == "2.0.0"
    assert ocr["update_available"] is True

    from app.api import extensions as ext_api

    monkeypatch.setattr(ext_api, "get_settings", lambda: settings)
    listed = ext_api.list_extensions()
    item = next(e for e in listed["extensions"] if e["id"] == "ocr")
    assert item["catalog_entry"]["version"] == "2.0.0"
    assert item["managed"] is True
    assert Path(listed["extensions_dir"]) == tmp_path / "extensions"

    # 通过 catalog 升级到 2.0.0
    result = installer.install_extension(
        "ocr", {"source": "catalog"}, upgrade=True, settings=settings
    )
    assert result["ok"] is True and result["version"] == "2.0.0"
    meta = json.loads(
        (tmp_path / "extensions" / "ocr" / "install-meta.json").read_text(encoding="utf-8")
    )
    assert meta["source"] == "catalog"
    snap2 = capabilities_snapshot(settings, probe=False)
    ocr2 = next(e for e in snap2["extensions"] if e["id"] == "ocr")
    assert ocr2["version"] == "2.0.0"
    assert ocr2["update_available"] is False


# ---------------------------------------------------------------------- 3B 失败清理与安全


def test_install_sha_mismatch_cleans_staging_and_marks_job(tmp_path):
    settings = _settings(tmp_path)
    pkg = _write_zip(tmp_path / "ocr.zip", _ocr_files("1.0.0"))
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(pkg, sha="0" * 64), settings=settings)
    assert exc.value.status_code == 400
    root = tmp_path / "extensions"
    assert not (root / "ocr").exists()
    assert list(root.glob(".staging-*")) == []
    job = installer.current_job("ocr")
    assert job["state"] == "failed" and "sha256" in job["error"]
    # 缺少 sha256（本地归档）同样拒绝
    with pytest.raises(installer.ExtensionInstallError) as exc2:
        installer.install_extension(
            "ocr", {"source": "local", "path": str(pkg)}, settings=settings
        )
    assert exc2.value.status_code == 400
    # 非法 sha 格式
    with pytest.raises(installer.ExtensionInstallError) as exc3:
        installer.install_extension(
            "ocr", {"source": "local", "path": str(pkg), "sha256": "xyz"}, settings=settings
        )
    assert exc3.value.status_code == 400


def test_install_rejects_zip_slip_and_symlink(tmp_path):
    settings = _settings(tmp_path)
    root = tmp_path / "extensions"

    # zip-slip：../evil.txt
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in _ocr_files("1.0.0").items():
            zf.writestr(name, content)
        zf.writestr("../evil.txt", "pwned")
    evil_zip = tmp_path / "slip.zip"
    evil_zip.write_bytes(buf.getvalue())
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(evil_zip), settings=settings)
    assert exc.value.status_code == 400 and ("越界" in exc.value.detail or ".." in exc.value.detail)
    assert not (tmp_path / "evil.txt").exists()
    assert not (root / "ocr").exists()
    assert list(root.glob(".staging-*")) == []

    # 绝对路径
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w") as zf:
        for name, content in _ocr_files("1.0.0").items():
            zf.writestr(name, content)
        zf.writestr("/abs-evil.txt", "pwned")
    abs_zip = tmp_path / "abs.zip"
    abs_zip.write_bytes(buf2.getvalue())
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(abs_zip), settings=settings)
    assert exc.value.status_code == 400

    # zip 符号链接条目
    buf3 = io.BytesIO()
    with zipfile.ZipFile(buf3, "w") as zf:
        for name, content in _ocr_files("1.0.0").items():
            zf.writestr(name, content)
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "../outside")
    link_zip = tmp_path / "link.zip"
    link_zip.write_bytes(buf3.getvalue())
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(link_zip), settings=settings)
    assert exc.value.status_code == 400 and "符号链接" in exc.value.detail

    # tar 符号链接条目
    tar_path = tmp_path / "link.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for name, content in _ocr_files("1.0.0").items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
        link_info = tarfile.TarInfo("link2")
        link_info.type = tarfile.SYMTYPE
        link_info.linkname = "../outside"
        tf.addfile(link_info)
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(tar_path), settings=settings)
    assert exc.value.status_code == 400 and ("符号链接" in exc.value.detail or "链接" in exc.value.detail)


def test_install_validation_failures_clean_staging(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    root = tmp_path / "extensions"

    # 缺入口产物
    missing_entry = _write_zip(
        tmp_path / "missing-entry.zip",
        {
            "manifest.json": _manifest_bytes(_ocr_manifest("1.0.0")),
            "worker.py": b"# stub\n",
            # 缺 runtime/python
        },
    )
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(missing_entry), settings=settings)
    assert exc.value.status_code == 400 and "入口" in exc.value.detail
    assert not (root / "ocr").exists()
    assert list(root.glob(".staging-*")) == []

    # 版本不合法
    bad_version = _write_zip(
        tmp_path / "bad-version.zip",
        {
            "manifest.json": _manifest_bytes(_ocr_manifest("not-a-version")),
            "worker.py": b"# stub\n",
            "runtime/python": b"stub",
        },
    )
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(bad_version), settings=settings)
    assert exc.value.status_code == 400 and "version" in exc.value.detail
    assert list(root.glob(".staging-*")) == []

    # 根目录没有 manifest.json
    no_manifest = _write_zip(tmp_path / "no-manifest.zip", {"readme.txt": "hi"})
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(no_manifest), settings=settings)
    assert exc.value.status_code == 400 and "manifest" in exc.value.detail

    # 解压体积上限（zip bomb 防护）
    bomb = _write_zip(tmp_path / "bomb.zip", _ocr_files("1.0.0"))
    monkeypatch.setenv("ZHIWEN_EXTENSION_MAX_UNCOMPRESSED_BYTES", "16")
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(bomb), settings=settings)
    assert exc.value.status_code == 400 and "上限" in exc.value.detail
    assert list(root.glob(".staging-*")) == []


# ---------------------------------------------------------------------- 3B 升级 / 回滚


def test_upgrade_success_and_version_rules(tmp_path):
    settings = _settings(tmp_path)
    v1 = _write_zip(tmp_path / "v1.zip", _ocr_files("1.0.0"))
    v2 = _write_zip(tmp_path / "v2.zip", _ocr_files("1.1.0"))
    v0 = _write_zip(tmp_path / "v0.zip", _ocr_files("0.9.0"))
    installer.install_extension("ocr", _local_payload(v1), settings=settings)
    ext_dir = tmp_path / "extensions" / "ocr"

    # 同版本拒绝
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(v1), upgrade=True, settings=settings)
    assert exc.value.status_code == 409 and "无需升级" in exc.value.detail
    # 降级拒绝
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(v0), upgrade=True, settings=settings)
    assert exc.value.status_code == 409 and "低于" in exc.value.detail
    assert json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))["version"] == "1.0.0"

    # 失败的升级（sha 错）不动旧版本
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension(
            "ocr", _local_payload(v2, sha="a" * 64), upgrade=True, settings=settings
        )
    assert exc.value.status_code == 400
    assert json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert (ext_dir / "worker.py").is_file()
    assert list((tmp_path / "extensions").glob(".backup-*")) == []
    assert list((tmp_path / "extensions").glob(".staging-*")) == []

    # 重复 install 已有扩展 → 409
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(v1), settings=settings)
    assert exc.value.status_code == 409 and "已安装" in exc.value.detail

    # 成功升级
    result = installer.install_extension(
        "ocr", _local_payload(v2), upgrade=True, settings=settings
    )
    assert result["ok"] is True and result["action"] == "upgraded"
    assert result["version"] == "1.1.0" and result["previous_version"] == "1.0.0"
    assert json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))["version"] == "1.1.0"
    meta = json.loads((ext_dir / "install-meta.json").read_text(encoding="utf-8"))
    assert meta["upgrade_from"] == "1.0.0"
    assert list((tmp_path / "extensions").glob(".backup-*")) == []
    assert list((tmp_path / "extensions").glob(".staging-*")) == []
    snap = capabilities_snapshot(settings, probe=False)
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert ocr["version"] == "1.1.0"

    # 未安装扩展无法升级
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension(
            "knowledge_base", _local_payload(_write_zip(tmp_path / "kb.zip", _kb_files())), upgrade=True, settings=settings
        )
    assert exc.value.status_code == 404


def test_upgrade_swap_failure_rolls_back_old_version(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    v1 = _write_zip(tmp_path / "v1.zip", _ocr_files("1.0.0"))
    v2 = _write_zip(tmp_path / "v2.zip", _ocr_files("1.1.0"))
    installer.install_extension("ocr", _local_payload(v1), settings=settings)
    ext_dir = tmp_path / "extensions" / "ocr"
    old_worker = (ext_dir / "worker.py").read_text(encoding="utf-8")

    calls = {"n": 0}
    real_move = installer._move_dir

    def flaky_move(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("模拟写入新版本失败")
        return real_move(src, dst)

    monkeypatch.setattr(installer, "_move_dir", flaky_move)
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(v2), upgrade=True, settings=settings)
    assert exc.value.status_code == 500
    assert "回滚" in exc.value.detail
    assert json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert (ext_dir / "worker.py").read_text(encoding="utf-8") == old_worker
    assert list((tmp_path / "extensions").glob(".backup-*")) == []
    assert list((tmp_path / "extensions").glob(".staging-*")) == []
    job = installer.current_job("ocr")
    assert job["state"] == "failed" and "回滚" in job["error"]


def test_install_repairs_broken_extension_directory(tmp_path):
    settings = _settings(tmp_path)
    pkg = _write_zip(tmp_path / "ocr-fixed.zip", _ocr_files("2.0.0"))
    ext_dir = tmp_path / "extensions" / "ocr"
    ext_dir.mkdir(parents=True)
    (ext_dir / "manifest.json").write_text("{broken json", encoding="utf-8")
    (ext_dir / "junk.txt").write_text("stale", encoding="utf-8")

    result = installer.install_extension("ocr", _local_payload(pkg), settings=settings)
    assert result["ok"] is True and result["version"] == "2.0.0"
    assert not (ext_dir / "junk.txt").exists()
    assert (ext_dir / "manifest.json").is_file()
    state = read_manifest_state("ocr", settings=settings)
    assert state.valid and state.manifest["version"] == "2.0.0"
    assert list((tmp_path / "extensions").glob(".backup-*")) == []
    assert list((tmp_path / "extensions").glob(".staging-*")) == []
    snap = capabilities_snapshot(settings, probe=False)
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert ocr["installed"] is True and not ocr.get("manifest_error")


def test_cleanup_stale_artifacts_restores_backup_and_removes_leftovers(tmp_path):
    settings = _settings(tmp_path)
    root = tmp_path / "extensions"
    v1 = _write_zip(tmp_path / "ocr-v1.zip", _ocr_files("1.0.0"))
    installer.install_extension("ocr", _local_payload(v1), settings=settings)
    ext_dir = root / "ocr"

    # 模拟升级中断：旧目录已被改名为 .backup，新目录尚未写入
    backup = root / ".backup-ocr-interrupted"
    os.replace(ext_dir, backup)
    staging = root / ".staging-ocr-abc"
    staging.mkdir()
    (staging / "partial.txt").write_text("partial", encoding="utf-8")
    trash = root / ".trash-ocr-old"
    trash.mkdir()
    (trash / "old.txt").write_text("old", encoding="utf-8")

    result = installer.cleanup_stale_artifacts(settings=settings)
    assert result["restored"] == [".backup-ocr-interrupted"]
    assert ext_dir.is_dir() and (ext_dir / "manifest.json").is_file()
    assert not backup.exists() and not staging.exists() and not trash.exists()
    assert ".staging-ocr-abc" in result["removed"]
    assert ".trash-ocr-old" in result["removed"]
    assert result["errors"] == []
    assert read_manifest_state("ocr", settings=settings).valid

    # 目标存在时清理旧备份；ext_id 限定只处理该扩展
    backup2 = root / ".backup-ocr-older"
    shutil.copytree(ext_dir, backup2)
    other = root / ".staging-knowledge_base-keep"
    other.mkdir()
    result2 = installer.cleanup_stale_artifacts(settings=settings, ext_id="ocr")
    assert not backup2.exists()
    assert ext_dir.is_dir()
    assert other.exists()
    assert ".backup-ocr-older" in result2["removed"]

    # 全量清理移除其他扩展的残留，但不动扩展目录本身
    result3 = installer.cleanup_stale_artifacts(settings=settings)
    assert not other.exists()
    assert ext_dir.is_dir()
    assert result3["restored"] == []


def test_get_extensions_list_cleans_nothing_and_reports_repaired_state(tmp_path):
    settings = _settings(tmp_path)
    pkg = _write_zip(tmp_path / "kb.zip", _kb_files("1.0.0"))
    ext_dir = tmp_path / "extensions" / "knowledge_base"
    ext_dir.mkdir(parents=True)
    (ext_dir / "manifest.json").write_text("not-json", encoding="utf-8")

    snap = capabilities_snapshot(settings, probe=False)
    kb = next(e for e in snap["extensions"] if e["id"] == "knowledge_base")
    assert kb["installed"] is False and kb["manifest_error"]

    installer.install_extension("knowledge_base", _local_payload(pkg), settings=settings)
    snap2 = capabilities_snapshot(settings, probe=False)
    kb2 = next(e for e in snap2["extensions"] if e["id"] == "knowledge_base")
    assert kb2["installed"] is True and kb2["version"] == "1.0.0"


# ---------------------------------------------------------------------- 3B 并发 / 任务状态


def test_concurrent_install_conflict_and_job_progress(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    pkg = _write_zip(tmp_path / "ocr.zip", _ocr_files("1.0.0"))
    started = threading.Event()
    release = threading.Event()
    real_extract = installer._safe_extract

    def slow_extract(*args, **kwargs):
        started.set()
        assert release.wait(5), "测试等待提取放行超时"
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(installer, "_safe_extract", slow_extract)
    results: dict = {}

    def worker():
        try:
            results["ok"] = installer.install_extension(
                "ocr", _local_payload(pkg), settings=settings
            )
        except Exception as exc:  # noqa: BLE001
            results["err"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert started.wait(5), "安装线程未进入解压阶段"

    job = installer.current_job("ocr")
    assert job is not None
    assert job["state"] == "running"
    assert job["extension_id"] == "ocr"
    assert 0 <= job["progress"] <= 1

    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.install_extension("ocr", _local_payload(pkg), settings=settings)
    assert exc.value.status_code == 409 and "正在" in exc.value.detail
    with pytest.raises(installer.ExtensionInstallError) as exc2:
        installer.uninstall_extension("ocr", settings=settings)
    assert exc2.value.status_code == 409

    release.set()
    thread.join(timeout=10)
    assert "ok" in results, results
    assert results["ok"]["ok"] is True
    final_job = installer.current_job("ocr")
    assert final_job["state"] == "succeeded" and final_job["progress"] == 1.0


# ---------------------------------------------------------------------- 3B 卸载


def test_uninstall_stops_supervisor_before_delete_and_marks_removed(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    pkg = _write_zip(tmp_path / "ocr.zip", _ocr_files("1.0.0"))
    installer.install_extension("ocr", _local_payload(pkg), settings=settings)
    ext_dir = tmp_path / "extensions" / "ocr"

    events = []

    def fake_notify(ext_id, event, settings=None):
        events.append((ext_id, event, ext_dir.exists()))
        return {"ok": True, "action": "uninstalled"}

    monkeypatch.setattr("app.extension_supervisor.notify_extension_changed", fake_notify)
    result = installer.uninstall_extension("ocr", settings=settings)
    assert result["ok"] is True and result["action"] == "uninstalled"
    assert events == [("ocr", "uninstall", True)]
    assert not ext_dir.exists()
    assert (tmp_path / "extensions" / ".uninstalled-ocr").is_file()

    snap = capabilities_snapshot(settings, probe=False)
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert ocr["installed"] is False
    assert ocr["status"] == "not_installed"

    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.uninstall_extension("ocr", settings=settings)
    assert exc.value.status_code == 404


def test_uninstall_kb_preserves_user_data_and_marker_cleared_on_reinstall(tmp_path):
    settings = _settings(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.meta_dir.mkdir(parents=True, exist_ok=True)
    data_file = settings.data_dir / "user-doc.md"
    meta_file = settings.meta_dir / "manifest.json"
    data_file.write_text("user data", encoding="utf-8")
    meta_file.write_text("{}", encoding="utf-8")
    pkg = _write_zip(tmp_path / "kb.zip", _kb_files("1.0.0"))
    installer.install_extension("knowledge_base", _local_payload(pkg), settings=settings)

    installer.uninstall_extension("knowledge_base", settings=settings)
    assert data_file.read_text(encoding="utf-8") == "user data"
    assert meta_file.read_text(encoding="utf-8") == "{}"
    assert not (tmp_path / "extensions" / "knowledge_base").exists()
    assert (tmp_path / "extensions" / ".uninstalled-knowledge_base").is_file()

    snap = capabilities_snapshot(settings, probe=False)
    kb = next(e for e in snap["extensions"] if e["id"] == "knowledge_base")
    assert kb["installed"] is False
    assert kb["status"] == "not_installed"

    # 重新安装清除卸载标记
    installer.install_extension("knowledge_base", _local_payload(pkg), settings=settings)
    assert not (tmp_path / "extensions" / ".uninstalled-knowledge_base").exists()
    snap2 = capabilities_snapshot(settings, probe=False)
    kb2 = next(e for e in snap2["extensions"] if e["id"] == "knowledge_base")
    assert kb2["installed"] is True


def test_uninstall_rejects_non_directory_and_symlink_target(tmp_path):
    settings = _settings(tmp_path)
    root = tmp_path / "extensions"
    root.mkdir(parents=True, exist_ok=True)
    target = root / "ocr"
    target.write_text("not a directory", encoding="utf-8")
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.uninstall_extension("ocr", settings=settings)
    assert exc.value.status_code == 400 and "不是目录" in exc.value.detail
    assert target.is_file()
    target.unlink()

    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    try:
        (root / "ocr").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境无创建符号链接权限")
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.uninstall_extension("ocr", settings=settings)
    assert exc.value.status_code == 400 and "符号链接" in exc.value.detail
    assert keep.read_text(encoding="utf-8") == "keep"


def test_uninstall_and_install_reject_out_of_bounds_junction(tmp_path):
    import subprocess

    settings = _settings(tmp_path)
    root = tmp_path / "extensions"
    root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    link = root / "ocr"
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            pytest.skip("当前环境无法创建目录联接")
    else:
        link.symlink_to(outside, target_is_directory=True)

    # 读取清单：越界不跟随
    state = read_manifest_state("ocr", settings=settings)
    assert state.valid is False
    assert "越界" in state.error or "符号链接" in state.error

    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.uninstall_extension("ocr", settings=settings)
    assert exc.value.status_code == 400
    assert "越界" in exc.value.detail or "符号链接" in exc.value.detail
    assert keep.read_text(encoding="utf-8") == "keep"

    pkg = _write_zip(tmp_path / "ocr.zip", _ocr_files("1.0.0"))
    with pytest.raises(installer.ExtensionInstallError) as exc2:
        installer.install_extension("ocr", _local_payload(pkg), settings=settings)
    assert exc2.value.status_code in (400, 409)
    assert keep.read_text(encoding="utf-8") == "keep"


def test_uninstall_unknown_id_404(tmp_path):
    with pytest.raises(installer.ExtensionInstallError) as exc:
        installer.uninstall_extension("nope", settings=_settings(tmp_path))
    assert exc.value.status_code == 404


# ---------------------------------------------------------------------- external 模式 / supervisor 联动


def test_external_extension_installed_without_local_service(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _write_extension_manifest(
        tmp_path,
        "ocr",
        _ocr_manifest("3.0.0", kind="external", config={"url": "http://127.0.0.1:18090"}),
    )
    _write_extension_manifest(
        tmp_path,
        "knowledge_base",
        _kb_manifest("3.0.0", kind="external", config={"url": "http://127.0.0.1:19200"}),
    )
    monkeypatch.setattr(runtime_config, "_overrides", {"ocr_enabled": True, "knowledge_base_enabled": True})
    snap = capabilities_snapshot(settings, probe=False)
    by_id = {e["id"]: e for e in snap["extensions"]}
    assert by_id["ocr"]["installed"] is True
    assert by_id["ocr"]["kind"] == "external"
    assert by_id["ocr"]["version"] == "3.0.0"
    assert by_id["ocr"]["uninstallable"] is True
    assert by_id["knowledge_base"]["installed"] is True
    assert by_id["knowledge_base"]["kind"] == "external"

    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    sup = ExtensionSupervisor(settings, env=env, platform="win32", reconcile_interval_s=60)
    launched = []
    monkeypatch.setattr(sup, "_spawn_opensearch", lambda home: launched.append(("os", home)))
    monkeypatch.setattr(sup, "_spawn_ocr_worker", lambda url: launched.append(("ocr", url)))
    out_os = sup.ensure_opensearch(True)
    assert out_os["action"] == "external"
    assert launched == []
    assert sup.status_for("knowledge_base")["state"] == "external"

    settings_prewarm = _settings(tmp_path, paddle_ocr_prewarm_on_start=True)
    sup2 = ExtensionSupervisor(settings_prewarm, env=env, platform="win32", reconcile_interval_s=60)
    monkeypatch.setattr(sup2, "_spawn_ocr_worker", lambda url: launched.append(("ocr", url)))
    out_ocr = sup2.ensure_ocr_worker(True)
    assert out_ocr["action"] == "external"
    assert launched == []
    assert sup2.status_for("ocr")["state"] == "external"


def test_supervisor_extension_events_install_upgrade_uninstall(tmp_path, monkeypatch):
    settings = _settings(tmp_path, meta_dir=tmp_path / "meta")
    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    sup = ExtensionSupervisor(settings, env=env, platform="win32", reconcile_interval_s=60)
    sup._enabled = True
    sup._started = True
    calls = []
    monkeypatch.setattr(runtime_config, "_overrides", {"knowledge_base_enabled": True, "ocr_enabled": True})
    monkeypatch.setattr(
        sup,
        "ensure_opensearch",
        lambda enabled=None: calls.append(("ensure_os", enabled)) or {"action": "starting"},
    )
    monkeypatch.setattr(
        sup,
        "ensure_ocr_worker",
        lambda enabled=None: calls.append(("ensure_ocr", enabled)) or {"action": "lazy"},
    )
    monkeypatch.setattr(
        sup,
        "stop_ocr_worker",
        lambda reason="disabled": calls.append(("stop_ocr", reason)) or {"action": "stopped"},
    )
    monkeypatch.setattr(
        sup,
        "stop_opensearch",
        lambda reason="extension_uninstalled": calls.append(("stop_os", reason)) or {"action": "stopped"},
    )
    from app.rag import paddle_ocr

    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: None)

    out = sup.handle_extension_event("ocr", "install")
    assert out["ok"] is True and out["action"] == "lazy"
    assert calls == [("ensure_ocr", True)]

    calls.clear()
    out = sup.handle_extension_event("ocr", "uninstall")
    assert out["action"] == "uninstalled"
    assert ("stop_ocr", "extension_uninstalled") in calls
    assert sup.status_for("ocr")["state"] == "uninstalled"

    calls.clear()
    out = sup.handle_extension_event("knowledge_base", "uninstall")
    assert out["action"] == "uninstalled"
    assert ("stop_os", "extension_uninstalled") in calls

    # 升级 OCR：先停本进程拉起的 Worker，再按开关重新拉起
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: SimpleNamespace(pid=123))
    calls.clear()
    out = sup.handle_extension_event("ocr", "upgrade")
    assert out["event"] == "upgrade"
    assert calls == [("stop_ocr", "extension_upgraded"), ("ensure_ocr", True)]

    # 能力关闭时不拉起
    monkeypatch.setattr(runtime_config, "_overrides", {"knowledge_base_enabled": False, "ocr_enabled": False})
    calls.clear()
    out = sup.handle_extension_event("ocr", "install")
    assert out["action"] == "disabled" and calls == []


def test_uninstall_external_does_not_kill_external_service(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    _write_extension_manifest(
        tmp_path,
        "knowledge_base",
        _kb_manifest("1.0.0", kind="external", config={"url": "http://search.ext:9200"}),
    )
    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    sup = ExtensionSupervisor(settings, env=env, platform="win32", reconcile_interval_s=60)
    sup._enabled = True
    sup._started = True
    monkeypatch.setattr(runtime_config, "_overrides", {"knowledge_base_enabled": True, "ocr_enabled": True})
    monkeypatch.setattr(
        "app.extension_supervisor.subprocess.run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("外部服务不应被 taskkill")),
    )
    out = sup.handle_extension_event("knowledge_base", "uninstall")
    assert out["ok"] is True and out["action"] == "uninstalled"
    assert sup.status_for("knowledge_base")["state"] == "uninstalled"


def test_frozen_core_without_extension_reports_not_installed(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr("app.capabilities._ocr_worker_reachable", lambda *a, **k: False)
    monkeypatch.setattr("app.capabilities.importlib.util.find_spec", lambda name: None)
    snap = capabilities_snapshot(settings, probe=False)
    kb = next(e for e in snap["extensions"] if e["id"] == "knowledge_base")
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert kb["installed"] is False and kb["status"] == "not_installed"
    assert ocr["installed"] is False and ocr["status"] == "not_installed"


def test_spawn_ocr_worker_uses_manifest_paths_and_env(tmp_path, monkeypatch):
    from app.rag import paddle_ocr

    settings = _settings(tmp_path)
    ext_dir = tmp_path / "extensions" / "ocr"
    (ext_dir / "runtime").mkdir(parents=True)
    (ext_dir / "worker.py").write_text("# stub\n", encoding="utf-8")
    (ext_dir / "runtime" / "python").write_text("stub", encoding="utf-8")
    manifest = _ocr_manifest(
        "1.0.0",
        config={
            "ocr_worker_script": "worker.py",
            "ocr_worker_python": "runtime/python",
            "env": {"PADDLE_TEST_MANIFEST_FLAG": "1"},
        },
    )
    (ext_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(paddle_ocr, "ocr_worker_log_dir", lambda s=None: logs)
    monkeypatch.setattr(paddle_ocr, "_AUTO_TOKEN_IN_USE", False)
    monkeypatch.setattr(paddle_ocr, "_WORKER_PROC", None)
    monkeypatch.setattr(runtime_config, "_overrides", {})
    captured = {}

    class _FakePopen:
        pid = 2469

        def __init__(self, args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        def poll(self):
            return None

    monkeypatch.setattr(paddle_ocr.subprocess, "Popen", _FakePopen)
    proc = paddle_ocr.spawn_ocr_worker(settings)
    assert proc.pid == 2469
    assert Path(captured["args"][0]) == (ext_dir / "runtime" / "python").resolve()
    assert Path(captured["args"][2]) == (ext_dir / "worker.py").resolve()
    assert Path(captured["kwargs"]["cwd"]) == ext_dir.resolve()
    assert captured["kwargs"]["env"]["PADDLE_TEST_MANIFEST_FLAG"] == "1"
    paddle_ocr.clear_owned_ocr_worker()


# ---------------------------------------------------------------------- 3B API / 鉴权


def test_extension_api_endpoints_and_uninstall_switch(tmp_path, monkeypatch):
    from app.api import extensions as ext_api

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
    pkg = _write_zip(tmp_path / "ocr.zip", _ocr_files("1.0.0"))
    payload = ext_api.ExtensionInstallIn(source="local", path=str(pkg), sha256=_sha256(pkg))
    out = ext_api.install_extension("ocr", payload)
    assert out["ok"] is True
    assert out["extension"]["id"] == "ocr"
    assert out["extension"]["installed"] is True
    assert out["extension"]["version"] == "1.0.0"
    capabilities = {e["id"]: e for e in out["capabilities"]["extensions"]}
    assert capabilities["ocr"]["installed"] is True

    listed = ext_api.list_extensions()
    item = next(e for e in listed["extensions"] if e["id"] == "ocr")
    assert item["version"] == "1.0.0"
    assert item["job"]["state"] == "succeeded"

    status = ext_api.extension_status("ocr", probe=False)
    assert status["job"]["state"] == "succeeded"
    assert status["extension"]["installed"] is True

    # 未知扩展 id
    with pytest.raises(HTTPException) as exc:
        ext_api.extension_status("nope")
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc2:
        ext_api.install_extension("nope", None)
    assert exc2.value.status_code == 404

    # 卸载：当前启用 → 写回 ocr_enabled=False
    saved = {}
    monkeypatch.setattr(
        ext_api,
        "save_overrides",
        lambda db, updates, settings=None: saved.update(updates)
        or runtime_config._overrides.update(updates),
    )
    monkeypatch.setattr(
        runtime_config, "_overrides", {"ocr_enabled": True, "knowledge_base_enabled": True}
    )
    refreshed = []
    agent = SimpleNamespace(refresh=lambda: refreshed.append("agent"))
    service = SimpleNamespace(
        refresh=lambda: refreshed.append("rag"),
        refresh_chat_only=lambda: refreshed.append("chat"),
    )
    out2 = ext_api.uninstall_extension("ocr", db=object(), agent=agent, service=service)
    assert out2["ok"] is True and out2["action"] == "uninstalled"
    assert out2["disabled"] is True
    assert saved == {"ocr_enabled": False}
    assert runtime_config._overrides["ocr_enabled"] is False
    assert refreshed == ["agent", "chat"]
    caps2 = {e["id"]: e for e in out2["capabilities"]["extensions"]}
    assert caps2["ocr"]["installed"] is False


def test_extension_upload_endpoint(tmp_path, monkeypatch):
    from app.api import extensions as ext_api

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
    payload = _zip_bytes(_ocr_files("1.0.0"))
    sha = hashlib.sha256(payload).hexdigest()

    class _Upload:
        def __init__(self, data: bytes, name: str):
            self.file = io.BytesIO(data)
            self.filename = name

    out = ext_api.install_extension_upload("ocr", _Upload(payload, "ocr.zip"), sha)
    assert out["ok"] is True
    assert out["extension"]["installed"] is True

    # 升级上传
    payload2 = _zip_bytes(_ocr_files("1.1.0"))
    sha2 = hashlib.sha256(payload2).hexdigest()
    out2 = ext_api.upgrade_extension_upload("ocr", _Upload(payload2, "ocr.zip"), sha2)
    assert out2["ok"] is True and out2["version"] == "1.1.0"


def test_extensions_routes_protected_by_api_token(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import extensions as ext_api
    from app.api_auth import ApiTokenMiddleware

    settings = _settings(tmp_path)
    monkeypatch.setattr(ext_api, "get_settings", lambda: settings)
    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware, token="secret")
    app.include_router(ext_api.router, prefix="/api")
    client = TestClient(app)

    assert client.get("/api/extensions").status_code == 401
    assert (
        client.get("/api/extensions", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    ok = client.get("/api/extensions", headers={"Authorization": "Bearer secret"})
    assert ok.status_code == 200
    assert {e["id"] for e in ok.json()["extensions"]} == {"knowledge_base", "ocr"}

    # 管理接口同样受保护（401 而不是 404）
    assert (
        client.post("/api/extensions/ocr/install", json={"source": "catalog"}).status_code
        == 401
    )
    assert client.delete("/api/extensions/ocr").status_code == 401
    # 带正确令牌后走到业务逻辑（无 catalog → 404）
    authed = client.post(
        "/api/extensions/ocr/install",
        json={"source": "catalog"},
        headers={"X-Zhiwen-Token": "secret"},
    )
    assert authed.status_code == 404

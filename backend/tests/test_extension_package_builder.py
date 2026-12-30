"""扩展包构建脚本测试（阶段 3 后续补全，不依赖真实大包/网络）。

覆盖：知识库/OCR 归档与目录产物、manifest 生成与入口自检、默认排除 data/logs、
catalog 写入/合并/--catalog-url、catalog 目录安装闭环、OCR reference/bundle 模式、
错误输入拒绝、CLI --json 输出。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import extension_installer as installer
from app.capabilities import capabilities_snapshot
from app.extensions import load_catalog, read_manifest_state, resolve_ocr_worker_python, resolve_ocr_worker_script

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "dev"
    / "build_extension_package.py"
)


def _load_builder():
    spec = importlib.util.spec_from_file_location(
        "build_extension_package_testmod", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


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


def _make_fake_opensearch(root: Path) -> Path:
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "opensearch.bat").write_text("@echo off\n", encoding="utf-8")
    (root / "bin" / "opensearch").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "opensearch.yml").write_text(
        "cluster.name: zhiwen-test\n", encoding="utf-8"
    )
    (root / "config" / "secret.yml").write_text("skip: 1\n", encoding="utf-8")
    (root / "lib").mkdir()
    (root / "lib" / "opensearch-3.5.0.jar").write_bytes(b"jar-bytes")
    (root / "data" / "nodes").mkdir(parents=True)
    (root / "data" / "nodes" / "big.bin").write_bytes(b"x" * 128)
    (root / "logs").mkdir()
    (root / "logs" / "app.log").write_text("runtime log", encoding="utf-8")
    return root


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_build_kb_zip_catalog_and_install(tmp_path):
    builder = _load_builder()
    settings = _settings(tmp_path)
    src = _make_fake_opensearch(tmp_path / "opensearch-install")
    out = tmp_path / "dist"
    catalog = out / "catalog.json"

    result = builder.build_extension_package(
        "knowledge_base",
        source=str(src),
        version="1.2.0",
        out_dir=str(out),
        archive="zip",
        catalog_path=str(catalog),
        name="测试知识库",
        description="测试知识库扩展",
    )
    archive = Path(result["path"])
    assert archive.is_file() and archive.name == "knowledge_base-1.2.0.zip"
    assert result["catalog_entry"]["sha256"] == _sha256(archive)
    assert result["catalog_entry"]["path"] == "knowledge_base-1.2.0.zip"

    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "opensearch/bin/opensearch.bat" in names
        assert "opensearch/lib/opensearch-3.5.0.jar" in names
        # 默认排除运行数据与日志
        assert not any(name.startswith("opensearch/data/") for name in names)
        assert not any(name.startswith("opensearch/logs/") for name in names)
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["schema"] == 1
        assert manifest["id"] == "knowledge_base"
        assert manifest["version"] == "1.2.0"
        assert manifest["name"] == "测试知识库"
        assert manifest["config"]["opensearch_home"] == "opensearch"

    catalog_data = json.loads(catalog.read_text(encoding="utf-8"))
    assert len(catalog_data["extensions"]) == 1
    assert catalog_data["extensions"][0]["version"] == "1.2.0"

    entries = load_catalog(
        env={"ZHIWEN_EXTENSION_CATALOG": str(catalog)}, settings=settings
    )
    assert len(entries) == 1
    assert entries[0]["id"] == "knowledge_base"
    assert Path(entries[0]["path"]) == archive

    installed = installer.install_extension(
        "knowledge_base",
        {"source": "local", "path": str(archive), "sha256": result["sha256"]},
        settings=settings,
    )
    assert installed["ok"] is True and installed["version"] == "1.2.0"
    state = read_manifest_state("knowledge_base", settings=settings)
    assert state.valid and state.meta["source"] == "local"
    snap = capabilities_snapshot(settings, probe=False)
    kb = next(e for e in snap["extensions"] if e["id"] == "knowledge_base")
    assert kb["installed"] is True
    assert kb["version"] == "1.2.0"


def test_build_kb_directory_catalog_install_and_excludes(tmp_path, monkeypatch):
    builder = _load_builder()
    settings = _settings(tmp_path)
    src = _make_fake_opensearch(tmp_path / "opensearch-install")
    out = tmp_path / "dist"
    catalog = out / "catalog.json"

    result = builder.build_extension_package(
        "knowledge_base",
        source=str(src),
        version="1.3.0",
        out_dir=str(out),
        archive="none",
        catalog_path=str(catalog),
        excludes=["config/secret.yml"],
        include_data=True,
    )
    package_dir = Path(result["path"])
    assert package_dir.is_dir() and package_dir.name == "knowledge_base-1.3.0"
    assert (package_dir / "manifest.json").is_file()
    assert (package_dir / "opensearch" / "config" / "opensearch.yml").is_file()
    assert not (package_dir / "opensearch" / "config" / "secret.yml").exists()
    # include_data=True 时不排除 data/logs
    assert (package_dir / "opensearch" / "data" / "nodes" / "big.bin").is_file()
    assert (package_dir / "opensearch" / "logs" / "app.log").is_file()

    catalog_data = json.loads(catalog.read_text(encoding="utf-8"))
    entry = catalog_data["extensions"][0]
    assert entry["path"] == "knowledge_base-1.3.0"
    assert entry["sha256"] == installer.sha256_directory(package_dir)

    monkeypatch.setenv("ZHIWEN_EXTENSION_CATALOG", str(catalog))
    installed = installer.install_extension(
        "knowledge_base", {"source": "catalog"}, settings=settings
    )
    assert installed["ok"] is True and installed["version"] == "1.3.0"
    assert read_manifest_state("knowledge_base", settings=settings).valid
    snap = capabilities_snapshot(settings, probe=False)
    kb = next(e for e in snap["extensions"] if e["id"] == "knowledge_base")
    assert kb["installed"] is True and kb["version"] == "1.3.0"


def test_build_ocr_reference_tar_gz_and_install(tmp_path, monkeypatch):
    builder = _load_builder()
    settings = _settings(tmp_path)
    worker = tmp_path / "src_worker.py"
    worker.write_text("# fake worker\n", encoding="utf-8")
    fake_python = tmp_path / "python.exe"
    fake_python.write_bytes(b"fake-python")
    model_dir = tmp_path / "models-src"
    model_dir.mkdir()
    (model_dir / "model.bin").write_bytes(b"model")
    out = tmp_path / "dist"
    catalog = out / "catalog.json"

    result = builder.build_extension_package(
        "ocr",
        worker_script=str(worker),
        python=str(fake_python),
        python_mode="reference",
        env_items=["PADDLE_PDX_MODEL_SOURCE=modelscope", "CUSTOM_FLAG=a=b"],
        model_dir=str(model_dir),
        version="2.0.0",
        out_dir=str(out),
        archive="tar.gz",
        catalog_path=str(catalog),
        catalog_url="https://example.com/extensions/ocr-2.0.0.tar.gz",
    )
    archive = Path(result["path"])
    assert archive.is_file() and archive.name == "ocr-2.0.0.tar.gz"
    manifest = result["manifest"]
    assert manifest["config"]["ocr_worker_script"] == "paddle_ocr_worker.py"
    assert manifest["config"]["ocr_worker_python"] == str(fake_python.resolve())
    assert manifest["config"]["allow_external_paths"] is True
    assert manifest["config"]["env"] == {
        "PADDLE_PDX_MODEL_SOURCE": "modelscope",
        "CUSTOM_FLAG": "a=b",
    }
    assert manifest["config"]["model_dir"] == "models"
    with tarfile.open(archive, "r:gz") as tf:
        names = set(tf.getnames())
        assert "manifest.json" in names
        assert "paddle_ocr_worker.py" in names
        assert "models/model.bin" in names

    # --catalog-url 时条目写 url 而非 path
    catalog_data = json.loads(catalog.read_text(encoding="utf-8"))
    entry = catalog_data["extensions"][0]
    assert entry["url"] == "https://example.com/extensions/ocr-2.0.0.tar.gz"
    assert "path" not in entry
    entries = load_catalog(
        env={"ZHIWEN_EXTENSION_CATALOG": str(catalog)}, settings=settings
    )
    assert entries[0]["url"] == "https://example.com/extensions/ocr-2.0.0.tar.gz"

    installed = installer.install_extension(
        "ocr",
        {"source": "local", "path": str(archive), "sha256": result["sha256"]},
        settings=settings,
    )
    assert installed["ok"] is True and installed["version"] == "2.0.0"
    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    ext_dir = tmp_path / "extensions" / "ocr"
    assert resolve_ocr_worker_script(env, settings=settings) == (
        ext_dir / "paddle_ocr_worker.py"
    ).resolve()
    assert resolve_ocr_worker_python(env, settings=settings) == str(
        fake_python.resolve()
    )
    snap = capabilities_snapshot(settings, probe=False)
    ocr = next(e for e in snap["extensions"] if e["id"] == "ocr")
    assert ocr["installed"] is True and ocr["version"] == "2.0.0"


def test_build_ocr_bundle_python_directory_and_file(tmp_path):
    builder = _load_builder()
    settings = _settings(tmp_path)
    worker = tmp_path / "worker.py"
    worker.write_text("# worker\n", encoding="utf-8")
    py_dir = tmp_path / "standalone-python"
    (py_dir / "bin").mkdir(parents=True)
    (py_dir / "Scripts").mkdir()
    (py_dir / "python.exe").write_bytes(b"py")
    (py_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (py_dir / "Scripts" / "python.exe").write_bytes(b"py")
    (py_dir / "python3.dll").write_bytes(b"dll")

    out = tmp_path / "dist"
    result = builder.build_extension_package(
        "ocr",
        worker_script=str(worker),
        python=str(py_dir),
        python_mode="bundle",
        version="1.4.0",
        out_dir=str(out),
        archive="zip",
    )
    expected_rel = (
        "runtime/python/Scripts/python.exe"
        if os.name == "nt"
        else "runtime/python/bin/python"
    )
    assert result["manifest"]["config"]["ocr_worker_python"] == expected_rel
    installed = installer.install_extension(
        "ocr",
        {"source": "local", "path": result["path"], "sha256": result["sha256"]},
        settings=settings,
    )
    assert installed["ok"] is True
    ext_dir = tmp_path / "extensions" / "ocr"
    env = {"ZHIWEN_EXTENSIONS_DIR": str(tmp_path / "extensions")}
    assert resolve_ocr_worker_python(env, settings=settings) == str(
        (ext_dir / expected_rel).resolve()
    )
    assert (ext_dir / expected_rel).is_file()
    assert (ext_dir / "runtime" / "python" / "python3.dll").is_file()

    # bundle 单个解释器文件
    single_py = tmp_path / "portable-python.exe"
    single_py.write_bytes(b"py")
    out2 = tmp_path / "dist2"
    result2 = builder.build_extension_package(
        "ocr",
        worker_script=str(worker),
        python=str(single_py),
        python_mode="bundle",
        version="1.4.1",
        out_dir=str(out2),
        archive="none",
    )
    assert result2["manifest"]["config"]["ocr_worker_python"] == (
        "runtime/portable-python.exe"
    )
    assert (Path(result2["path"]) / "runtime" / "portable-python.exe").is_file()


def test_build_catalog_merge_and_overwrite_rules(tmp_path):
    builder = _load_builder()
    src = _make_fake_opensearch(tmp_path / "opensearch-install")
    worker = tmp_path / "worker.py"
    worker.write_text("# worker\n", encoding="utf-8")
    out = tmp_path / "dist"
    catalog = out / "catalog.json"

    kb = builder.build_extension_package(
        "knowledge_base",
        source=str(src),
        version="1.0.0",
        out_dir=str(out),
        archive="none",
        catalog_path=str(catalog),
    )
    OCR = builder.build_extension_package(
        "ocr",
        worker_script=str(worker),
        version="1.0.0",
        out_dir=str(out),
        archive="none",
        catalog_path=str(catalog),
    )
    entries = json.loads(catalog.read_text(encoding="utf-8"))["extensions"]
    assert {(e["id"], e["version"]) for e in entries} == {
        ("knowledge_base", "1.0.0"),
        ("ocr", "1.0.0"),
    }
    # 同 id+version 重新构建替换条目而不是重复追加
    builder.build_extension_package(
        "knowledge_base",
        source=str(src),
        version="1.0.0",
        out_dir=str(out),
        archive="none",
        force=True,
        catalog_path=str(catalog),
        description="更新后的说明",
    )
    entries = json.loads(catalog.read_text(encoding="utf-8"))["extensions"]
    assert len(entries) == 2
    kb_entry = next(e for e in entries if e["id"] == "knowledge_base")
    assert kb_entry["description"] == "更新后的说明"
    assert kb["path"] != OCR["path"]

    # 默认不覆盖已存在产物
    with pytest.raises(builder.PackageBuildError) as exc:
        builder.build_extension_package(
            "knowledge_base",
            source=str(src),
            version="1.0.0",
            out_dir=str(out),
            archive="none",
        )
    assert "已存在" in str(exc.value)


def test_build_rejects_bad_inputs(tmp_path):
    builder = _load_builder()
    src = _make_fake_opensearch(tmp_path / "opensearch-install")
    worker = tmp_path / "worker.py"
    worker.write_text("# worker\n", encoding="utf-8")
    out = tmp_path / "dist"

    with pytest.raises(builder.PackageBuildError):
        builder.build_extension_package("nope", out_dir=str(out))
    with pytest.raises(builder.PackageBuildError) as exc:
        builder.build_extension_package(
            "knowledge_base", source=str(src), version="v1", out_dir=str(out)
        )
    assert "version" in str(exc.value)
    with pytest.raises(builder.PackageBuildError):
        builder.build_extension_package(
            "knowledge_base", source=str(tmp_path / "missing"), out_dir=str(out)
        )
    missing_launcher = tmp_path / "os-no-bin"
    missing_launcher.mkdir()
    with pytest.raises(builder.PackageBuildError) as exc:
        builder.build_extension_package(
            "knowledge_base", source=str(missing_launcher), out_dir=str(out)
        )
    assert "启动脚本" in str(exc.value)
    with pytest.raises(builder.PackageBuildError):
        builder.build_extension_package("ocr", out_dir=str(out))
    with pytest.raises(builder.PackageBuildError):
        builder.build_extension_package(
            "ocr", worker_script=str(tmp_path / "missing.py"), out_dir=str(out)
        )
    with pytest.raises(builder.PackageBuildError) as exc:
        builder.build_extension_package(
            "ocr",
            worker_script=str(worker),
            env_items=["NOT_A_PAIR"],
            out_dir=str(out),
        )
    assert "KEY=VALUE" in str(exc.value)
    bad_py_dir = tmp_path / "not-python"
    bad_py_dir.mkdir()
    with pytest.raises(builder.PackageBuildError) as exc:
        builder.build_extension_package(
            "ocr",
            worker_script=str(worker),
            python=str(bad_py_dir),
            python_mode="bundle",
            out_dir=str(out),
        )
    assert "Python" in str(exc.value)
    with pytest.raises(builder.PackageBuildError):
        builder.build_extension_package(
            "ocr",
            worker_script=str(worker),
            python=str(tmp_path / "missing-python"),
            out_dir=str(out),
        )


def test_build_cli_json_output(tmp_path, capsys):
    builder = _load_builder()
    src = _make_fake_opensearch(tmp_path / "opensearch-install")
    out = tmp_path / "dist"
    catalog = out / "catalog.json"
    code = builder.main(
        [
            "knowledge_base",
            "--source",
            str(src),
            "--version",
            "1.5.0",
            "--out",
            str(out),
            "--archive",
            "none",
            "--catalog",
            str(catalog),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["version"] == "1.5.0"
    assert Path(payload["path"]).is_dir()
    assert payload["catalog"] == str(catalog.resolve())

    bad_code = builder.main(["knowledge_base", "--source", str(tmp_path / "missing")])
    assert bad_code == 2
    assert "失败" in capsys.readouterr().err

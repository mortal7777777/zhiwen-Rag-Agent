"""download_models.py：校验、HF 缓存布局、双源文件列表解析（离线）。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "download_models", ROOT / "scripts" / "download_models.py"
)
assert _spec and _spec.loader
dm = importlib.util.module_from_spec(_spec)
sys.modules["download_models"] = dm  # dataclasses 需要模块已注册
_spec.loader.exec_module(dm)


def test_verify_size_and_sha256(tmp_path):
    target = tmp_path / "weights.bin"
    target.write_bytes(b"hello")
    sha = hashlib.sha256(b"hello").hexdigest()

    ok, _ = dm.verify_file(target, dm.FileMeta("weights.bin", 5, sha256=sha), deep=True)
    assert ok

    ok, reason = dm.verify_file(target, dm.FileMeta("weights.bin", 6, sha256=sha), deep=True)
    assert not ok and "大小" in reason

    ok, reason = dm.verify_file(
        target, dm.FileMeta("weights.bin", 5, sha256="0" * 64), deep=True
    )
    assert not ok and "sha256" in reason


def test_verify_git_blob_sha1(tmp_path):
    target = tmp_path / "config.json"
    target.write_bytes(b"hello")
    blob = hashlib.sha1(b"blob 5\0hello").hexdigest()

    ok, _ = dm.verify_file(
        target, dm.FileMeta("config.json", 5, blob_sha1=blob), deep=True
    )
    assert ok


def test_write_hf_cache_layout(tmp_path):
    meta = dm.RepoMeta(
        revision="abc123",
        source="modelscope",
        endpoint="https://modelscope.cn",
        files=[dm.FileMeta("config.json", 2, blob_sha1="f" * 40)],
    )
    dm._write_cache_refs(tmp_path, meta)

    assert (tmp_path / "refs" / "main").read_text(encoding="utf-8").strip() == "abc123"
    tree = json.loads(
        (tmp_path / "trees" / "abc123.json").read_text(encoding="utf-8")
    )
    assert tree["format_version"] == 1
    assert tree["files"]["config.json"]["size"] == 2


def test_modelscope_listing_recurses_into_trees(monkeypatch):
    def fake_json(url, timeout):
        if "Root=1_Pooling" in url:
            return {
                "Data": {
                    "Files": [
                        {
                            "Path": "1_Pooling/config.json",
                            "Type": "blob",
                            "Size": 190,
                            "Sha256": "AB" * 32,
                        }
                    ]
                }
            }
        return {
            "Data": {
                "Revision": "master",
                "Files": [
                    {"Path": "1_Pooling", "Type": "tree"},
                    {
                        "Path": "config.json",
                        "Type": "blob",
                        "Size": 10,
                        "Sha256": "CD" * 32,
                    },
                ],
            }
        }

    monkeypatch.setattr(dm, "_http_json", fake_json)
    meta = dm.list_modelscope("https://modelscope.cn", "BAAI/x", 5)
    assert {f.path for f in meta.files} == {"config.json", "1_Pooling/config.json"}
    by_path = {f.path: f for f in meta.files}
    assert by_path["1_Pooling/config.json"].sha256.startswith("ab")
    assert meta.revision == "master"


def test_huggingface_listing_parses_lfs(monkeypatch):
    def fake_json(url, timeout):
        if "/tree/main" in url:
            return [
                {"type": "file", "path": "config.json", "size": 10, "oid": "a" * 40},
                {
                    "type": "file",
                    "path": "model.safetensors",
                    "size": 100,
                    "oid": "c" * 40,
                    "lfs": {"oid": "b" * 64, "size": 100},
                },
            ]
        return {"sha": "deadbeef"}

    monkeypatch.setattr(dm, "_http_json", fake_json)
    meta = dm.list_huggingface("https://huggingface.co", "BAAI/x", 5)
    by_path = {f.path: f for f in meta.files}
    assert meta.revision == "deadbeef"
    assert by_path["config.json"].blob_sha1 == "a" * 40
    assert by_path["model.safetensors"].sha256 == "b" * 64
    assert by_path["model.safetensors"].blob_sha1 is None

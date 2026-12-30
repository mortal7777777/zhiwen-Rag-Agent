"""pytest 公共配置：把 backend 根目录加入导入路径。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest


TEST_API_TOKEN = "pytest-api-token"


@pytest.fixture(autouse=True)
def _legacy_full_capabilities(monkeypatch):
    """测试默认按完整安装跑（知识库 / OCR 启用）；禁用场景在用例内显式覆盖。"""
    from app import runtime_config

    overrides = dict(getattr(runtime_config, "_overrides", {}) or {})
    overrides.setdefault("knowledge_base_enabled", True)
    overrides.setdefault("ocr_enabled", True)
    monkeypatch.setattr(runtime_config, "_overrides", overrides)


@pytest.fixture(autouse=True)
def _api_token_test_env(monkeypatch):
    """C3：全局 API Token 默认开启后，既有 API 测试统一带测试令牌。

    - 设 ZHIWEN_API_TOKEN=TEST_API_TOKEN，避免启动时在真实 data_dir 生成 .api_token；
    - 给 starlette TestClient 注入默认 Authorization 头（新鉴权测试可显式传
      headers={"Authorization": ""} 覆盖成无令牌来验证 401）。
    """
    monkeypatch.setenv("ZHIWEN_API_TOKEN", TEST_API_TOKEN)
    from app import api_auth

    api_auth.reset_api_token_state()

    from starlette.testclient import TestClient

    orig_init = TestClient.__init__

    def _patched_init(self, *args, **kwargs):
        headers = dict(kwargs.get("headers") or {})
        headers.setdefault("Authorization", f"Bearer {TEST_API_TOKEN}")
        kwargs["headers"] = headers
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", _patched_init)
    yield
    api_auth.reset_api_token_state()


@pytest.fixture(autouse=True)
def _disable_extension_supervisor(monkeypatch):
    """单测默认关闭后端扩展服务编排，避免触发真实 OpenSearch / OCR 进程。"""
    monkeypatch.setenv("ZHIWEN_SUPERVISE_EXTENSIONS", "0")


@pytest.fixture(autouse=True)
def _isolated_extensions_env(monkeypatch, tmp_path):
    """单测默认隔离扩展目录与扩展目录（catalog），避免读取开发机真实安装。"""
    monkeypatch.setenv("ZHIWEN_EXTENSIONS_DIR", str(tmp_path / "extensions"))
    monkeypatch.delenv("ZHIWEN_EXTENSION_CATALOG", raising=False)
    monkeypatch.delenv("ZHIWEN_OPENSEARCH_HOME", raising=False)
    monkeypatch.delenv("OCR_WORKER_PYTHON", raising=False)
    monkeypatch.delenv("OCR_WORKER_SCRIPT", raising=False)
    monkeypatch.delenv("ZHIWEN_EXTENSION_MAX_DOWNLOAD_BYTES", raising=False)
    monkeypatch.delenv("ZHIWEN_EXTENSION_MAX_UNCOMPRESSED_BYTES", raising=False)
    monkeypatch.delenv("ZHIWEN_EXTENSION_MAX_ENTRIES", raising=False)

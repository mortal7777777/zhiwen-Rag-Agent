"""embedding / reranker 模型条目 -> 客户端实例（多模型切换的构造层）。

条目形态见 runtime_config.embedding_model_entries / reranker_model_entries：
{id, name, provider(local|api), model_dir, base_url, api_key, model}。
本地目录相对路径按 local_models 根解析（resolve_*_model_dir）。
"""

from __future__ import annotations

import importlib.util
import logging

from ..config import Settings
from ..extensions import resolve_local_model_runtime
from ..runtime_config import (
    effective,
    resolve_embedding_model_dir,
    resolve_reranker_model_dir,
)
from .embeddings import APIBGEEmbeddings, LocalBGEEmbeddings, RuntimeBGEEmbeddings
from .reranker import APIReranker, LocalReranker, RuntimeReranker

logger = logging.getLogger(__name__)


def _inprocess_st_available() -> bool:
    try:
        return importlib.util.find_spec("sentence_transformers") is not None
    except Exception:  # noqa: BLE001
        return False


def _local_runtime_timeout() -> float:
    import os

    raw = str(os.environ.get("LOCAL_MODEL_RUNTIME_TIMEOUT_S", "") or "").strip()
    try:
        value = float(raw)
        return value if value > 0 else 300.0
    except ValueError:
        return 300.0


def _local_runtime_for(settings: Settings) -> dict | None:
    """何时走本地模型运行时 HTTP Worker：
    - 显式 LOCAL_MODEL_RUNTIME_URL：总是走运行时（运维/测试指定）；
    - 扩展 manifest 声明了运行时（脚本+解释器存在）且当前进程没有
      sentence-transformers（冻结核心/lite），或 ZHIWEN_LOCAL_MODEL_RUNTIME_FORCE=1。
    开发环境有 torch 时继续走进程内本地模型（保留 GPU/fp16 行为）。
    """
    try:
        info = resolve_local_model_runtime(settings)
    except Exception:  # noqa: BLE001
        return None
    if info.get("explicit_url"):
        return info
    if info.get("declared"):
        if info.get("force") or not _inprocess_st_available():
            return info
    return None


def _api_key(entry: dict, settings: Settings, legacy_key: str) -> str:
    """条目明文 Key；隐式 legacy 条目（表单回传的是脱敏值）回退旧键。

    "****" 开头的值只可能是脱敏展示串，绝不能当明文发给供应商。
    """
    key = str(entry.get("api_key") or "").strip()
    if (not key or key.startswith("****")) and str(entry.get("id")) == "legacy":
        key = str(effective(settings, legacy_key) or "").strip()
    return "" if key.startswith("****") else key


def build_embeddings(entry: dict, settings: Settings):
    """按模型条目构造嵌入客户端（API 优先，否则本地 BGE）。"""
    provider = str(entry.get("provider") or "local")
    base_url = str(entry.get("base_url") or "").strip()
    if provider == "api" and base_url:
        logger.info(
            "Embedding 使用 API：%s（模型 %s）",
            base_url,
            entry.get("model") or "供应商默认",
        )
        return APIBGEEmbeddings(
            base_url=base_url,
            api_key=_api_key(entry, settings, "embedding_api_key"),
            model=str(entry.get("model") or "").strip(),
        )
    model_dir = resolve_embedding_model_dir(settings, entry)
    runtime = _local_runtime_for(settings)
    if runtime:
        logger.info("Embedding 使用本地模型运行时：%s", runtime["url"])
        return RuntimeBGEEmbeddings(runtime["url"], timeout=_local_runtime_timeout())
    embeddings = LocalBGEEmbeddings(
        model_dir, use_fp16=settings.embedding_fp16
    )
    # 不访问 embeddings.dimension：那会同步加载模型，破坏启动期分阶段懒加载
    logger.info("本地 Embedding 模型就绪：%s（%s，首次使用时加载）", model_dir.name, embeddings.device)
    return embeddings


def build_reranker(entry: dict, settings: Settings):
    """按模型条目构造重排客户端（API 优先，否则本地 BGE）。"""
    provider = str(entry.get("provider") or "local")
    base_url = str(entry.get("base_url") or "").strip()
    if provider == "api" and base_url:
        logger.info(
            "Reranker 使用 API：%s（模型 %s）",
            base_url,
            entry.get("model") or "供应商默认",
        )
        return APIReranker(
            base_url=base_url,
            api_key=_api_key(entry, settings, "reranker_api_key"),
            model=str(entry.get("model") or "").strip(),
        )
    runtime = _local_runtime_for(settings)
    if runtime:
        logger.info("Reranker 使用本地模型运行时：%s", runtime["url"])
        return RuntimeReranker(runtime["url"], timeout=_local_runtime_timeout())
    return LocalReranker(resolve_reranker_model_dir(settings, entry))

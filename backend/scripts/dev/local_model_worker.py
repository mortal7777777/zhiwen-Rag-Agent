"""本地 BGE 嵌入 / 重排运行时 Worker（独立 Python 进程，按需懒加载模型）。

供冻结核心（不含 torch/sentence-transformers）或本地归档扩展使用：
- 由 extension_supervisor 按知识库扩展 manifest 中的 ``local_model_runtime_*``
  配置拉起，监听本机端口（默认 127.0.0.1:8091）；
- 也可以由用户/开发者在装有 sentence-transformers 的 Python 环境手动运行；
- 只导入自身依赖（fastapi/uvicorn/sentence-transformers/torch），不依赖后端 app.*。

接口：
  GET  /health               -> {status:"ok", model_ready:true, embedding_loaded, reranker_loaded, ...}
  POST /embed_query          -> {embedding:[...]}（带 BGE 查询前缀 + 归一化）
  POST /embed_queries        -> {embeddings:[[...]]}（批量查询，带前缀）
  POST /embed_documents      -> {embeddings:[[...]]}（批量文档，不带前缀）
  POST /rerank               -> {results:[{index, relevance_score}]}
"""

from __future__ import annotations

import argparse
import logging
import os
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

logger = logging.getLogger("zhiwen.local_model_worker")

QUERY_PREFIX = "为这个句子生成表示以用于检索相关文档："
DEFAULT_PORT = 8091

app = FastAPI(title="Zhiwen Local Model Runtime", version="1.0.0")

_lock = threading.RLock()
_embed_lock = threading.Lock()
_rerank_lock = threading.Lock()
_state: dict = {
    "embedding_model_dir": "",
    "reranker_cache_dir": "",
    "device": "cpu",
    "embedding_model": None,
    "reranker_model": None,
    "embedding_loaded_at": None,
    "reranker_loaded_at": None,
    "embedding_error": "",
    "reranker_error": "",
}


def configure(
    *,
    embedding_model_dir: str = "",
    reranker_cache_dir: str = "",
    device: str = "",
) -> None:
    with _lock:
        _state["embedding_model_dir"] = str(embedding_model_dir or "").strip()
        _state["reranker_cache_dir"] = str(reranker_cache_dir or "").strip()
        if device:
            _state["device"] = device


def _detect_device() -> str:
    device = str(os.environ.get("LOCAL_MODEL_WORKER_DEVICE", "") or "").strip().lower()
    if device in ("cpu", "cuda"):
        return device
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:  # noqa: BLE001
        return "cpu"


def _resolve_snapshot_dir(cache_dir: Path) -> Path:
    cache_dir = Path(cache_dir)
    refs_main = cache_dir / "refs" / "main"
    if refs_main.exists():
        snapshot = refs_main.read_text(encoding="utf-8").strip()
        model_dir = cache_dir / "snapshots" / snapshot
        if model_dir.exists():
            return model_dir
    snapshots = sorted((cache_dir / "snapshots").glob("*"))
    if snapshots:
        return snapshots[0]
    raise FileNotFoundError(f"本地重排序模型不存在：{cache_dir}")


def _get_embedder():
    with _lock:
        model = _state["embedding_model"]
        if model is not None:
            return model
        raw_dir = str(_state["embedding_model_dir"] or "").strip()
        if not raw_dir:
            raise RuntimeError("未配置本地嵌入模型目录（embedding_model_dir）")
        model_dir = Path(raw_dir)
        if not model_dir.exists():
            raise RuntimeError(f"本地嵌入模型目录不存在：{model_dir}")
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError(
                "本地模型运行时的 Python 未安装 torch / sentence-transformers"
            ) from exc
        device = str(_state.get("device") or "cpu")
        logger.info("加载本地嵌入模型：%s（device=%s）", model_dir, device)
        try:
            model = SentenceTransformer(str(model_dir), device=device)
        except Exception as exc:  # noqa: BLE001
            # CUDA 不可用/损坏时退回 CPU（CPU-only torch 环境也会落到这里）
            if str(device).startswith("cuda"):
                logger.warning("嵌入式 CUDA 加载失败，回退 CPU：%s", exc)
                device = "cpu"
                try:
                    import torch

                    torch.cuda.empty_cache()
                except Exception:
                    pass
                _state["device"] = "cpu"
                model = SentenceTransformer(str(model_dir), device="cpu")
            else:
                raise
        _state["embedding_model"] = model
        _state["embedding_loaded_at"] = time.time()
        _state["embedding_error"] = ""
        return model


def _get_reranker():
    with _lock:
        model = _state["reranker_model"]
        if model is not None:
            return model
        raw_dir = str(_state["reranker_cache_dir"] or "").strip()
        if not raw_dir:
            raise RuntimeError("未配置本地重排模型缓存目录（reranker_cache_dir）")
        cache_dir = Path(raw_dir)
        if not cache_dir.exists():
            raise RuntimeError(f"本地重排模型缓存目录不存在：{cache_dir}")
        try:
            from sentence_transformers import CrossEncoder
        except ImportError as exc:
            raise RuntimeError(
                "本地模型运行时的 Python 未安装 torch / sentence-transformers"
            ) from exc
        device = str(_state.get("device") or "cpu")
        model_dir = _resolve_snapshot_dir(cache_dir)
        logger.info("加载本地重排模型：%s（device=%s）", model_dir, device)
        try:
            model = CrossEncoder(str(model_dir), device=device)
        except Exception as exc:  # noqa: BLE001
            if str(device).startswith("cuda"):
                logger.warning("重排模型 CUDA 加载失败，回退 CPU：%s", exc)
                device = "cpu"
                try:
                    import torch

                    torch.cuda.empty_cache()
                except Exception:
                    pass
                _state["device"] = "cpu"
                model = CrossEncoder(str(model_dir), device="cpu")
            else:
                raise
        _state["reranker_model"] = model
        _state["reranker_loaded_at"] = time.time()
        _state["reranker_error"] = ""
        return model


def _encode(texts: list[str], *, batch_size: int, prefix: str = "") -> list[list[float]]:
    if not texts:
        return []
    cleaned = [prefix + (str(text or "").strip() or " ") for text in texts]
    try:
        model = _get_embedder()
        with _embed_lock:
            vectors = model.encode(
                cleaned,
                normalize_embeddings=True,
                batch_size=max(1, int(batch_size or 32)),
                show_progress_bar=False,
                convert_to_numpy=True,
            )
        return vectors.tolist()
    except Exception as exc:  # noqa: BLE001
        _state["embedding_error"] = str(exc)[:300]
        raise HTTPException(status_code=503, detail=f"本地嵌入失败：{str(exc)[:300]}") from exc


class EmbedQueryIn(BaseModel):
    text: str = ""


class EmbedBatchIn(BaseModel):
    texts: list[str] = Field(default_factory=list)
    batch_size: int = 32


class RerankIn(BaseModel):
    query: str = ""
    documents: list[str] = Field(default_factory=list)
    top_k: int = 8


@app.get("/health")
def health() -> dict:
    with _lock:
        return {
            "status": "ok",
            "model_ready": True,
            "worker": "local-models",
            "device": str(_state.get("device") or "cpu"),
            "embedding_model_dir": _state.get("embedding_model_dir") or "",
            "reranker_cache_dir": _state.get("reranker_cache_dir") or "",
            "embedding_loaded": _state.get("embedding_model") is not None,
            "reranker_loaded": _state.get("reranker_model") is not None,
            "embedding_error": _state.get("embedding_error") or "",
            "reranker_error": _state.get("reranker_error") or "",
        }


@app.post("/embed_query")
def embed_query(payload: EmbedQueryIn) -> dict:
    vectors = _encode([payload.text], batch_size=1, prefix=QUERY_PREFIX)
    return {"embedding": vectors[0] if vectors else []}


@app.post("/embed_queries")
def embed_queries(payload: EmbedBatchIn) -> dict:
    vectors = _encode(
        payload.texts, batch_size=payload.batch_size, prefix=QUERY_PREFIX
    )
    return {"embeddings": vectors}


@app.post("/embed_documents")
def embed_documents(payload: EmbedBatchIn) -> dict:
    vectors = _encode(payload.texts, batch_size=payload.batch_size)
    return {"embeddings": vectors}


@app.post("/rerank")
def rerank(payload: RerankIn) -> dict:
    documents = [str(item or "") for item in payload.documents]
    if not documents:
        return {"results": []}
    try:
        model = _get_reranker()
        pairs = [(payload.query, doc) for doc in documents]
        with _rerank_lock:
            scores = model.predict(
                pairs, batch_size=8, show_progress_bar=False
            )
    except Exception as exc:  # noqa: BLE001
        _state["reranker_error"] = str(exc)[:300]
        raise HTTPException(status_code=503, detail=f"本地重排失败：{str(exc)[:300]}") from exc
    scored = sorted(
        ((index, float(score)) for index, score in enumerate(scores)),
        key=lambda item: item[1],
        reverse=True,
    )
    top_k = max(1, int(payload.top_k or 8))
    return {
        "results": [
            {"index": index, "relevance_score": round(score, 6)}
            for index, score in scored[:top_k]
        ]
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知问本地 BGE 模型运行时 Worker")
    parser.add_argument(
        "--host", default=os.environ.get("LOCAL_MODEL_WORKER_HOST", "127.0.0.1")
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("LOCAL_MODEL_WORKER_PORT", DEFAULT_PORT) or DEFAULT_PORT),
    )
    parser.add_argument(
        "--embedding-model-dir",
        default=os.environ.get("LOCAL_MODEL_WORKER_EMBEDDING_DIR", ""),
    )
    parser.add_argument(
        "--reranker-cache-dir",
        default=os.environ.get("LOCAL_MODEL_WORKER_RERANKER_DIR", ""),
    )
    parser.add_argument(
        "--device", default=os.environ.get("LOCAL_MODEL_WORKER_DEVICE", "")
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    configure(
        embedding_model_dir=args.embedding_model_dir,
        reranker_cache_dir=args.reranker_cache_dir,
        device=args.device or _detect_device(),
    )
    import uvicorn

    uvicorn.run(app, host=args.host, port=int(args.port), log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

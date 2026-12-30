"""本地 BGE Reranker 封装（CrossEncoder），模型懒加载且只加载一次。

torch / sentence_transformers 仅在本地模型真正使用时才导入：
lite 模式（纯 API 重排）不安装这两个包也能运行。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from langchain_core.documents import Document

from .utils import detect_device, is_cuda_error

if TYPE_CHECKING:
    from sentence_transformers import CrossEncoder

logger = logging.getLogger(__name__)

# CUDA 失败后冷却时间（秒）：冷却期内直接走 CPU，冷却后自动探测 GPU 是否恢复
CUDA_RETRY_AFTER = 300.0


def resolve_snapshot_dir(cache_dir: Path) -> Path:
    """从 HuggingFace 缓存目录结构解析真正的模型快照目录。

    models--BAAI--bge-reranker-v2-m3/
      ├── refs/main            -> commit 哈希
      └── snapshots/<commit>/config.json
    """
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


class LocalReranker:
    """对候选文本做逐对打分精排（cross-encoder）。"""

    def __init__(self, cache_dir: Path, device: str | None = None):
        self.cache_dir = Path(cache_dir)
        self.device = device or detect_device()
        self._model: CrossEncoder | None = None
        self._cuda_failed_at: float | None = None

    def _ensure_model(self) -> CrossEncoder:
        if self._model is None:
            try:
                from sentence_transformers import CrossEncoder
            except ImportError as exc:
                raise RuntimeError(
                    "本地 Reranker 不可用（lite 镜像未安装 torch/sentence-transformers）。"
                    "请配置 RERANKER_API_BASE_URL / RERANKER_API_KEY 使用 API 重排，"
                    "或改用 full 模式（docker-compose.full.yml）。"
                ) from exc

            self._maybe_retry_cuda()
            model_dir = resolve_snapshot_dir(self.cache_dir)
            self._model = CrossEncoder(str(model_dir), device=self.device)
        return self._model

    def _maybe_retry_cuda(self) -> None:
        """冷却期后探测 CUDA 是否恢复；恢复则切回 GPU 并重建模型。"""
        if self._cuda_failed_at is None or self.device.startswith("cuda"):
            return
        if time.time() - self._cuda_failed_at < CUDA_RETRY_AFTER:
            return
        try:
            import torch

            if not torch.cuda.is_available():
                return
            probe = torch.zeros(1, device="cuda")
            _ = (probe @ probe).item()
            self.device = "cuda"
            self._model = None
            self._cuda_failed_at = None
            logger.info("Reranker：CUDA 恢复探测成功，已切回 GPU")
        except Exception:
            self._cuda_failed_at = time.time()

    def _fallback_to_cpu(self, exc: Exception) -> None:
        """CUDA 出错后降级：释放 GPU 模型，切到 CPU，后续请求直接走 CPU。"""
        old_device = self.device
        self.device = "cpu"
        if self._model is not None:
            try:
                import torch

                del self._model
                torch.cuda.empty_cache()
            except Exception:
                pass
        self._model = None
        self._cuda_failed_at = time.time()
        logger.error(
            "Reranker CUDA 推理失败，已自动降级到 CPU（%s 秒后自动探测恢复）：%s",
            CUDA_RETRY_AFTER,
            exc,
        )

    def rerank(
        self,
        query: str,
        documents: list[Document],
        top_k: int = 4,
    ) -> list[Document]:
        """把 query 与每个候选逐对打分，按分数降序保留前 top_k 条。"""
        if not documents:
            return []
        try:
            model = self._ensure_model()
            pairs = [(query, doc.page_content) for doc in documents]
            scores = model.predict(pairs, batch_size=8, show_progress_bar=False)
            ranked = sorted(zip(documents, scores), key=lambda x: x[1], reverse=True)
            result: list[Document] = []
            for doc, score in ranked[:top_k]:
                doc.metadata["rerank_score"] = round(float(score), 4)
                result.append(doc)
            return result
        except Exception as exc:
            if self.device.startswith("cuda") and is_cuda_error(exc):
                self._fallback_to_cpu(exc)
                return self.rerank(query, documents, top_k=top_k)
            raise


class APIReranker:
    """API 重排序（/v1/rerank），接口与 LocalReranker 一致。

    兼容通用 rerank 格式（硅基流动 / Jina / Cohere 等）：
    请求 {model, query, documents: [str], top_n}，响应
    {results: [{index, relevance_score}]}。本地无 GPU 时替代本地 BGE reranker。
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str = "",
        timeout: float = 60.0,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout

    @property
    def device(self) -> str:
        return "api"

    def rerank(
        self,
        query: str,
        documents: list[Document],
        top_k: int = 4,
    ) -> list[Document]:
        """把 query 与每个候选交给 API 打分，按分数降序保留前 top_k 条。"""
        if not documents:
            return []
        # 代理回退直连：远端 rerank API 不因系统代理未启动而 10061
        from ..network import make_httpx_client

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {
            "query": query,
            "documents": [doc.page_content for doc in documents],
            "top_n": max(1, top_k),
        }
        if self.model:
            body["model"] = self.model
        resp = make_httpx_client(timeout=self.timeout).post(
            f"{self.base_url}/rerank",
            json=body,
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results") or []
        # index -> relevance_score
        scores: dict[int, float] = {}
        for item in results:
            try:
                scores[int(item.get("index", -1))] = float(
                    item.get("relevance_score", 0.0)
                )
            except (TypeError, ValueError):
                continue
        ranked = sorted(
            ((i, doc) for i, doc in enumerate(documents) if i in scores),
            key=lambda x: scores[x[0]],
            reverse=True,
        )
        out: list[Document] = []
        for i, doc in ranked[:top_k]:
            doc.metadata["rerank_score"] = round(scores[i], 4)
            out.append(doc)
        # API 可能对部分候选未打分：未打分的按原顺序附在末尾（保持返回数稳定）
        if len(out) < top_k:
            seen = {id(d) for _, d in ranked[:top_k]}
            for doc in documents:
                if len(out) >= top_k:
                    break
                if id(doc) in seen:
                    continue
                seen.add(id(doc))
                out.append(doc)
        return out


class RuntimeReranker:
    """通过本地模型运行时 HTTP Worker 调用 BGE 重排（冻结核心无 torch 时使用）。"""

    def __init__(self, base_url: str, timeout: float = 300.0):
        self.base_url = str(base_url or "").rstrip("/")
        self.timeout = float(timeout or 300.0)

    @property
    def device(self) -> str:
        return "local-runtime"

    def _kick_runtime(self) -> None:
        try:
            from ..extension_supervisor import get_supervisor_if_started

            sup = get_supervisor_if_started()
            if sup is not None:
                sup.ensure_local_model_runtime(True)
        except Exception:  # noqa: BLE001
            pass

    def _post(self, path: str, payload: dict) -> dict:
        from ..capabilities import is_local_url
        from ..network import make_httpx_client, make_local_client

        factory = make_local_client if is_local_url(self.base_url) else make_httpx_client
        url = f"{self.base_url}{path}"
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                with factory(timeout=self.timeout) as client:
                    resp = client.post(url, json=payload)
                    resp.raise_for_status()
                    data = resp.json()
                if not isinstance(data, dict):
                    raise RuntimeError(f"本地模型运行时响应格式异常（{path}）")
                return data
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt == 0:
                    self._kick_runtime()
                    time.sleep(0.4)
                    continue
                break
        raise RuntimeError(
            f"本地模型运行时调用失败（{url}）：{str(last_exc)[:200]}"
        ) from last_exc

    def rerank(
        self,
        query: str,
        documents: list[Document],
        top_k: int = 4,
    ) -> list[Document]:
        if not documents:
            return []
        data = self._post(
            "/rerank",
            {
                "query": str(query or ""),
                "documents": [doc.page_content for doc in documents],
                "top_k": max(1, int(top_k or 4)),
            },
        )
        results = data.get("results") or []
        scores: dict[int, float] = {}
        for item in results:
            try:
                scores[int(item.get("index", -1))] = float(
                    item.get("relevance_score", 0.0)
                )
            except (TypeError, ValueError, AttributeError):
                continue
        ranked = sorted(
            ((i, doc) for i, doc in enumerate(documents) if i in scores),
            key=lambda pair: scores[pair[0]],
            reverse=True,
        )
        out: list[Document] = []
        for index, doc in ranked[:top_k]:
            doc.metadata["rerank_score"] = round(scores[index], 4)
            out.append(doc)
        if len(out) < top_k:
            seen = {id(doc) for _, doc in ranked[:top_k]}
            for doc in documents:
                if len(out) >= top_k:
                    break
                if id(doc) in seen:
                    continue
                seen.add(id(doc))
                out.append(doc)
        return out

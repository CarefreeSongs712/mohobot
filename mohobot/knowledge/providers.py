"""embedding / rerank API 客户端(硅基流动等 OpenAI 兼容供应商)。

- embedding: OpenAI 兼容 /v1/embeddings, 用 openai SDK, 分批请求。
- rerank: /rerank 不是 OpenAI 标准接口(硅基流动/Jina/Cohere 各家同形),
  用 httpx 直调 POST {base_url}/rerank, 响应 results[].index/relevance_score。

两个 provider 只做传输, 不做重试/降级 — 失败向上抛, 由 service
决定降级路径(rerank 失败回退 embedding 排序; embedding 失败整个
检索/索引动作失败并在工具层转成错误 JSON)。
"""

from __future__ import annotations

import asyncio
from typing import Sequence

import numpy as np

_CHUNK_BATCH = 16  # 单次 embeddings 请求的文本条数上限(控制单请求体积)


def validate_embeddings(vectors, expected_count: int) -> list[list[float]]:
    """拒绝无法安全存为 float32 矩阵的响应；不把字符串/布尔值静默转成数字。"""
    if len(vectors) != expected_count:
        raise RuntimeError(
            f"embedding 响应数量不符: 期望 {expected_count}, 得到 {len(vectors)}"
        )
    validated: list[list[float]] = []
    dimension = None
    for vector in vectors:
        try:
            if any(isinstance(value, (bool, np.bool_)) for value in vector):
                raise ValueError("布尔值不是 embedding 数值")
            array = np.asarray(vector)
            if array.ndim != 1 or not array.size or array.dtype.kind not in "fiu":
                raise ValueError("需要非空一维数字向量")
            with np.errstate(over="ignore", invalid="ignore"):
                array = array.astype(np.float32)
            if not np.isfinite(array).all():
                raise ValueError("向量含非有限值或超出 float32 范围")
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError(f"embedding 响应向量无效: {exc}") from exc
        if dimension is None:
            dimension = array.size
        elif array.size != dimension:
            raise RuntimeError("embedding 响应向量维度不一致")
        validated.append(array.tolist())
    return validated


class EmbeddingProvider:
    """OpenAI 兼容 embedding 客户端。"""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 60.0):
        from openai import AsyncOpenAI
        self.model = model
        # 服务来源纳入 provider 身份: 同名模型换端点也是不同向量空间, 必须重建索引。
        # client 在构造时捕获该地址, 之后全局配置热切换不会把请求改发到新端点。
        self.base_url = (base_url or "").strip().rstrip("/")
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """批量嵌入; 返回与输入等长的向量列表(乱序响应按 index 还原)。"""
        vectors: list[list[float]] = []
        for start in range(0, len(texts), _CHUNK_BATCH):
            batch = list(texts[start:start + _CHUNK_BATCH])
            resp = await self._client.embeddings.create(model=self.model, input=batch)
            ordered = sorted(resp.data, key=lambda d: d.index)
            if len(ordered) != len(batch):
                raise RuntimeError(
                    f"embedding 响应数量不符: 期望 {len(batch)}, 得到 {len(ordered)}"
                )
            vectors.extend(item.embedding for item in ordered)
        return validate_embeddings(vectors, len(texts))

    async def close(self) -> None:
        await self._client.close()


class RerankProvider:
    """/rerank 重排客户端(httpx 直调, 非 OpenAI 标准接口)。"""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 60.0):
        import httpx
        self.model = model
        self._endpoint = base_url.rstrip("/") + "/rerank"
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout,
        )

    async def rerank(
        self, query: str, documents: Sequence[str], top_n: int | None = None,
    ) -> list[tuple[int, float]]:
        """返回 [(文档下标, 相关性得分)] 按得分降序。"""
        payload: dict = {"model": self.model, "query": query, "documents": list(documents)}
        if top_n:
            payload["top_n"] = top_n
        resp = await self._client.post(self._endpoint, json=payload)
        resp.raise_for_status()
        results = resp.json().get("results") or []
        return [
            (int(item["index"]), float(item.get("relevance_score") or 0.0))
            for item in results
            if isinstance(item, dict) and "index" in item
        ]

    async def close(self) -> None:
        await self._client.aclose()


async def embed_in_batches(
    provider: EmbeddingProvider, texts: Sequence[str], batch_size: int = 64,
) -> list[list[float]]:
    """大批量嵌入: 按 batch_size 分组顺序调用, 组间让出事件循环。

    索引重建一次可能几百块, 一次全量提交体积过大; 这里在 provider
    内部小批(_CHUNK_BATCH)之上再做大组切分, 便于失败定位与内存平稳。
    """
    vectors: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        if start:
            await asyncio.sleep(0)
        batch = texts[start:start + batch_size]
        vectors.extend(validate_embeddings(await provider.embed(batch), len(batch)))
    return validate_embeddings(vectors, len(texts))

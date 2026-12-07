"""Async Jina dense embeddings over the container-owned HTTP client."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from hr_assistant.core.settings import Settings
from hr_assistant.retrieval.http import post_json

JINA_EMBEDDINGS_URL = "https://api.jina.ai/v1/embeddings"

# Jina models that accept the ``task`` parameter (asymmetric query/passage embeddings).
_TASK_AWARE_MODELS = frozenset({"jina-embeddings-v3"})


class JinaEmbedder:
    """Dense embeddings for documents (batched) and queries.

    The HTTP client is injected (``AppContainer.jina_http``) so one connection
    pool, timeout and retry policy is shared and closed at shutdown.
    """

    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self._settings = settings
        self._client = client

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        size = self._settings.jina_embed_batch_size
        vectors: list[list[float]] = []
        for start in range(0, len(texts), size):
            vectors.extend(await self._embed(texts[start : start + size], task="retrieval.passage"))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        return (await self._embed([text], task="retrieval.query"))[0]

    async def _embed(self, texts: Sequence[str], *, task: str) -> list[list[float]]:
        if not texts:
            return []
        model = self._settings.retrieval_embedding_model_name
        body: dict[str, object] = {"model": model, "input": list(texts)}
        if model in _TASK_AWARE_MODELS:
            body["task"] = task
        response = await post_json(
            self._client,
            JINA_EMBEDDINGS_URL,
            headers={"Authorization": f"Bearer {self._settings.secret('jina_api_key')}"},
            json=body,
        )
        data = sorted(response.json()["data"], key=lambda item: item["index"])
        if len(data) != len(texts):
            raise RuntimeError("Jina returned a different number of embeddings than inputs")
        return [list(item["embedding"]) for item in data]

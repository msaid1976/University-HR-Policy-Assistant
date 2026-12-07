"""Async Jina reranker over the container-owned HTTP client."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from hr_assistant.core.settings import Settings
from hr_assistant.retrieval.http import post_json
from hr_assistant.retrieval.hybrid import RankedHit

JINA_RERANK_URL = "https://api.jina.ai/v1/rerank"
RERANK_TOP_N = 5


class JinaReranker:
    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self._settings = settings
        self._client = client

    async def rerank(self, query: str, hits: Sequence[RankedHit]) -> list[RankedHit]:
        """Return at most five hits whose relevance is at or above the threshold."""
        if not hits:
            return []
        response = await post_json(
            self._client,
            JINA_RERANK_URL,
            headers={"Authorization": f"Bearer {self._settings.secret('jina_api_key')}"},
            json={
                "model": self._settings.jina_reranker_model_name,
                "query": query,
                "documents": [str(hit.payload.get("text", "")) for hit in hits],
                "top_n": min(RERANK_TOP_N, len(hits)),
            },
        )
        ranked: list[RankedHit] = []
        for item in response.json().get("results", []):
            score = float(item["relevance_score"])
            if score >= self._settings.reranker_score_threshold:
                hit = hits[int(item["index"])]
                ranked.append(RankedHit(hit.id, hit.payload, score))
        ranked.sort(key=lambda hit: hit.score, reverse=True)
        return ranked[:RERANK_TOP_N]

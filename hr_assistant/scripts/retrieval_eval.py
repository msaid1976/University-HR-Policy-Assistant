"""Retrieval eval: hit@5 and MRR@5 for dense vs hybrid vs hybrid+rerank.

Run: ``python -m hr_assistant.scripts.retrieval_eval [--models M ...]``

It indexes ``data/hr_policy.txt`` and ``data/sample_kb/*`` into an
**in-memory** Qdrant (no Qdrant Cloud needed), using live Jina embeddings,
the Jina reranker and FastEmbed BM25. A question counts as a hit when one
of the top-5 chunks contains one of its expected phrases (case-insensitive).
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from pathlib import Path

import httpx
from qdrant_client import AsyncQdrantClient

from hr_assistant.core.settings import BASE_DIR, Settings, get_settings
from hr_assistant.ingestion.service import IngestionService
from hr_assistant.retrieval.embeddings import JinaEmbedder
from hr_assistant.retrieval.reranker import JinaReranker
from hr_assistant.retrieval.service import TOP_K, HybridRetriever, RetrievalMode
from hr_assistant.retrieval.sparse import Bm25Encoder
from hr_assistant.retrieval.vector_store import QdrantRepository

DATASET = BASE_DIR / "data" / "eval" / "retrieval.jsonl"
MODEL_DIMENSIONS = {"jina-embeddings-v2-base-en": 768, "jina-embeddings-v3": 1024}


def load_cases(path: Path = DATASET) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def first_hit_rank(texts: list[str], expected: list[str]) -> int | None:
    wanted = [phrase.lower() for phrase in expected]
    for rank, text in enumerate(texts[:TOP_K], start=1):
        if any(phrase in text.lower() for phrase in wanted):
            return rank
    return None


async def evaluate_model(
    base: Settings, model: str, cases: list[dict], http: httpx.AsyncClient, bm25: Bm25Encoder
):
    settings = base.model_copy(
        update={"retrieval_embedding_model_name": model, "jina_embedding_dimensions": MODEL_DIMENSIONS[model]}
    )
    client = AsyncQdrantClient(":memory:")
    try:
        repository = QdrantRepository(client, settings)
        await repository.ensure_collection()
        dense = JinaEmbedder(settings, http)
        ingestion = IngestionService(repository, settings, dense_embedder=dense, sparse_encoder=bm25)
        policy = settings.data_file_path
        for path in [policy, *sorted((policy.parent / "sample_kb").glob("*"))]:
            await ingestion.ingest(path, status="published")
        retriever = HybridRetriever(repository, dense, bm25, JinaReranker(settings, http))

        ranks: dict[tuple[str, str], list[int | None]] = defaultdict(list)
        scores: list[float] = []
        for case in cases:
            for mode in RetrievalMode:
                hits = await retriever.retrieve(case["question"], mode=mode)
                rank = first_hit_rank([hit.payload["text"] for hit in hits], case["expect"])
                ranks[(mode.value, case["lang"])].append(rank)
                ranks[(mode.value, "all")].append(rank)
                if mode is RetrievalMode.HYBRID_RERANK and hits:
                    scores.append(hits[min(rank or 1, len(hits)) - 1].score)
        return ranks, scores
    finally:
        await client.close()


def metrics(ranks: list[int | None]) -> tuple[float, float]:
    hit = sum(rank is not None for rank in ranks) / len(ranks)
    mrr = sum(1 / rank for rank in ranks if rank) / len(ranks)
    return hit, mrr


async def main(models: list[str]) -> None:
    base = get_settings()
    cases = load_cases()
    bm25 = Bm25Encoder()
    print(f"{len(cases)} questions · hit@{TOP_K} / MRR@{TOP_K}\n")
    print("| Model | Mode | All hit@5 | All MRR | EN hit@5 | EN MRR | MS hit@5 | MS MRR |")
    print("|---|---|---|---|---|---|---|---|")
    async with httpx.AsyncClient(timeout=60.0, transport=httpx.AsyncHTTPTransport(retries=3)) as http:
        for model in models:
            ranks, scores = await evaluate_model(base, model, cases, http, bm25)
            for mode in RetrievalMode:
                cells = []
                for lang in ("all", "en", "ms"):
                    hit, mrr = metrics(ranks[(mode.value, lang)])
                    cells += [f"{hit:.2f}", f"{mrr:.2f}"]
                print(f"| {model} | {mode.value} | " + " | ".join(cells) + " |")
            if scores:
                print(
                    f"<!-- {model}: rerank score of the hit (or top) chunk: min {min(scores):.3f}, "
                    f"median {sorted(scores)[len(scores) // 2]:.3f} -->"
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Retrieval eval on in-memory Qdrant")
    parser.add_argument("--models", nargs="+", default=list(MODEL_DIMENSIONS), choices=list(MODEL_DIMENSIONS))
    asyncio.run(main(parser.parse_args().models))

"""Deterministic reciprocal-rank fusion for dense and BM25 result lists."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RankedHit:
    id: str
    payload: dict[str, Any]
    score: float


def _value(hit: Any, name: str, default: Any = None) -> Any:
    return getattr(hit, name, hit.get(name, default) if isinstance(hit, dict) else default)


def rrf_fuse(*rankings: Sequence[Any], limit: int = 20, k: int = 60) -> list[RankedHit]:
    """Fuse ranked lists with RRF while retaining one representative payload."""

    merged: dict[str, tuple[float, dict[str, Any]]] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            point_id = str(_value(hit, "id"))
            payload = dict(_value(hit, "payload", {}) or {})
            score, _ = merged.get(point_id, (0.0, payload))
            merged[point_id] = (score + 1 / (k + rank), payload)
    return [
        RankedHit(id=point_id, payload=payload, score=score)
        for point_id, (score, payload) in sorted(merged.items(), key=lambda item: (-item[1][0], item[0]))[
            :limit
        ]
    ]

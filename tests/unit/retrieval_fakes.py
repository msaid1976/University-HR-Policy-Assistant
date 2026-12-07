"""Offline stand-ins for Jina, FastEmbed BM25 and a minimal PDF, used by Stage 3 tests."""

from __future__ import annotations

import math
import re
import zlib
from collections import Counter
from collections.abc import Sequence

from qdrant_client import AsyncQdrantClient

from hr_assistant.retrieval.vector_store import QdrantRepository

DIM = 16
_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def _bucket(token: str, size: int) -> int:
    return zlib.crc32(token.encode()) % size


class FakeDense:
    """Deterministic bag-of-words vectors: texts sharing words are close."""

    def __init__(self) -> None:
        self.document_calls = 0

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * DIM
        for token in _tokens(text):
            vector[_bucket(token, DIM)] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.document_calls += 1
        return [self._vector(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


class FakeSparse:
    """Term-frequency sparse vectors keyed by a stable token hash (BM25 stand-in)."""

    @staticmethod
    def _pair(text: str) -> tuple[list[int], list[float]]:
        counts = Counter(zlib.crc32(token.encode()) for token in _tokens(text))
        indices = sorted(counts)
        return indices, [float(counts[i]) for i in indices]

    async def embed_documents(self, texts: Sequence[str]) -> list[tuple[list[int], list[float]]]:
        return [self._pair(text) for text in texts]

    async def embed_query(self, text: str) -> tuple[list[int], list[float]]:
        return self._pair(text)


async def memory_repository(settings) -> tuple[AsyncQdrantClient, QdrantRepository]:
    client = AsyncQdrantClient(":memory:")
    repository = QdrantRepository(client, settings)
    await repository.ensure_collection()
    return client, repository


def minimal_pdf(pages: list[str]) -> bytes:
    """A small, valid PDF with one Helvetica text line per page."""
    count = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(count))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>"
            ).encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)

"""Metadata and stable identifiers for ingested policy chunks."""

from __future__ import annotations

import hashlib
import uuid
from datetime import date

from pydantic import BaseModel, Field


class Audience(BaseModel):
    country: list[str] = Field(default_factory=lambda: ["*"])
    department: list[str] = Field(default_factory=lambda: ["*"])
    grade: list[str] = Field(default_factory=lambda: ["*"])
    employment_type: list[str] = Field(default_factory=lambda: ["*"])


class DocumentMetadata(BaseModel):
    doc_id: str
    version: int = Field(ge=1)
    sha256: str
    title: str
    page: int | None = Field(default=None, ge=1)
    audience: Audience = Field(default_factory=Audience)
    effective_from: date
    effective_to: date | None = None
    language: str = "en"
    status: str = "pending"
    held_reason: str | None = None
    source_name: str = ""  # the uploaded file's name, case-folded (look-alike uploads, Stage 11)


def document_id(source_name: str) -> str:
    """Stable identifier for all versions of a logical document name."""

    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"hr-policy:{source_name.casefold()}"))


def sha256_bytes(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def chunk_id(doc_id: str, version: int, page: int | None, ordinal: int, text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:{version}:{page}:{ordinal}:{digest}"))

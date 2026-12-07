"""Chunking, embeddings and the vector store."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, SecretStr

from hr_assistant.core.settings.base import BASE_DIR


class RetrievalSettings(BaseModel):
    """Chunking, embeddings and the vector store."""

    # ---- Retrieval / chunking ------------------------------------------------
    chunk_size: int = 500
    chunk_overlap: int = 60
    data_file_path: Path = BASE_DIR / "data" / "hr_policy.txt"
    # ---- Embeddings / vector store ---------------------------------------
    jina_api_key: SecretStr | None = None
    qdrant_url: str | None = None
    qdrant_api_key: SecretStr | None = None
    qdrant_v2_collection_name: str = "hr_policy_v2"
    ingestion_max_upload_bytes: int = 10_485_760

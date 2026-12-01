"""Semantic embeddings for hybrid chunk retrieval (pgvector in Supabase Postgres).

Chunks get a Gemini embedding when they are saved; the chatbot's retriever combines vector
similarity with keyword ranking. Everything here is best-effort: if embeddings are disabled,
the API fails, or the database lacks the `chunks.embedding` column (migration 009 not applied),
retrieval silently falls back to keyword search.
"""

from __future__ import annotations

import logging
import math
import time
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy import Float, cast, literal, literal_column, text
from sqlalchemy.orm import Session
from sqlalchemy.types import UserDefinedType

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Must match `vector(768)` in backend/sql/009_pgvector_hybrid_search.sql.
EMBEDDING_DIMENSIONS = 768
_BATCH_SIZE = 50
_EMBED_TEXT_MAX_CHARS = 2000
_COLUMN_CHECK_TTL_SECONDS = 300.0

_column_check: dict[str, Any] = {"available": None, "checked_at": 0.0}


class PgVector(UserDefinedType):
    """Minimal pgvector type, used only to CAST a '[x, y, ...]' literal to `vector`."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "vector"


def embeddings_enabled() -> bool:
    from app.services.google_gemini_client import google_gemini_enabled

    return bool(get_settings().embeddings_enabled) and google_gemini_enabled()


def _normalize(values: list[float]) -> list[float]:
    # Gemini only normalizes full-size (3072-d) embeddings; reduced ones must be normalized
    # for cosine distance to be comparable across vectors.
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values] if norm else values


def embed_texts(texts: list[str], *, task_type: str) -> list[list[float]] | None:
    """Embed texts with Gemini. task_type is RETRIEVAL_DOCUMENT or RETRIEVAL_QUERY."""
    if not texts or not embeddings_enabled():
        return None
    from google.genai import types

    from app.services.google_gemini_client import _client

    settings = get_settings()
    vectors: list[list[float]] = []
    try:
        for start in range(0, len(texts), _BATCH_SIZE):
            response = _client().models.embed_content(
                model=settings.embedding_model,
                contents=texts[start : start + _BATCH_SIZE],
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=EMBEDDING_DIMENSIONS,
                    http_options=types.HttpOptions(timeout=int(settings.embedding_timeout_seconds * 1000)),
                ),
            )
            vectors.extend(_normalize(list(item.values or [])) for item in response.embeddings or [])
    except Exception as exc:
        logger.warning("Embedding request failed (%s); falling back to keyword search.", str(exc)[:200])
        return None
    if len(vectors) != len(texts) or any(len(vector) != EMBEDDING_DIMENSIONS for vector in vectors):
        logger.warning("Embedding response had unexpected shape; ignoring it.")
        return None
    return vectors


def to_vector_literal(values: Iterable[float]) -> str:
    return "[" + ",".join(f"{value:.7f}" for value in values) + "]"


def vector_literal_expression(values: list[float]) -> Any:
    """SQL expression for a query vector, e.g. for `chunks.embedding <=> :vector`."""
    return cast(literal(to_vector_literal(values)), PgVector())


def cosine_distance_expression(values: list[float]) -> Any:
    return literal_column("chunks.embedding").op("<=>", return_type=Float)(vector_literal_expression(values))


def vector_search_available(db: Session) -> bool:
    """True when the database is Postgres and chunks.embedding exists (cached for 5 minutes)."""
    if not embeddings_enabled():
        return False
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return False
    now = time.monotonic()
    if _column_check["available"] is not None and now - _column_check["checked_at"] < _COLUMN_CHECK_TTL_SECONDS:
        return bool(_column_check["available"])
    try:
        available = bool(
            db.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'chunks' AND column_name = 'embedding' LIMIT 1"
                )
            ).first()
        )
    except Exception:
        logger.exception("Could not check for chunks.embedding")
        db.rollback()
        available = False
    if not available:
        logger.info("chunks.embedding is missing; apply backend/sql/009_pgvector_hybrid_search.sql for vector search.")
    _column_check.update(available=available, checked_at=now)
    return available


def chunk_embedding_text(*, content: str, summary: str = "", keywords: Iterable[str] = ()) -> str:
    parts = [summary.strip(), " ".join(str(keyword) for keyword in keywords if keyword), content.strip()]
    return "\n".join(part for part in parts if part)[:_EMBED_TEXT_MAX_CHARS]


def snapshot_chunks(chunks: Iterable[Any]) -> list[SimpleNamespace]:
    """Copy the fields needed for embedding before commit; committed ORM objects expire and
    would otherwise be reloaded from the database one by one."""
    return [
        SimpleNamespace(
            id=chunk.id,
            content=chunk.content,
            summary=chunk.summary or "",
            keywords=list(chunk.keywords or []),
        )
        for chunk in chunks
    ]


def store_chunk_embeddings(db: Session, chunks: Iterable[Any]) -> int:
    """Embed saved chunks and write chunks.embedding. Returns how many were stored; never raises."""
    chunk_list = [chunk for chunk in chunks if getattr(chunk, "id", None) and getattr(chunk, "content", None)]
    if not chunk_list or not vector_search_available(db):
        return 0
    texts = [
        chunk_embedding_text(
            content=chunk.content,
            summary=getattr(chunk, "summary", "") or "",
            keywords=getattr(chunk, "keywords", None) or [],
        )
        for chunk in chunk_list
    ]
    vectors = embed_texts(texts, task_type="RETRIEVAL_DOCUMENT")
    if not vectors:
        return 0
    try:
        for chunk, vector in zip(chunk_list, vectors):
            db.execute(
                text("UPDATE chunks SET embedding = CAST(:embedding AS vector) WHERE id = :chunk_id"),
                {"embedding": to_vector_literal(vector), "chunk_id": chunk.id},
            )
        db.commit()
    except Exception:
        logger.exception("Storing chunk embeddings failed; chunks stay keyword-searchable.")
        db.rollback()
        return 0
    return len(chunk_list)

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import date
from uuid import UUID

from sqlalchemy import and_, asc, desc, func, literal, literal_column, select
from sqlalchemy.orm import Session

from app.models import Chunk, Document
from app.core.config import get_settings
from app.schemas import MetadataFilter
from app.services import embeddings

logger = logging.getLogger(__name__)

# Reciprocal rank fusion constant (Cormack et al., 2009); 60 is the standard value.
RRF_K = 60

# Question words that would otherwise match almost every chunk in an OR keyword search.
_STOPWORDS = frozenset(
    "a an and are as at be been but by can could did do does for from had has have how i if in into "
    "is it its me my of on or our please show so than that the their them there these this to was "
    "we were what when where which who why will with would you your tell give find get".split()
)


@dataclass
class RetrievalHit:
    chunk_id: UUID
    document_id: UUID
    bill_id: str
    vendor: str
    date: date | None
    total_amount: float | None
    chunk_type: str
    content: str
    summary: str
    metadata: dict
    score: float
    vector_score: float
    keyword_score: float


class HybridRetriever:
    def __init__(
        self,
        embedding_service=None,
    ) -> None:
        self.settings = get_settings()
        _ = embedding_service

    def _apply_filters(self, stmt, filters: MetadataFilter | None):
        if not filters:
            return stmt

        clauses = []
        if filters.vendor:
            clauses.append(Document.vendor.ilike(f"%{filters.vendor}%"))
        if filters.bill_id:
            clauses.append(Document.bill_id == filters.bill_id)
        if filters.date_from:
            clauses.append(Document.date >= filters.date_from)
        if filters.date_to:
            clauses.append(Document.date <= filters.date_to)
        if filters.min_amount is not None:
            clauses.append(Document.total_amount >= filters.min_amount)
        if filters.max_amount is not None:
            clauses.append(Document.total_amount <= filters.max_amount)
        if filters.user_id:
            clauses.append(Document.references["user_id"].as_string() == filters.user_id)
        if filters.merchant_user_id:
            clauses.append(Document.references["merchant_user_id"].as_string() == filters.merchant_user_id)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        return stmt

    def retrieve(
        self,
        db: Session,
        query: str,
        filters: MetadataFilter | None = None,
        top_k: int = 8,
        min_vector_score: float | None = None,
    ) -> list[RetrievalHit]:
        """Hybrid retrieval: keyword ranking + vector similarity, merged with reciprocal rank fusion.

        Vector search is skipped (keyword-only) when embeddings are unavailable for any reason.
        """
        candidate_count = max(top_k * 3, 10)
        keyword_hits = self._retrieve_with_lexical(db=db, query=query, filters=filters, top_k=candidate_count)
        vector_hits: list[RetrievalHit] = []
        if embeddings.vector_search_available(db):
            threshold = self.settings.embedding_min_similarity if min_vector_score is None else min_vector_score
            vector_hits = self._retrieve_with_vectors(
                db=db, query=query, filters=filters, top_k=candidate_count, min_similarity=threshold
            )
        if not vector_hits:
            return keyword_hits[:top_k]
        return self.fuse_rankings(keyword_hits, vector_hits)[:top_k]

    @staticmethod
    def keyword_tsquery(query: str) -> str:
        """OR-query of the meaningful words, e.g. "macbook | warranty | end".

        websearch_to_tsquery ANDs every word, so a natural question ("When does my MacBook
        warranty end?") matched nothing unless every word appeared in one chunk.
        """
        words: list[str] = []
        for word in re.findall(r"[a-z0-9]+", query.lower()):
            if len(word) < 2 or word in _STOPWORDS or word in words:
                continue
            words.append(word)
        return " | ".join(words[:16])

    @staticmethod
    def fuse_rankings(*rankings: list[RetrievalHit]) -> list[RetrievalHit]:
        """Reciprocal rank fusion: score = sum of 1 / (RRF_K + rank) over the lists a chunk appears in."""
        fused: dict[UUID, RetrievalHit] = {}
        scores: dict[UUID, float] = {}
        for ranking in rankings:
            for rank, hit in enumerate(ranking, start=1):
                scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + 1.0 / (RRF_K + rank)
                existing = fused.get(hit.chunk_id)
                if existing is None:
                    fused[hit.chunk_id] = hit
                else:
                    fused[hit.chunk_id] = replace(
                        existing,
                        vector_score=max(existing.vector_score, hit.vector_score),
                        keyword_score=max(existing.keyword_score, hit.keyword_score),
                    )
        ordered = sorted(fused.values(), key=lambda hit: scores[hit.chunk_id], reverse=True)
        return [replace(hit, score=scores[hit.chunk_id]) for hit in ordered]

    def _retrieve_with_vectors(
        self,
        db: Session,
        query: str,
        filters: MetadataFilter | None,
        top_k: int,
        min_similarity: float,
    ) -> list[RetrievalHit]:
        query_vectors = embeddings.embed_texts([query], task_type="RETRIEVAL_QUERY")
        if not query_vectors:
            return []
        distance = embeddings.cosine_distance_expression(query_vectors[0])
        similarity = (literal(1.0) - distance).label("vector_score")
        stmt = (
            select(
                Chunk.id,
                Chunk.document_id,
                Document.bill_id,
                Document.vendor,
                Document.date,
                Document.total_amount,
                Chunk.chunk_type,
                Chunk.content,
                Chunk.summary,
                Chunk.metadata_json,
                similarity,
                literal(0.0).label("keyword_score"),
                similarity.label("combined_score"),
            )
            .join(Document, Document.id == Chunk.document_id)
            .where(literal_column("chunks.embedding").isnot(None))
            .where(distance <= 1.0 - min_similarity)
            .order_by(asc(distance))
            .limit(top_k)
        )
        stmt = self._apply_filters(stmt, filters)
        try:
            rows = db.execute(stmt).all()
        except Exception:
            logger.exception("Vector search failed; using keyword results only.")
            db.rollback()
            return []
        return self._rows_to_hits(rows)

    def _retrieve_with_lexical(
        self,
        db: Session,
        query: str,
        filters: MetadataFilter | None,
        top_k: int,
    ) -> list[RetrievalHit]:
        tsquery_text = self.keyword_tsquery(query)
        if not tsquery_text:
            return []
        ts_query = func.to_tsquery("simple", tsquery_text)
        keyword_expr = func.coalesce(func.ts_rank_cd(Chunk.tsv, ts_query), 0.0).label("keyword_score")
        combined_expr = keyword_expr.label("combined_score")

        stmt = (
            select(
                Chunk.id,
                Chunk.document_id,
                Document.bill_id,
                Document.vendor,
                Document.date,
                Document.total_amount,
                Chunk.chunk_type,
                Chunk.content,
                Chunk.summary,
                Chunk.metadata_json,
                literal(0.0).label("vector_score"),
                keyword_expr,
                combined_expr,
            )
            .join(Document, Document.id == Chunk.document_id)
            .where(keyword_expr > 0.0)
            .order_by(desc(combined_expr))
            .limit(top_k)
        )
        stmt = self._apply_filters(stmt, filters)
        rows = db.execute(stmt).all()
        return self._rows_to_hits(rows)

    @staticmethod
    def _rows_to_hits(rows) -> list[RetrievalHit]:
        results: list[RetrievalHit] = []
        for row in rows:
            results.append(
                RetrievalHit(
                    chunk_id=row.id,
                    document_id=row.document_id,
                    bill_id=row.bill_id,
                    vendor=row.vendor,
                    date=row.date,
                    total_amount=float(row.total_amount) if row.total_amount is not None else None,
                    chunk_type=row.chunk_type,
                    content=row.content,
                    summary=row.summary,
                    metadata=row.metadata_json or {},
                    score=float(row.combined_score or 0.0),
                    vector_score=float(row.vector_score or 0.0),
                    keyword_score=float(row.keyword_score or 0.0),
                )
            )
        return results

    @staticmethod
    def quarter_date_range(year: int, quarter: int) -> tuple[date, date]:
        if quarter == 1:
            return date(year, 1, 1), date(year, 3, 31)
        if quarter == 2:
            return date(year, 4, 1), date(year, 6, 30)
        if quarter == 3:
            return date(year, 7, 1), date(year, 9, 30)
        return date(year, 10, 1), date(year, 12, 31)

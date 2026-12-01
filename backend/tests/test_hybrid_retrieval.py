from __future__ import annotations

import math
import uuid
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker

from app.services import embeddings
from app.services.retrieval import RRF_K, HybridRetriever, RetrievalHit


def _hit(chunk_id: uuid.UUID, *, vector: float = 0.0, keyword: float = 0.0) -> RetrievalHit:
    return RetrievalHit(
        chunk_id=chunk_id, document_id=uuid.uuid4(), bill_id="B1", vendor="Imagine", date=None,
        total_amount=None, chunk_type="body_section", content="text", summary="", metadata={},
        score=0.0, vector_score=vector, keyword_score=keyword,
    )


def test_keyword_query_ors_meaningful_words_only() -> None:
    assert HybridRetriever.keyword_tsquery("When does my MacBook warranty end?") == "macbook | warranty | end"
    assert HybridRetriever.keyword_tsquery("what is the") == ""


def test_rank_fusion_rewards_chunks_found_by_both_searches() -> None:
    both, keyword_only, vector_only = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    keyword_ranking = [_hit(keyword_only, keyword=0.9), _hit(both, keyword=0.5)]
    vector_ranking = [_hit(vector_only, vector=0.8), _hit(both, vector=0.7)]

    fused = HybridRetriever.fuse_rankings(keyword_ranking, vector_ranking)

    assert fused[0].chunk_id == both
    assert math.isclose(fused[0].score, 2 / (RRF_K + 2))
    assert fused[0].keyword_score == 0.5 and fused[0].vector_score == 0.7
    assert {hit.chunk_id for hit in fused} == {both, keyword_only, vector_only}


def test_retrieve_falls_back_to_keywords_when_vectors_unavailable(monkeypatch) -> None:
    retriever = HybridRetriever()
    keyword_hits = [_hit(uuid.uuid4(), keyword=0.4) for _ in range(5)]
    monkeypatch.setattr(retriever, "_retrieve_with_lexical", lambda **kwargs: keyword_hits)
    monkeypatch.setattr(embeddings, "vector_search_available", lambda db: False)

    assert retriever.retrieve(db=None, query="macbook warranty", top_k=3) == keyword_hits[:3]


def test_retrieve_merges_vector_hits_when_available(monkeypatch) -> None:
    retriever = HybridRetriever()
    shared = uuid.uuid4()
    monkeypatch.setattr(retriever, "_retrieve_with_lexical", lambda **kwargs: [_hit(uuid.uuid4()), _hit(shared)])
    monkeypatch.setattr(retriever, "_retrieve_with_vectors", lambda **kwargs: [_hit(shared, vector=0.7)])
    monkeypatch.setattr(embeddings, "vector_search_available", lambda db: True)

    assert retriever.retrieve(db=None, query="my laptop guarantee", top_k=2)[0].chunk_id == shared


def test_embeddings_are_normalised_for_cosine_distance() -> None:
    assert math.isclose(math.sqrt(sum(v * v for v in embeddings._normalize([3.0, 4.0]))), 1.0)


def test_vector_distance_compiles_for_postgres() -> None:
    sql = str(embeddings.cosine_distance_expression([0.1, 0.2]).compile(dialect=postgresql.dialect()))
    assert "chunks.embedding <=> CAST(" in sql and "AS vector)" in sql


def test_storing_embeddings_is_a_no_op_without_vector_support() -> None:
    session = sessionmaker(bind=create_engine("sqlite://"))()
    chunk = SimpleNamespace(id=uuid.uuid4(), content="MacBook invoice", summary="", keywords=[])
    assert embeddings.store_chunk_embeddings(session, [chunk]) == 0

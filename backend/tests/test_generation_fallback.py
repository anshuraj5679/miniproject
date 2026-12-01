from __future__ import annotations

import uuid
from datetime import date

from app.services.generation import GroundedAnswerGenerator
from app.services.retrieval import RetrievalHit


def test_answer_is_recovered_from_cut_off_json() -> None:
    raw = '{ "answer": "Your MacBook warranty expired on 13 Sep 2025.\nIt covered 12 months'
    recovered = GroundedAnswerGenerator._answer_from_broken_json(raw)
    assert recovered.startswith("Your MacBook warranty expired on 13 Sep 2025.")
    assert "\n" in recovered


def test_empty_answer_in_broken_json_yields_nothing() -> None:
    assert GroundedAnswerGenerator._answer_from_broken_json('{ "answer": "') == ""


def test_fallback_lists_matching_bills_instead_of_raw_chunks() -> None:
    hit = RetrievalHit(
        chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), bill_id="BLR/IM/24-25/078432", vendor="Imagine",
        date=date(2024, 9, 14), total_amount=132500.0, chunk_type="body_section", content="Do SAMSUNG | What",
        summary="", metadata={}, score=1.0, vector_score=0.6, keyword_score=0.1,
    )
    answer = GroundedAnswerGenerator._fallback_answer("warranty?", [hit, hit], {}, {})["answer"]
    assert "busy right now" in answer
    assert "Imagine, invoice BLR/IM/24-25/078432, 14 Sep 2024" in answer
    assert answer.count("Imagine") == 1 and "Do SAMSUNG" not in answer


def test_empty_llm_answer_uses_bill_list_fallback(monkeypatch) -> None:
    from app.services import llm_router
    from app.services.planner import Plan

    hit = RetrievalHit(
        chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), bill_id="INV-1", vendor="Croma",
        date=None, total_amount=None, chunk_type="body_section", content="x",
        summary="", metadata={}, score=1.0, vector_score=0.0, keyword_score=0.1,
    )
    monkeypatch.setattr(llm_router, "generate_text", lambda *a, **k: ('{"answer": "", "claims": []}', "test"))
    generator = GroundedAnswerGenerator()
    plan = Plan(complexity="simple", steps=[])
    result = generator.generate("warranty?", plan, [hit], {}, {})
    assert "Croma, invoice INV-1" in result["answer"]

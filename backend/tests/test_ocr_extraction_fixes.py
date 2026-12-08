"""Regressions from a production scan where every AI engine failed and the bill was saved with
the vendor "SGST @ 9% 7,199.91" (Tesseract text + regex only, nothing flagged for review)."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.api import routes
from app.models import ExtractionJob
from app.parsers import pdf_parser
from app.services import gemini_client, google_gemini_client


# --- OpenRouter: a reasoning model ran out of tokens and cut the JSON answer off ------------

def test_cut_off_json_answer_keeps_the_complete_fields() -> None:
    cut_off = (
        '{"bill_id": "IN-SAM-2025-26-148732", "vendor": "Samsung India Electronics Pvt. Ltd.", '
        '"date": "2025-11-15", "total_amount": 94399.82, "vendor_tax_id": "29AAACS7'
    )
    parsed = gemini_client._parse_extraction_json(cut_off)
    assert parsed == {
        "bill_id": "IN-SAM-2025-26-148732",
        "vendor": "Samsung India Electronics Pvt. Ltd.",
        "date": "2025-11-15",
        "total_amount": 94399.82,
    }


def test_cut_off_json_inside_nested_list_and_fence() -> None:
    cut_off = '```json\n{"vendor": "Croma", "line_items": [{"name": "TV", "qty": 1}, {"name": "Wall mo'
    parsed = gemini_client._parse_extraction_json(cut_off)
    assert parsed == {"vendor": "Croma", "line_items": [{"name": "TV", "qty": 1}]}


def test_complete_and_unreadable_answers() -> None:
    assert gemini_client._parse_extraction_json('{"vendor": "Croma"}') == {"vendor": "Croma"}
    assert gemini_client._parse_extraction_json("I could not read this bill.") == {}


# --- Regex fallback: tax line glued onto the "Sold By:" label ------------------------------

def test_tax_line_is_not_accepted_as_vendor() -> None:
    text = "Sold By: SGST @ 9% 7,199.91\nSamsung India Electronics Pvt. Ltd.\nInvoice No. : IN-SAM-1"
    vendor = pdf_parser._extract_vendor(text, text.splitlines())
    assert "SGST" not in vendor and "%" not in vendor


def test_real_vendor_names_still_accepted() -> None:
    for name in ("Samsung Smart Plaza - Orion Mall", "Croma", "7-Eleven Stores", "Reliance Digital"):
        assert pdf_parser._is_plausible_vendor(name), name
    for junk in ("SGST @ 9% 7,199.91", "Total 1,649.00", "GSTIN 29AAACS7", "12345678"):
        assert not pdf_parser._is_plausible_vendor(junk), junk


# --- Gemini: both models answered 503 "high demand" once and extraction gave up -----------

class _Overloaded(google_gemini_client.genai_errors.APIError):
    def __init__(self, code: int) -> None:
        self.code = code


def test_gemini_retries_a_round_after_overload(monkeypatch) -> None:
    calls: list[str] = []

    def generate_content(*, model, contents, config):
        calls.append(model)
        if len(calls) <= 2:
            raise _Overloaded(503)
        return "ok"

    monkeypatch.setattr(google_gemini_client, "_client_for", lambda _key: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    monkeypatch.setattr(google_gemini_client, "_api_keys", lambda: ["k1"])
    monkeypatch.setattr(google_gemini_client, "_models", lambda: ["main", "fallback"])
    monkeypatch.setattr(google_gemini_client.time, "sleep", lambda _s: None)

    assert google_gemini_client._generate(contents=[], config=None) == "ok"
    assert calls == ["main", "fallback", "main"]


def test_gemini_does_not_wait_out_quota_errors(monkeypatch) -> None:
    calls: list[str] = []

    def generate_content(*, model, contents, config):
        calls.append(model)
        raise _Overloaded(429)

    monkeypatch.setattr(google_gemini_client, "_client_for", lambda _key: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    monkeypatch.setattr(google_gemini_client, "_api_keys", lambda: ["k1"])
    monkeypatch.setattr(google_gemini_client, "_models", lambda: ["main", "fallback"])
    try:
        google_gemini_client._generate(contents=[], config=None)
    except _Overloaded:
        pass
    assert calls == ["main", "fallback"]


def test_gemini_switches_key_on_quota_but_not_on_overload(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    def client_for(key):
        def generate_content(*, model, contents, config):
            calls.append((model, key))
            if key == "k1":
                raise _Overloaded(429)  # main project's free quota used up
            if model == "main":
                raise _Overloaded(503)  # overloaded model: no point trying it on k3
            return "ok"
        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    monkeypatch.setattr(google_gemini_client, "_client_for", client_for)
    monkeypatch.setattr(google_gemini_client, "_api_keys", lambda: ["k1", "k2", "k3"])
    monkeypatch.setattr(google_gemini_client, "_models", lambda: ["main", "fallback"])

    assert google_gemini_client._generate(contents=[], config=None) == "ok"
    assert calls == [("main", "k1"), ("main", "k2"), ("fallback", "k1"), ("fallback", "k2")]


def test_gemini_keys_and_models_lists(monkeypatch) -> None:
    monkeypatch.setattr(google_gemini_client, "get_settings", lambda: SimpleNamespace(
        google_gemini_api_key="k1", google_gemini_backup_api_key="k2, k1,k3",
        google_gemini_model="m1", google_gemini_fallback_model="m2,m1, m3",
    ))
    assert google_gemini_client._api_keys() == ["k1", "k2", "k3"]
    assert google_gemini_client._models() == ["m1", "m2", "m3"]


# --- Regex-only results must go to review -------------------------------------------------

def _route_with_no_ai(monkeypatch, **overrides):
    for name in ("gemini_extract_image_metadata", "claude_extract_image_metadata", "google_gemini_extract_image_metadata"):
        monkeypatch.setattr(routes, name, lambda *_a, **_k: {})
    monkeypatch.setattr(routes, "claude_extraction_enabled", lambda: True)
    monkeypatch.setattr(routes, "google_gemini_enabled", lambda: True)
    monkeypatch.setattr(routes, "_extract_image_metadata_with_google_vision", lambda *_a: ({}, ""))
    monkeypatch.setattr(routes, "_extract_text_metadata_with_bedrock", lambda *_a: {})
    monkeypatch.setattr(routes, "_extract_image_metadata_with_bedrock", lambda *_a: {})
    args = dict(
        image_bytes=b"img", filename="bill.png",
        supplied_ocr_text="Sold By: SGST @ 9% 7,199.91\nInvoice No. : IN-SAM-2025-26-148732\nInvoice Date 15-11-2025\nGrand Total 94,399.82",
        ocr_mode_override="hybrid", bill_id=None, vendor=None, document_date=None, total_amount=None,
    )
    args.update(overrides)
    return routes._run_image_extraction_router(**args)


def test_regex_only_result_is_sent_to_review(monkeypatch) -> None:
    routed = _route_with_no_ai(monkeypatch)
    assert routed["engines_used"] == ["tesseract_regex"]
    assert {"bill_id", "vendor", "date", "total_amount"} <= set(routed["low_confidence_fields"])


def test_fields_the_user_typed_are_not_sent_to_review(monkeypatch) -> None:
    routed = _route_with_no_ai(monkeypatch, vendor="Samsung Store")
    assert "vendor" not in routed["low_confidence_fields"]
    assert "bill_id" in routed["low_confidence_fields"]


# --- Browser OCR text reaches the async job instead of bypassing it -----------------------

def test_async_worker_uses_text_sent_with_the_job(monkeypatch) -> None:
    job = ExtractionJob(
        id=uuid.uuid4(), status="queued", filename="bill.png",
        request_metadata={"ocr_mode": "hybrid", "supplied_ocr_text": "Invoice No. : INV-42"},
    )
    seen: dict[str, str] = {}

    class _DB:
        def execute(self, _stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [job]))

        def add(self, _obj): ...
        def commit(self): ...

    monkeypatch.setattr(routes, "_load_async_job_image_bytes", lambda *_a, **_k: b"img")
    monkeypatch.setattr(routes, "_looks_like_person_photo", lambda _b: False)
    monkeypatch.setattr(routes, "_sync_async_extraction_job_mirror", lambda *_a: None)
    monkeypatch.setattr(routes, "_finalize_async_extraction_job", lambda **_k: None)
    monkeypatch.setattr(
        routes, "_run_image_extraction_router",
        lambda **kwargs: seen.update(text=kwargs["supplied_ocr_text"]) or {"metadata": {}},
    )

    result = routes.process_pending_async_extraction_jobs(db=_DB(), services=SimpleNamespace())
    assert result["completed"] == 1
    assert seen["text"] == "Invoice No. : INV-42"


# --- Several OpenRouter backup keys --------------------------------------------------------

def test_openrouter_tries_each_backup_key_in_turn(monkeypatch) -> None:
    monkeypatch.setattr(
        gemini_client, "get_settings",
        lambda: SimpleNamespace(gemini_api_key="main", openrouter_backup_api_key="b1, b2,b1"),
    )
    used: list[str] = []

    def post(_url, *, headers, json, timeout):
        used.append(headers["Authorization"])
        return SimpleNamespace(status_code=200 if headers["Authorization"] == "Bearer b2" else 429)

    monkeypatch.setattr(gemini_client.httpx, "post", post)
    response = gemini_client._post_openrouter({"Authorization": "Bearer main"}, {}, 5)
    assert response.status_code == 200
    assert used == ["Bearer main", "Bearer b1", "Bearer b2"]


def test_openrouter_extraction_switches_thinking_off(monkeypatch) -> None:
    sent: dict = {}

    def fake_post_vision(body, headers, timeout):
        sent.update(body)
        return SimpleNamespace(
            status_code=200, raise_for_status=lambda: None,
            json=lambda: {"model": "m", "choices": [{"finish_reason": "stop", "message": {"content": '{"vendor": "Croma"}'}}]},
        )

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(gemini_client, "_get_api_key", lambda: "k")
    monkeypatch.setattr(gemini_client, "_get_vision_model", lambda: "openrouter/free")
    monkeypatch.setattr(gemini_client, "_post_vision", fake_post_vision)

    assert gemini_client.gemini_extract_image_metadata(b"\x89PNG\r\n\x1a\nimg", "bill.png") == {"vendor": "Croma"}
    assert sent["reasoning"] == {"enabled": False}
    assert sent["max_tokens"] >= 8000

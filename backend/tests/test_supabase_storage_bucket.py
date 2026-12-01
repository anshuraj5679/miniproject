from __future__ import annotations

from types import SimpleNamespace

from app.services import object_storage
from app.services.object_storage import SupabaseObjectStore


def _response(status: int, text: str = "{}") -> SimpleNamespace:
    def raise_for_status() -> None:
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")

    return SimpleNamespace(status_code=status, text=text, is_success=200 <= status < 300, raise_for_status=raise_for_status)


def _store() -> SupabaseObjectStore:
    store = SupabaseObjectStore.__new__(SupabaseObjectStore)
    store.supabase_url, store.service_role_key, store.bucket = "https://p.supabase.co", "k", "documents"
    store.enabled, store.key_prefix = True, "documents"
    return store


def test_missing_bucket_is_created_private_and_upload_retried(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    uploads = iter([_response(400, '{"statusCode":"404","error":"Bucket not found"}'), _response(200)])

    def fake_post(url, **kwargs):
        calls.append((url, kwargs.get("json")))
        return _response(200) if url.endswith("/bucket") else next(uploads)

    monkeypatch.setattr(object_storage.httpx, "post", fake_post)
    result = _store().put_bytes(key="a/b.png", payload=b"x", filename="b.png")

    assert result is not None and result["storage_key"] == "a/b.png"
    assert [url.rsplit("/storage/v1", 1)[1] for url, _ in calls] == [
        "/object/documents/a/b.png", "/bucket", "/object/documents/a/b.png",
    ]
    assert calls[1][1] == {"id": "documents", "name": "documents", "public": False}


def test_other_upload_errors_do_not_create_buckets(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(object_storage.httpx, "post", lambda url, **kw: calls.append(url) or _response(403, "denied"))
    assert _store().put_bytes(key="a/b.png", payload=b"x", filename="b.png") is None
    assert len(calls) == 1


def test_service_registry_uses_configured_storage_provider(monkeypatch) -> None:
    from app.api.dependencies import ServiceRegistry
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "storage_provider", "supabase")
    assert isinstance(ServiceRegistry().object_store, SupabaseObjectStore)

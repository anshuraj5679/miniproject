"""Restore original bill files that were never saved to storage.

Bills uploaded while the storage bucket was missing were saved without their original file,
so "Open Source Invoice" could not work. Images that went through the async extraction queue
still have a copy in extraction_jobs.request_metadata.inline_image_base64; this script uploads
that copy and links it to the bill. Files from the synchronous upload path were never kept and
cannot be restored.

Usage (from backend/):  .venv\\Scripts\\python -m scripts.restore_source_files [--apply]
Without --apply it only reports what it would do. Safe to re-run.
"""

from __future__ import annotations

import argparse
import base64
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models import Document, ExtractionJob
from app.services.object_storage import get_object_store


def main() -> int:
    parser = argparse.ArgumentParser(description="Restore missing original bill files from extraction jobs")
    parser.add_argument("--apply", action="store_true", help="Upload files and update bills (default: dry run)")
    args = parser.parse_args()

    store = get_object_store()
    if not getattr(store, "enabled", False):
        print("Object storage is not configured (STORAGE_PROVIDER / Supabase keys); nothing to do.")
        return 1

    restored = missing = 0
    with SessionLocal() as db:
        for document in db.scalars(select(Document)).all():
            references = dict(document.references or {})
            if str(references.get("storage_key") or "").strip():
                continue
            job = db.scalars(
                select(ExtractionJob).where(ExtractionJob.document_id == document.id).limit(1)
            ).first()
            encoded = str(((job.request_metadata or {}) if job else {}).get("inline_image_base64") or "")
            if not encoded:
                missing += 1
                print(f"  {document.id}: no stored copy, cannot restore")
                continue
            filename = str(references.get("filename") or job.filename or "bill.png")
            if not args.apply:
                restored += 1
                print(f"  {document.id}: would restore {filename}")
                continue
            uploaded = store.put_bytes(
                key=store.build_object_key(filename=filename, source="image_ocr_async"),
                payload=base64.b64decode(encoded),
                filename=filename,
                content_type=job.content_type or None,
            )
            if not uploaded:
                print(f"  {document.id}: upload failed (see log); stopping")
                return 1
            document.references = {**references, **uploaded}
            db.commit()
            restored += 1
            print(f"  {document.id}: restored {filename}")

    verb = "Restored" if args.apply else "Can restore"
    print(f"{verb}: {restored}. Not recoverable: {missing}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

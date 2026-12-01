"""Create embeddings for chunks saved before vector search was enabled.

Usage (from backend/):  .venv\\Scripts\\python -m scripts.backfill_embeddings [--batch 50]
Requires migration 009 (chunks.embedding) and GOOGLE_GEMINI_API_KEY. Safe to re-run: only
chunks without an embedding are processed.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from types import SimpleNamespace

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text

from app.core.database import SessionLocal
from app.services import embeddings


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill chunk embeddings for vector search")
    parser.add_argument("--batch", type=int, default=50, help="Chunks per embedding request")
    args = parser.parse_args()

    with SessionLocal() as db:
        if not embeddings.vector_search_available(db):
            print("Vector search unavailable: apply sql/009_pgvector_hybrid_search.sql and set GOOGLE_GEMINI_API_KEY.")
            return 1
        rows = db.execute(
            text("SELECT id, content, summary, keywords FROM chunks WHERE embedding IS NULL ORDER BY created_at")
        ).all()
        print(f"{len(rows)} chunk(s) without an embedding")
        stored = 0
        for start in range(0, len(rows), max(1, args.batch)):
            batch = [
                SimpleNamespace(id=row.id, content=row.content, summary=row.summary or "", keywords=list(row.keywords or []))
                for row in rows[start : start + args.batch]
            ]
            count = embeddings.store_chunk_embeddings(db, batch)
            if count == 0:
                print(f"Batch starting at {start} failed (see log); stopping. Re-run to continue.")
                return 1
            stored += count
            print(f"  stored {stored}/{len(rows)}")
            time.sleep(1)  # stay well inside the Gemini free-tier rate limit
        remaining = db.execute(text("SELECT count(*) FROM chunks WHERE embedding IS NULL")).scalar_one()
        print(f"Done. Chunks still without an embedding: {remaining}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

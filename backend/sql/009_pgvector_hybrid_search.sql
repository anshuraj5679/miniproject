-- ============================================================
-- 009: pgvector semantic search for the chatbot (hybrid retrieval)
--
-- Adds a 768-dimension Gemini embedding to every chunk. The backend combines cosine
-- similarity over these vectors with the existing full-text (tsvector) ranking.
-- Chunks without an embedding remain searchable by keyword. Safe to re-run.
--
-- Run in Supabase Dashboard -> SQL Editor, then backfill existing chunks with:
--   cd backend && .venv\Scripts\python -m scripts.backfill_embeddings
-- ============================================================

-- Supabase keeps extensions in the "extensions" schema, which is on the default search_path.
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;

-- Must match EMBEDDING_DIMENSIONS in backend/app/services/embeddings.py.
ALTER TABLE public.chunks ADD COLUMN IF NOT EXISTS embedding extensions.vector(768);

-- HNSW index for fast cosine-similarity search (pgvector >= 0.5).
CREATE INDEX IF NOT EXISTS ix_chunks_embedding_hnsw
    ON public.chunks USING hnsw (embedding extensions.vector_cosine_ops);

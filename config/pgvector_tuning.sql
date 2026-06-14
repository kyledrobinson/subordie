-- ============================================================
-- SUBORDIE // pgvector_tuning.sql
-- Peak-performance settings for local Windows PostgreSQL 16 + pgvector.
-- Run as the subordie_db owner (psql -U postgres -d subordie_db -f pgvector_tuning.sql).
-- Safe to re-run.
-- ============================================================

-- 1) Extension --------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS vector;
SELECT extname, extversion FROM pg_extension WHERE extname = 'vector';

-- 2) Build the HNSW index FAST -------------------------------------------------
-- Index builds are bottlenecked by maintenance_work_mem and parallel workers.
-- These are SESSION settings; they only affect the build you run next.
SET maintenance_work_mem = '1GB';          -- give the builder room (lower if RAM-tight)
SET max_parallel_maintenance_workers = 4;  -- parallelize the build

-- Rebuild the index with explicit, tuned parameters.
-- m              = neighbors per node (higher = better recall, bigger index)
-- ef_construction = build-time candidate list (higher = better quality, slower build)
DROP INDEX IF EXISTS idx_creator_embedding;
CREATE INDEX idx_creator_embedding
    ON creator_intelligence
    USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 128);

-- Supporting btree indexes for the hybrid/filtered queries.
CREATE INDEX IF NOT EXISTS idx_creator_youtube_id ON creator_intelligence(youtube_channel_id);
CREATE INDEX IF NOT EXISTS idx_creator_source     ON creator_intelligence(source);
CREATE INDEX IF NOT EXISTS idx_membership_channel ON playlist_memberships(channel_name);
CREATE INDEX IF NOT EXISTS idx_queue_created      ON daily_watch_queue(created_at DESC);

-- 3) Refresh planner statistics ----------------------------------------------
ANALYZE creator_intelligence;
ANALYZE playlist_memberships;

-- 4) Query-time recall knob ---------------------------------------------------
-- ef_search controls the search candidate list at QUERY time.
-- Higher = better recall, slower. Set per-session (the app does SET hnsw.ef_search).
-- To make it the default for ALL sessions on this database, uncomment:
-- ALTER DATABASE subordie_db SET hnsw.ef_search = 60;

-- 5) Sanity checks ------------------------------------------------------------
-- Confirm the index is actually used (look for "Index Scan using idx_creator_embedding").
-- Replace the literal with any real 384-dim vector or run from the app.
-- EXPLAIN ANALYZE
-- SELECT channel_name, embedding <=> (SELECT embedding FROM creator_intelligence LIMIT 1) AS d
-- FROM creator_intelligence
-- ORDER BY embedding <=> (SELECT embedding FROM creator_intelligence LIMIT 1)
-- LIMIT 10;

-- Index size / row count overview.
SELECT
    (SELECT COUNT(*) FROM creator_intelligence)                  AS channels,
    pg_size_pretty(pg_relation_size('idx_creator_embedding'))    AS hnsw_index_size,
    pg_size_pretty(pg_total_relation_size('creator_intelligence')) AS table_total_size;

-- ============================================================
-- MAINTENANCE NOTES
-- ============================================================
-- * After a large bulk insert (e.g. a big @FunDumb sync), run:
--       ANALYZE creator_intelligence;
--   HNSW updates incrementally, so a full REINDEX is rarely needed.
-- * Embeddings are L2-normalized in the app, so cosine distance (<=>) is exact.
-- * If recall feels low, raise ef_search (e.g. 100). If queries feel slow, lower it.
-- * Keep all 384-dim vectors normalized and consistent — never mix raw + normalized.

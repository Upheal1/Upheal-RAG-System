-- 014: Columns and tables the services already write to but no migration created.

-- SupabaseSyncHook.insert_row() sets `version` on every row for optimistic locking.
-- Without the column, PostgREST rejects the insert.
ALTER TABLE clinical_tasks       ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE assessment_responses ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE roadmaps             ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE roadmap_tasks        ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE interaction_logs     ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;

-- Backs /api/journal (services/journal/service.py).
CREATE TABLE IF NOT EXISTS journal_entries (
    id          UUID        NOT NULL DEFAULT gen_random_uuid(),
    user_id     UUID        NOT NULL,
    title       TEXT        NOT NULL,
    content     TEXT        NOT NULL,
    mood        TEXT,
    mood_rating INTEGER     CHECK (mood_rating BETWEEN 1 AND 10),
    tags        JSONB,
    is_archived BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (id),
    CONSTRAINT fk_journal_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_journal_entries_user_created
    ON journal_entries(user_id, created_at DESC);

ALTER TABLE journal_entries ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users can access own journal entries" ON journal_entries;
CREATE POLICY "Users can access own journal entries"
  ON journal_entries FOR ALL
  TO authenticated
  USING (auth.uid() = user_id)
  WITH CHECK (auth.uid() = user_id);

COMMENT ON TABLE journal_entries IS 'Private user journal: free text, mood and tags. Archived rather than deleted.';

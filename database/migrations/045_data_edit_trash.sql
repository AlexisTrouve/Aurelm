-- Migration 045: agent data editing — the trash (corbeille) + a GM lock on entity relations.
--
-- trash_items: every delete made through the agent's deleteData tool lands here
-- instead of being lost. One row = one delete = a SNAPSHOT of the deleted row AND of
-- everything its FK cascade took down with it (aliases, mentions, notes, options...),
-- plus the ON DELETE SET NULL links it cut (e.g. map_cells.entity_id). restoreData
-- re-inserts the snapshot with the ORIGINAL ids (AUTOINCREMENT never reuses an id),
-- so every link survives the round trip. payload JSON:
--   {"rows":  [{"table": "...", "row": {col: value, ...}}, ...],   -- parents first
--    "nulls": [{"table": "...", "key": {pk: value}, "column": "...", "value": ...}]}
-- restored_at NULL = still in the trash.
CREATE TABLE IF NOT EXISTS trash_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,              -- entity | alias | entityRelation | subject | note | civRelation | civAlias
    label       TEXT NOT NULL,              -- human-readable, e.g. "Entité « Argile Vivante » (Confluence)"
    root_table  TEXT NOT NULL,
    payload     TEXT NOT NULL,
    reason      TEXT,
    deleted_by  TEXT NOT NULL DEFAULT 'agent',
    deleted_at  TEXT NOT NULL DEFAULT (datetime('now')),
    restored_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_trash_items_pending ON trash_items(restored_at, deleted_at);

-- entity_relations had no lock: the profiler DELETES and re-creates the relations of
-- every entity it re-profiles, so a relation the GM (or the agent on his behalf)
-- created or corrected vanished at the next sync. gm_lock = 1 -> the pipeline never
-- deletes nor duplicates it (entity_profiler._resolve_and_insert_relations).
ALTER TABLE entity_relations ADD COLUMN gm_lock INTEGER NOT NULL DEFAULT 0;

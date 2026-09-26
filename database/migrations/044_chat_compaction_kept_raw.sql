-- Migration 044: how many recent messages a compaction block left RAW.
-- WHY: compaction is rolling (each block folds in the previous summary + every
-- message leaving the raw window). To know which messages a block already covers,
-- the history must know how many messages that compaction kept raw. Automatic
-- compactions keep a fixed window, but a MANUAL one ("Compacter") shrinks it so
-- the tail stays <= half of the conversation — so it has to be stored, not assumed.
-- Nullable, no default: blocks written before this migration (<= 0.2.5, incl. the
-- legacy 'resume' blocks) read as NULL and fall back to the old fixed window (10).

ALTER TABLE chat_messages ADD COLUMN compaction_kept_raw INTEGER;

-- Optional, disposable acceleration for the existing evidence warehouse.
CREATE TABLE IF NOT EXISTS prompt_vectors (
  prompt_uid TEXT PRIMARY KEY REFERENCES prompts(prompt_uid) ON DELETE CASCADE,
  recipe TEXT NOT NULL,
  vectors BLOB NOT NULL CHECK (length(vectors) > 0)
) WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS prompt_vectors_update AFTER UPDATE ON prompts
WHEN old.prompt_text IS NOT new.prompt_text OR old.title IS NOT new.title
  OR old.source IS NOT new.source OR old.role IS NOT new.role
  OR old.conversation_id IS NOT new.conversation_id
  OR (old.source='chatgpt' AND old.metadata_json IS NOT new.metadata_json)
BEGIN
  DELETE FROM prompt_vectors WHERE prompt_uid=old.prompt_uid;
END;

-- Also protect the derived cache when an external SQLite session omits foreign_keys.
CREATE TRIGGER IF NOT EXISTS prompt_vectors_delete AFTER DELETE ON prompts BEGIN
  DELETE FROM prompt_vectors WHERE prompt_uid=old.prompt_uid;
END;

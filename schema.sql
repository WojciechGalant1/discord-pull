-- discord-pull state (Cloudflare D1)
-- sources: lista z /add /remove
-- meta: posted (JSON array), rotation, schedule, repository

CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL CHECK (type IN ('reddit', 'user', 'redgifs')),
  name TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  channel_name TEXT NOT NULL DEFAULT '',
  UNIQUE (type, name, channel_id)
);

CREATE INDEX IF NOT EXISTS sources_by_channel ON sources (channel_id);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- meta.version (JSON number) — optimistic concurrency dla PUT /state z bota
-- meta.posted / rotation / schedule / repository — jak dotąd

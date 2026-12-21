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
-- meta.posted / rotation / schedule / repository — jak dotąd (compat / cache)

-- ========== Trwały indeks dedupu (media ≠ operations ≠ publications) ==========

CREATE TABLE IF NOT EXISTS media (
  media_id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  duration REAL,
  width INTEGER,
  height INTEGER
);

CREATE TABLE IF NOT EXISTS operations (
  operation_id TEXT PRIMARY KEY,
  media_id TEXT,
  request_hash TEXT NOT NULL,
  channel_id TEXT,
  status TEXT NOT NULL CHECK (status IN (
    'pending', 'publishing', 'published', 'uncertain', 'released'
  )),
  claimed_by TEXT,
  discord_nonce TEXT,
  discord_message_id TEXT,
  send_started_at INTEGER,
  reconcile_attempts INTEGER NOT NULL DEFAULT 0,
  last_reconcile_at INTEGER,
  next_reconcile_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS operations_by_status ON operations (status, updated_at);
CREATE INDEX IF NOT EXISTS operations_by_channel ON operations (channel_id, status);
CREATE INDEX IF NOT EXISTS operations_by_media ON operations (media_id, status);

CREATE TABLE IF NOT EXISTS exact_fingerprints (
  fingerprint_id INTEGER PRIMARY KEY AUTOINCREMENT,
  media_id TEXT NOT NULL,
  type TEXT NOT NULL,
  value TEXT NOT NULL,
  key_strength TEXT NOT NULL DEFAULT 'strong' CHECK (key_strength IN ('strong', 'weak')),
  algo TEXT NOT NULL DEFAULT '',
  claim_operation_id TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE (type, value)
);

CREATE INDEX IF NOT EXISTS exact_fp_by_media ON exact_fingerprints (media_id);
CREATE INDEX IF NOT EXISTS exact_fp_by_claim ON exact_fingerprints (claim_operation_id);

CREATE TABLE IF NOT EXISTS perceptual_fingerprints (
  fingerprint_id INTEGER PRIMARY KEY AUTOINCREMENT,
  media_id TEXT NOT NULL,
  type TEXT NOT NULL,
  value TEXT NOT NULL,
  algo TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS perc_fp_by_algo_value ON perceptual_fingerprints (algo, type, value);
CREATE INDEX IF NOT EXISTS perc_fp_by_media ON perceptual_fingerprints (media_id, algo);
CREATE INDEX IF NOT EXISTS perc_fp_updated ON perceptual_fingerprints (type, algo, updated_at);
CREATE INDEX IF NOT EXISTS perc_fp_by_type_algo_id ON perceptual_fingerprints (type, algo, fingerprint_id);

CREATE TABLE IF NOT EXISTS vhash_frame (
  media_id TEXT NOT NULL,
  frame_idx INTEGER NOT NULL,
  hash TEXT NOT NULL,
  algo TEXT NOT NULL,
  timestamp_ms INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (media_id, algo, frame_idx)
);

CREATE INDEX IF NOT EXISTS vhash_by_algo_hash ON vhash_frame (algo, hash);

CREATE TABLE IF NOT EXISTS publications (
  channel_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  media_id TEXT,
  operation_id TEXT,
  published_at INTEGER NOT NULL,
  source_label TEXT NOT NULL DEFAULT '',
  seed_status TEXT CHECK (seed_status IN ('complete', 'partial', 'unavailable') OR seed_status IS NULL),
  seeded_at INTEGER,
  PRIMARY KEY (channel_id, message_id)
);

CREATE INDEX IF NOT EXISTS publications_by_media ON publications (media_id, published_at);

CREATE TABLE IF NOT EXISTS channel_leases (
  channel_id TEXT PRIMARY KEY,
  lease_owner TEXT NOT NULL,
  lease_until INTEGER NOT NULL,
  lease_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  operation_id TEXT,
  media_id TEXT,
  channel_id TEXT,
  algo_version TEXT,
  decision_tier TEXT,
  decision TEXT NOT NULL,
  reject_reason TEXT,
  nearest_type TEXT,
  nearest_value TEXT,
  distance INTEGER,
  candidate_count INTEGER,
  processing_ms INTEGER,
  created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS decisions_by_created ON decisions (created_at);
CREATE INDEX IF NOT EXISTS decisions_by_decision ON decisions (decision, created_at);

CREATE TABLE IF NOT EXISTS dedup_labels (
  a_key TEXT NOT NULL,
  b_key TEXT NOT NULL,
  label TEXT NOT NULL CHECK (label IN ('duplicate', 'not_duplicate', 'unsure')),
  algo_version TEXT NOT NULL DEFAULT '',
  reviewed_at INTEGER NOT NULL,
  reviewer TEXT,
  PRIMARY KEY (a_key, b_key, algo_version)
);

CREATE TABLE IF NOT EXISTS seed_cursors (
  channel_id TEXT PRIMARY KEY,
  before_message_id TEXT,
  updated_at INTEGER NOT NULL
);

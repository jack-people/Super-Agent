-- Historical reference file: the authoritative DDL is embedded in
-- super_agent/infrastructure/postgres_store.py and applied up to schema version 6.
-- PostgreSQL 19 schema for Super-agent V0.2.
-- The same idempotent DDL is applied automatically by PostgresStore on first connection.

CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  external_id TEXT NOT NULL,
  repository TEXT NOT NULL,
  payload TEXT NOT NULL,
  decision TEXT NOT NULL,
  reason TEXT NOT NULL,
  task_id TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(source, external_id)
);

CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  event_id TEXT NOT NULL REFERENCES events(id),
  repository TEXT NOT NULL,
  actor TEXT NOT NULL,
  title TEXT NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 0,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  result TEXT,
  error TEXT,
  workspace TEXT
);
CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(status, created_at);

CREATE TABLE IF NOT EXISTS logs (
  seq BIGSERIAL PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  at TEXT NOT NULL,
  level TEXT NOT NULL,
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_logs ON logs(task_id, seq);

CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY,
  external_key TEXT UNIQUE,
  title TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY REFERENCES tasks(id),
  thread_id TEXT NOT NULL REFERENCES threads(id),
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_thread ON tickets(thread_id, created_at);

CREATE TABLE IF NOT EXISTS thread_events (
  seq BIGSERIAL PRIMARY KEY,
  thread_id TEXT NOT NULL REFERENCES threads(id),
  event_id TEXT NOT NULL REFERENCES events(id),
  kind TEXT NOT NULL,
  received_at TEXT NOT NULL,
  UNIQUE(thread_id, event_id)
);
CREATE INDEX IF NOT EXISTS thread_events_order ON thread_events(thread_id, seq);

CREATE TABLE IF NOT EXISTS mandates (
  id TEXT PRIMARY KEY,
  ticket_id TEXT NOT NULL REFERENCES tickets(id),
  scope TEXT NOT NULL,
  permissions_json TEXT NOT NULL,
  expires_at TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
  id TEXT PRIMARY KEY,
  ticket_id TEXT NOT NULL REFERENCES tickets(id),
  executor_type TEXT NOT NULL,
  worker_id TEXT NOT NULL,
  session_id TEXT,
  status TEXT NOT NULL,
  attempt_no INTEGER NOT NULL,
  started_at TEXT NOT NULL,
  heartbeat_at TEXT NOT NULL,
  ended_at TEXT,
  error TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS assignments_ticket ON assignments(ticket_id, created_at);
CREATE INDEX IF NOT EXISTS assignments_running ON assignments(status, heartbeat_at);

CREATE TABLE IF NOT EXISTS assignment_attempts (
  id TEXT PRIMARY KEY,
  assignment_id TEXT NOT NULL REFERENCES assignments(id),
  attempt_no INTEGER NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  status TEXT NOT NULL,
  error TEXT
);

CREATE TABLE IF NOT EXISTS subscriptions (
  id TEXT PRIMARY KEY,
  thread_id TEXT NOT NULL REFERENCES threads(id),
  assignment_id TEXT NOT NULL REFERENCES assignments(id),
  event_filter TEXT NOT NULL,
  status TEXT NOT NULL,
  last_event_seq BIGINT NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(assignment_id)
);

CREATE TABLE IF NOT EXISTS evaluations (
  id TEXT PRIMARY KEY,
  trigger_id TEXT NOT NULL REFERENCES events(id),
  thread_id TEXT,
  decision TEXT NOT NULL,
  reason TEXT NOT NULL,
  model TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
  id TEXT PRIMARY KEY,
  topic TEXT NOT NULL,
  aggregate_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  published_at TEXT
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(status, created_at);

CREATE TABLE IF NOT EXISTS artifacts (
  id TEXT PRIMARY KEY,
  ticket_id TEXT NOT NULL REFERENCES tickets(id),
  assignment_id TEXT,
  uri TEXT NOT NULL,
  sha256 TEXT,
  kind TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rsi_metrics (
  id TEXT PRIMARY KEY,
  generated_at TEXT NOT NULL,
  metrics_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rsi_experiments (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  hypothesis TEXT NOT NULL,
  baseline_version TEXT NOT NULL,
  variant_json TEXT NOT NULL,
  baseline_metrics_json TEXT,
  variant_metrics_json TEXT,
  evaluation_notes TEXT,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS super_agent_schema_migrations (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);

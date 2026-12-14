-- Real core-v1.5.14 jobs.db schema snapshot (schema_version = 1; pre-v2.0.0)
-- Derived verbatim from tag `core-v1.5.14` (commit 5f6b562) jobs/db.py MIGRATIONS[0].
CREATE TABLE schema_version (version INTEGER NOT NULL);

CREATE TABLE jobs (
    job_id           TEXT PRIMARY KEY,
    schema_version   INTEGER NOT NULL DEFAULT 1,
    kind             TEXT NOT NULL,
    state            TEXT NOT NULL DEFAULT 'queued',
    stage            TEXT NOT NULL DEFAULT 'queued',
    progress         REAL NOT NULL DEFAULT 0.0,
    payload_json     TEXT NOT NULL DEFAULT '{}',
    idempotency_key  TEXT,
    result_ref       TEXT,
    result_kind      TEXT,
    error_json       TEXT,
    attempt          INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 3,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    lease_owner      TEXT,
    lease_expires_at REAL,
    heartbeat_at     REAL,
    created_at       REAL NOT NULL,
    started_at       REAL,
    finished_at      REAL,
    not_before       REAL NOT NULL DEFAULT 0,
    CHECK (state IN ('queued','running','cancelling','succeeded','failed','cancelled')),
    CHECK (progress >= 0.0 AND progress <= 1.0)
);
CREATE UNIQUE INDEX idx_jobs_idempotency
    ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX idx_jobs_claimable ON jobs(state, not_before);
CREATE INDEX idx_jobs_lease ON jobs(state, lease_expires_at);

CREATE TABLE job_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    at          REAL NOT NULL,
    kind        TEXT NOT NULL,
    stage       TEXT,
    progress    REAL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (job_id, seq)
);
CREATE INDEX idx_job_events_job ON job_events(job_id, seq);

CREATE TRIGGER jobs_no_resurrection
BEFORE UPDATE OF state ON jobs
FOR EACH ROW
WHEN OLD.state IN ('succeeded','failed','cancelled')
 AND NEW.state <> OLD.state
BEGIN
    SELECT RAISE(ABORT, 'jobs.terminal_state_is_final');
END;

INSERT INTO schema_version (version) VALUES (1);

INSERT INTO jobs (job_id, kind, state, stage, progress, lease_owner, lease_expires_at, created_at) VALUES
    ('job-live-q', 'finalize_live', 'queued', 'queued', 0.0, NULL, NULL, 1000.0),
    ('job-live-r', 'finalize_live', 'running', 'transcribing', 0.5, 'host:123:abc', 2000.0, 1000.0),
    ('job-watch-ok', 'watch_video', 'queued', 'queued', 0.0, NULL, NULL, 1000.0);

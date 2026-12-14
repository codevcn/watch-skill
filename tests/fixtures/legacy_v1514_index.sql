-- Real core-v1.5.14 index.db schema snapshot (schema_version = 10; pre-v2.0.0)
-- Derived verbatim from tag `core-v1.5.14` (commit 5f6b562) index/db.py MIGRATIONS[:10].
PRAGMA foreign_keys = OFF;

CREATE TABLE schema_version (version INTEGER NOT NULL);

CREATE TABLE assets (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE revisions (
    id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    content_digest TEXT NOT NULL UNIQUE,
    digest_algorithm TEXT NOT NULL DEFAULT 'sha256',
    digest_source TEXT NOT NULL DEFAULT 'content',
    fingerprint_json TEXT NOT NULL DEFAULT '{}',
    origin_json TEXT NOT NULL DEFAULT '{}',
    acquired_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_revisions_asset ON revisions(asset_id);

CREATE TABLE source_aliases (
    id TEXT PRIMARY KEY,
    alias TEXT NOT NULL,
    normalized TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    asset_id TEXT REFERENCES assets(id) ON DELETE SET NULL,
    revision_id TEXT REFERENCES revisions(id) ON DELETE SET NULL,
    fingerprint_json TEXT NOT NULL DEFAULT '{}',
    policy TEXT NOT NULL DEFAULT 'revalidate',
    checked_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_source_aliases_asset ON source_aliases(asset_id);

CREATE TABLE video_aliases (
    alias_video_id TEXT PRIMARY KEY,
    video_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'legacy',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE videos (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    title TEXT,
    uploader TEXT,
    duration_seconds REAL NOT NULL DEFAULT 0,
    width INTEGER,
    height INTEGER,
    transcript_source TEXT,
    frames_dir TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_analyzed_at TEXT NOT NULL DEFAULT (datetime('now')),
    asset_id TEXT,
    revision_id TEXT,
    content_digest TEXT,
    superseded_at TEXT
);
CREATE INDEX idx_videos_revision ON videos(revision_id);
CREATE INDEX idx_videos_digest ON videos(content_digest);
CREATE INDEX idx_videos_source ON videos(source);

CREATE TABLE segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    start REAL NOT NULL,
    end REAL NOT NULL,
    text TEXT NOT NULL,
    words_json TEXT
);
CREATE INDEX idx_segments_video ON segments(video_id, start);

CREATE TABLE scenes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    scene_id INTEGER NOT NULL,
    timestamp REAL NOT NULL,
    frame_path TEXT NOT NULL,
    phash TEXT,
    reason TEXT,
    description TEXT
);
CREATE INDEX idx_scenes_video ON scenes(video_id, timestamp);

CREATE TABLE ocr_blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    scene_row_id INTEGER REFERENCES scenes(id) ON DELETE CASCADE,
    timestamp REAL NOT NULL,
    text TEXT NOT NULL,
    x1 REAL,
    y1 REAL,
    x2 REAL,
    y2 REAL,
    confidence REAL
);
CREATE INDEX idx_ocr_video ON ocr_blocks(video_id, timestamp);

CREATE TABLE embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    timestamp REAL,
    text TEXT NOT NULL,
    vector BLOB NOT NULL,
    dim INTEGER NOT NULL
);
CREATE INDEX idx_embeddings_video ON embeddings(video_id);

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE VIRTUAL TABLE fts USING fts5(
    text UNINDEXED,
    text_norm,
    video_id UNINDEXED,
    kind UNINDEXED,
    ref_id UNINDEXED,
    timestamp UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2 categories 'L* N* Co Mn Mc'"
);

CREATE TABLE answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    question TEXT NOT NULL,
    question_norm TEXT NOT NULL,
    embedding BLOB,
    dim INTEGER,
    answer_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    engine_schema TEXT
);
CREATE INDEX idx_answers_video ON answers(video_id);

CREATE TABLE notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    timestamp REAL,
    end_timestamp REAL,
    weight REAL NOT NULL DEFAULT 1.0,
    vector BLOB,
    dim INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_notes_video ON notes(video_id, kind);

CREATE VIRTUAL TABLE notes_fts USING fts5(
    text UNINDEXED,
    text_norm,
    video_id UNINDEXED,
    note_id UNINDEXED,
    kind UNINDEXED,
    timestamp UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2 categories 'L* N* Co Mn Mc'"
);

CREATE TABLE library_answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,
    question_norm TEXT NOT NULL,
    embedding BLOB,
    dim INTEGER,
    answer_json TEXT NOT NULL,
    library_stamp TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_library_answers_norm ON library_answers(question_norm);

INSERT INTO schema_version (version) VALUES
    (1), (2), (3), (4), (5), (6), (7), (8), (9), (10);

-- Legacy v1.5.14 sentinel evidence rows
INSERT INTO assets (id) VALUES ('asset_sentinel_v1514');
INSERT INTO revisions (id, asset_id, content_digest, digest_source, origin_json)
VALUES ('rev_sentinel_v1514', 'asset_sentinel_v1514', 'legacy:sentinel_vid', 'legacy', '{"version":"1.5.14"}');
INSERT INTO videos (
    id, source, title, duration_seconds, width, height, transcript_source,
    frames_dir, asset_id, revision_id, content_digest
) VALUES (
    'sentinel_vid', 'C:/legacy/sentinel.mp4', 'Legacy Sentinel Video', 12.5, 640, 360,
    'whisper', '__SENTINEL_FRAMES_DIR__', 'asset_sentinel_v1514', 'rev_sentinel_v1514', 'legacy:sentinel_vid'
);
INSERT INTO source_aliases (id, alias, normalized, kind, asset_id, revision_id)
VALUES ('alias_sentinel_v1514', 'C:/legacy/sentinel.mp4', 'c:/legacy/sentinel.mp4', 'local', 'asset_sentinel_v1514', 'rev_sentinel_v1514');
INSERT INTO segments (id, video_id, start, end, text)
VALUES (1, 'sentinel_vid', 0.0, 4.0, 'legacy v1514 checkout baseline transcript');
INSERT INTO scenes (id, video_id, scene_id, timestamp, frame_path, phash, reason)
VALUES (1, 'sentinel_vid', 0, 2.0, '__SENTINEL_FRAMES_DIR__/f0.jpg', '0000000000000000', 'scene-start');
INSERT INTO ocr_blocks (id, video_id, scene_row_id, timestamp, text, x1, y1, x2, y2, confidence)
VALUES (1, 'sentinel_vid', 1, 2.0, 'LEGACY HUD V1514', 0.0, 0.0, 1.0, 1.0, 0.96);
INSERT INTO fts (text, text_norm, video_id, kind, ref_id, timestamp) VALUES
    ('legacy v1514 checkout baseline transcript', 'legacy v1514 checkout baseline transcript', 'sentinel_vid', 'segment', 1, 0.0),
    ('LEGACY HUD V1514', 'legacy hud v1514', 'sentinel_vid', 'ocr', 1, 2.0);
INSERT INTO answers (video_id, question, question_norm, answer_json, engine_schema)
VALUES ('sentinel_vid', 'what legacy baseline?', 'what legacy baseline', '{"text":"legacy"}', 'v1.5.14');
INSERT INTO notes (id, video_id, kind, text, timestamp)
VALUES (1, 'sentinel_vid', 'claim', 'legacy note preserved across v2 upgrade', 2.0);
INSERT INTO notes_fts (text, text_norm, video_id, note_id, kind, timestamp)
VALUES ('legacy note preserved across v2 upgrade', 'legacy note preserved across v2 upgrade', 'sentinel_vid', 1, 'claim', 2.0);

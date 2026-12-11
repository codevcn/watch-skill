"""Forward migration tests from v1.5.14 databases (index v10, jobs v1) to current schemas."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from watch_skill.index.db import MIGRATIONS as INDEX_MIGRATIONS
from watch_skill.index.db import connect as connect_index
from watch_skill.index.db import schema_version as index_schema_version
from watch_skill.jobs.db import MIGRATIONS as JOB_MIGRATIONS
from watch_skill.jobs.db import connect as connect_jobs
from watch_skill.jobs.db import schema_version as job_schema_version


def _build_v1514_index_db(path: Path) -> None:
    """Create a realistic v1.5.14 index.db stopped at schema v10."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        for version, migration in enumerate(INDEX_MIGRATIONS[:10], start=1):
            with conn:
                if callable(migration):
                    migration(conn)
                else:
                    conn.executescript(migration)
                conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
    finally:
        conn.execute("PRAGMA foreign_keys = ON")

    with conn:
        conn.execute("INSERT INTO assets (id) VALUES ('asset_1')")
        conn.execute(
            "INSERT INTO revisions (id, asset_id, content_digest, digest_source) "
            "VALUES ('rev_1', 'asset_1', 'sha256:deadbeef', 'content')"
        )
        conn.execute(
            "INSERT INTO videos (id, source, title, duration_seconds, frames_dir, asset_id, revision_id, content_digest) "
            "VALUES ('vid_v1514', 'C:/clips/legacy.mp4', 'Legacy v1.5.14', 42.0, '/frames/vid_v1514', "
            "'asset_1', 'rev_1', 'sha256:deadbeef')"
        )
        conn.execute(
            "INSERT INTO source_aliases (id, alias, normalized, kind, asset_id, revision_id) "
            "VALUES ('alias_1', 'C:/clips/legacy.mp4', 'c:/clips/legacy.mp4', 'local', 'asset_1', 'rev_1')"
        )
        conn.execute(
            "INSERT INTO segments (video_id, start, end, text) VALUES ('vid_v1514', 0.0, 4.0, 'hello legacy world')"
        )
        cur = conn.execute(
            "INSERT INTO scenes (video_id, scene_id, timestamp, frame_path, phash, reason) "
            "VALUES ('vid_v1514', 0, 2.0, '/frames/vid_v1514/frame_0001.jpg', '0000', 'scene-start')"
        )
        conn.execute(
            "INSERT INTO ocr_blocks (video_id, scene_row_id, timestamp, text, x1, y1, x2, y2, confidence) "
            "VALUES ('vid_v1514', ?, 2.0, 'LEGACY HUD', 0, 0, 1, 1, 0.95)",
            (cur.lastrowid,),
        )
        conn.execute(
            "INSERT INTO answers (video_id, question, question_norm, answer_json, engine_schema) "
            "VALUES ('vid_v1514', 'what?', 'what', '{}', 'v1.5.14')"
        )
        conn.execute(
            "INSERT INTO notes (video_id, kind, text, timestamp) VALUES ('vid_v1514', 'claim', 'legacy note', 2.0)"
        )
    assert index_schema_version(conn) == 10
    conn.close()


def _build_v1514_jobs_db(path: Path) -> None:
    """Create a realistic v1.5.14 jobs.db stopped at schema v1 with legacy finalize_live rows."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    with conn:
        first = JOB_MIGRATIONS[0]
        assert isinstance(first, str)
        conn.executescript(first)
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")
        conn.execute(
            "INSERT INTO jobs (job_id, kind, state, stage, progress, lease_owner, lease_expires_at, created_at) "
            "VALUES ('job-live-q', 'finalize_live', 'queued', 'queued', 0.0, NULL, NULL, 1000.0)"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, kind, state, stage, progress, lease_owner, lease_expires_at, created_at) "
            "VALUES ('job-live-r', 'finalize_live', 'running', 'transcribing', 0.5, 'host:123:abc', 2000.0, 1000.0)"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, kind, state, stage, progress, lease_owner, lease_expires_at, created_at) "
            "VALUES ('job-watch-ok', 'watch_video', 'queued', 'queued', 0.0, NULL, NULL, 1000.0)"
        )
    assert job_schema_version(conn) == 1
    conn.close()


def test_v1514_index_upgrades_to_latest_preserving_data_and_integrity(tmp_path: Path) -> None:
    db_path = tmp_path / "index.db"
    _build_v1514_index_db(db_path)

    conn = connect_index(db_path)
    try:
        assert index_schema_version(conn) == len(INDEX_MIGRATIONS)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        cols = {row["name"] for row in conn.execute("PRAGMA table_info(videos)").fetchall()}
        assert {"fps", "codec", "coverage_json"}.issubset(cols)

        vid = conn.execute("SELECT * FROM videos WHERE id = 'vid_v1514'").fetchone()
        assert vid is not None
        assert vid["title"] == "Legacy v1.5.14"
        assert vid["fps"] is None and vid["codec"] is None and vid["coverage_json"] is None
        assert conn.execute("SELECT COUNT(*) AS n FROM segments WHERE video_id = 'vid_v1514'").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM ocr_blocks WHERE video_id = 'vid_v1514'").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM notes WHERE video_id = 'vid_v1514'").fetchone()["n"] == 1
    finally:
        conn.close()


def test_v1514_jobs_upgrades_settling_legacy_live_rows_idempotently(tmp_path: Path, monkeypatch) -> None:
    from watch_skill import config

    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path))
    config.reset_settings()
    _build_v1514_jobs_db(tmp_path / "jobs.db")

    conn = connect_jobs()
    try:
        assert job_schema_version(conn) == len(JOB_MIGRATIONS)
        rows = {
            r["job_id"]: r
            for r in conn.execute("SELECT job_id, state, lease_owner, error_json FROM jobs").fetchall()
        }
        for live_id in ("job-live-q", "job-live-r"):
            assert rows[live_id]["state"] == "failed"
            assert rows[live_id]["lease_owner"] is None
            err = json.loads(rows[live_id]["error_json"])
            assert err["error"] == "jobs.legacy_removed"
        assert rows["job-watch-ok"]["state"] == "queued"
    finally:
        conn.close()

    # Re-connecting is idempotent and preserves settled state.
    conn2 = connect_jobs()
    try:
        assert job_schema_version(conn2) == len(JOB_MIGRATIONS)
        assert conn2.execute("SELECT state FROM jobs WHERE job_id = 'job-watch-ok'").fetchone()["state"] == "queued"
    finally:
        conn2.close()

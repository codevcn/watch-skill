"""M4 verification tests: storage defaults, full inventory, locking, quota, cleanup guards, and legacy job migration."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from watch_skill import config
from watch_skill.errors import WatchSkillError
from watch_skill.health import clean, doctor, storage
from watch_skill.jobs import db as jobs_db
from watch_skill.jobs import store as jobs_store
from watch_skill.jobs import worker as jobs_worker
from watch_skill.jobs.types import JobState
from watch_skill.surfaces.api.app import create_app
from watch_skill.surfaces.cli.main import app as cli_app
from watch_skill.surfaces.mcp import server as mcp_server


def test_storage_defaults_and_user_env_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("WATCHSKILL_CACHE_MAX_BYTES", raising=False)
    monkeypatch.delenv("WATCHSKILL_DATA_MAX_BYTES", raising=False)
    monkeypatch.delenv("WATCHSKILL_GLOBAL_ENV_FILE", raising=False)
    monkeypatch.setenv("WATCHSKILL_GLOBAL_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.chdir(tmp_path)
    config.reset_settings()

    s = config.get_settings()
    assert s.cache_max_bytes == 4 * 1024**3
    assert s.data_max_bytes == 10 * 1024**3
    assert s.data_warn_ratio == 0.8
    assert s.min_free_bytes == 2 * 1024**3
    assert s.temp_ttl_seconds == 86400
    assert s.auto_evict_indexed is False

    # User .env override is never clobbered.
    env_file = tmp_path / "user.env"
    env_file.write_text("WATCHSKILL_CACHE_MAX_BYTES=123456\n", encoding="utf-8")
    monkeypatch.setenv("WATCHSKILL_GLOBAL_ENV_FILE", str(env_file))
    config.reset_settings()
    assert config.get_settings().cache_max_bytes == 123456


def test_complete_inventory_and_stats_surfaces(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(1024 * 1024))
    monkeypatch.setenv("WATCHSKILL_DATA_WARN_RATIO", "0.5")
    config.reset_settings()

    # Populate every category in <data_dir>.
    for sub, payload in [
        ("frames/vid1/f.jpg", b"a" * 1000),
        ("cache/abc/media.mp4", b"b" * 2000),
        ("tmp/old_dir/temp.bin", b"c" * 3000),
        ("models/ocr/m.onnx", b"d" * 4000),
        ("logs/run.log", b"e" * 500),
        ("exports/view.html", b"f" * 600),
        ("workspace/legacy.txt", b"g" * 700),
        ("misc/other.dat", b"h" * 800),
    ]:
        p = data_dir / sub
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)

    from watch_skill.index.db import connect

    conn = connect()
    conn.close()
    jobs_store.list_jobs()  # initialize jobs.db

    inv = storage.collect_storage_inventory()
    for key in ("index_db", "jobs_db", "frames", "cache", "tmp", "models", "logs", "exports", "legacy", "other"):
        assert inv.categories[key] > 0, f"missing bytes for {key}"
    assert inv.total_bytes == sum(inv.categories.values())

    # CLI stats --disk --json
    runner = CliRunner()
    res = runner.invoke(cli_app, ["stats", "--disk", "--json"])
    assert res.exit_code == 0
    cli_data = json.loads(res.stdout)
    assert "storage" in cli_data
    for cat in ("frames", "cache", "tmp", "models", "exports", "legacy", "other"):
        assert cli_data["storage"]["categories"][cat] == inv.categories[cat]

    # MCP stats(disk=True)
    mcp_out = mcp_server.stats(disk=True)
    assert "data dir total" in mcp_out
    assert "categories" in mcp_out

    # REST GET /v1/stats?disk=true
    client = TestClient(create_app())
    r = client.get("/v1/stats", params={"disk": "true"})
    assert r.status_code == 200
    assert r.json()["storage"]["categories"]["cache"] == inv.categories["cache"]


def test_quota_reservation_autocleans_tmp_cache_then_raises(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "1000")
    config.reset_settings()

    # Indexed video must NEVER be auto-evicted under quota pressure.
    from watch_skill.index.db import connect

    conn = connect()
    fdir = data_dir / "frames" / "vidkeep00000001"
    fdir.mkdir(parents=True)
    (fdir / "frame_0000.jpg").write_bytes(b"k" * 1500)
    with conn:
        conn.execute(
            "INSERT INTO videos (id,source,title,duration_seconds,transcript_source,frames_dir) "
            "VALUES (?,?,?,?,?,?)",
            ("vidkeep00000001", "keep.mp4", "Keep", 5.0, "none", str(fdir)),
        )
    conn.close()

    base_total = storage.collect_storage_inventory().total_bytes

    # Create expired tmp file (2 days old) + old cache entry pushing usage ~5500B above quota.
    old_tmp = data_dir / "tmp" / "stale_task"
    old_tmp.mkdir(parents=True)
    tmp_file = old_tmp / "blob.bin"
    tmp_file.write_bytes(b"t" * 3000)
    stale_time = time.time() - 200_000
    os.utime(tmp_file, (stale_time, stale_time))
    os.utime(old_tmp, (stale_time, stale_time))

    c_dir = data_dir / "cache" / "oldkey"
    c_dir.mkdir(parents=True)
    (c_dir / "entry.json").write_text("{}", encoding="utf-8")
    (c_dir / "media.mp4").write_bytes(b"c" * 3500)

    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(base_total + 1000))
    config.reset_settings()

    # Reserve 100 bytes: over quota before cleanup -> should auto-evict expired tmp & excess cache, then succeed.
    inv = storage.reserve_storage(estimated_bytes=100, purpose="download")
    assert not old_tmp.exists()
    assert not c_dir.exists()
    assert (fdir / "frame_0000.jpg").is_file()
    assert inv.total_bytes <= base_total + 1000

    # Reserve beyond quota even after clean -> structured quota_exceeded.
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "1000")
    config.reset_settings()
    with pytest.raises(WatchSkillError) as excinfo:
        storage.reserve_storage(estimated_bytes=5000, purpose="download")
    assert excinfo.value.code == "storage.quota_exceeded"
    assert excinfo.value.fix
    assert (fdir / "frame_0000.jpg").is_file()


def test_storage_lock_serializes_threads(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    config.reset_settings()

    active = 0
    max_seen = 0

    def worker() -> None:
        nonlocal active, max_seen
        with storage.storage_lock(timeout=10.0):
            active += 1
            max_seen = max(max_seen, active)
            time.sleep(0.05)
            active -= 1

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max_seen == 1


def test_symlink_and_junction_guard_spares_external_files(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "0")
    config.reset_settings()

    external = tmp_path / "external_user_files"
    external.mkdir()
    secret = external / "do_not_delete.txt"
    secret.write_text("precious user data", encoding="utf-8")

    (data_dir / "cache").mkdir(parents=True)
    link_target = data_dir / "cache" / "linked_entry"
    linked = False
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_target), str(external)],
            capture_output=True, text=True, check=False,
        )
        linked = proc.returncode == 0
    if not linked:
        try:
            os.symlink(external, link_target, target_is_directory=True)
            linked = True
        except OSError:
            pytest.skip("OS does not allow creating junction or symlink in test")

    assert storage.is_symlink_or_junction(link_target)
    assert storage.safe_dir_bytes(data_dir / "cache") == 0

    rep_cache = clean.clean_cache(all_entries=True, dry_run=False)
    assert secret.is_file()
    assert secret.read_text(encoding="utf-8") == "precious user data"
    assert any("symlink/junction" in k for k in rep_cache.kept)


def test_active_job_guard_confirmation_and_tombstone_recovery(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "500")
    config.reset_settings()

    from watch_skill.acquire.cache import cache_key
    from watch_skill.index.db import connect

    # Active running job protecting cache entry and frame dir.
    jobs_store.submit("watch", payload={"source": "https://example.com/active.mp4"})
    jobs_store.claim("w1")
    active_key = cache_key("https://example.com/active.mp4")

    (data_dir / "cache" / active_key).mkdir(parents=True)
    (data_dir / "cache" / active_key / "entry.json").write_text("{}", encoding="utf-8")
    (data_dir / "cache" / active_key / "media.mp4").write_bytes(b"active")

    # Old unguarded indexed video vs active video in index.
    conn = connect()
    for vid, src, ts in [
        ("vidactive000000", "https://example.com/active.mp4", "2026-01-02T00:00:00Z"),
        ("vidold000000001", "old.mp4", "2025-01-01T00:00:00Z"),
    ]:
        fdir = data_dir / "frames" / vid
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "frame_0000.jpg").write_bytes(b"x" * 2000)
        with conn:
            conn.execute(
                "INSERT INTO videos (id,source,title,duration_seconds,transcript_source,frames_dir,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (vid, src, vid, 10.0, "none", str(fdir), ts),
            )
    conn.close()

    # Active cache key survives clean --all-cache.
    clean.clean_cache(all_entries=True, dry_run=False)
    assert (data_dir / "cache" / active_key / "media.mp4").is_file()

    # Legacy folder + interrupted tombstone recovery.
    (data_dir / "workspace").mkdir()
    (data_dir / "workspace" / "old.txt").write_text("old", encoding="utf-8")
    tomb = data_dir / ".deleting.interrupted123"
    tomb.mkdir()
    (tomb / "half.bin").write_bytes(b"z" * 1200)

    # Without --yes or --dry-run, destructive modes fail cleanly.
    with pytest.raises(WatchSkillError) as e_leg:
        clean.clean_legacy(dry_run=False, yes=False)
    assert e_leg.value.code == "clean.confirmation_required"

    with pytest.raises(WatchSkillError) as e_evict:
        clean.evict_indexed_videos(target_bytes=500, dry_run=False, yes=False)
    assert e_evict.value.code == "clean.confirmation_required"

    # Dry-run deletes nothing.
    dry = clean.evict_indexed_videos(target_bytes=1000, dry_run=True)
    assert "vidold000000001" in dry.removed
    assert (data_dir / "frames" / "vidold000000001").exists()

    # Confirmed eviction deletes oldest unguarded video, keeps active job's video.
    done_evict = clean.evict_indexed_videos(target_bytes=5000, dry_run=False, yes=True)
    assert "vidold000000001" in done_evict.removed
    assert "vidactive000000" not in done_evict.removed
    assert not (data_dir / "frames" / "vidold000000001").exists()
    assert (data_dir / "frames" / "vidactive000000").exists()

    # Confirmed legacy + tombstone cleanup via CLI --json.
    runner = CliRunner()
    cli_leg = runner.invoke(cli_app, ["clean", "--legacy", "--json"])
    assert cli_leg.exit_code == 1
    assert "clean.confirmation_required" in cli_leg.stdout

    clean.clean_legacy(dry_run=False, yes=True)
    assert not (data_dir / "workspace").exists()
    rep_tmp = clean.clean_tmp(dry_run=False)
    assert not tomb.exists()
    assert rep_tmp.freed_bytes >= 1200


def test_doctor_warns_near_and_over_quota(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "1000")
    monkeypatch.setenv("WATCHSKILL_DATA_WARN_RATIO", "0.5")
    config.reset_settings()

    data_dir.mkdir(parents=True)
    (data_dir / "big.bin").write_bytes(b"x" * 600)
    assert doctor.check_disk_space().status == "warn"
    (data_dir / "big.bin").write_bytes(b"x" * 1200)
    res_over = doctor.check_disk_space()
    assert res_over.status == "warn"
    assert "quota" in res_over.message

    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", str(10**16))
    config.reset_settings()
    assert doctor.check_disk_space().status == "fail"


def test_legacy_finalize_live_migration_and_worker_fail_no_retry(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    config.reset_settings()

    # Build a v1 jobs.db with a queued legacy `finalize_live` row before v2 migration.
    db_file = jobs_db.jobs_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(str(db_file))
    raw.executescript(jobs_db.MIGRATIONS[0])
    raw.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    raw.execute("INSERT INTO schema_version (version) VALUES (1)")
    raw.execute(
        "INSERT INTO jobs (job_id, kind, state, stage, payload_json, created_at) "
        "VALUES ('job_legacy_01', 'finalize_live', 'queued', 'queued', '{}', 1.0)"
    )
    raw.commit()
    raw.close()

    # Connecting triggers migration v2, marking legacy row failed cleanly.
    job = jobs_store.get("job_legacy_01")
    assert job.state == JobState.FAILED
    assert job.error is not None
    assert job.error["error"] == "jobs.legacy_removed"

    # Also test runtime worker failure if a finalize_live row arrives: fails in 1 attempt (no retry).
    conn = jobs_db.connect()
    with conn:
        conn.execute(
            "INSERT INTO jobs (job_id, kind, state, stage, payload_json, created_at, max_attempts) "
            "VALUES ('job_legacy_02', 'finalize_live', 'queued', 'queued', '{}', 2.0, 3)"
        )
    conn.close()
    claimed = jobs_store.claim("worker-test", kinds=["finalize_live"])
    assert claimed is not None
    jobs_worker.run_one(claimed, "worker-test")
    after = jobs_store.get("job_legacy_02")
    assert after.state == JobState.FAILED
    assert after.attempt == 1
    assert after.error is not None
    assert after.error["error"] == "jobs.legacy_removed"


def test_cross_process_reservation_blocks_overcommit_and_releases_on_exit(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "1000")
    config.reset_settings()

    ready_flag = tmp_path / "holder_ready.flag"
    release_flag = tmp_path / "holder_release.flag"
    holder_script = (
        "import os, time\n"
        "from pathlib import Path\n"
        "from watch_skill import config\n"
        "from watch_skill.health.storage import reserve_storage\n"
        "config.reset_settings()\n"
        "with reserve_storage(estimated_bytes=600, purpose='holder'):\n"
        f"    Path({str(ready_flag)!r}).write_text('ok', encoding='utf-8')\n"
        f"    while not Path({str(release_flag)!r}).exists():\n"
        "        time.sleep(0.05)\n"
    )
    env = os.environ.copy()
    env["WATCHSKILL_DATA_DIR"] = str(data_dir)
    env["WATCHSKILL_DATA_MAX_BYTES"] = "1000"
    proc = subprocess.Popen([sys.executable, "-c", holder_script], env=env)
    try:
        deadline = time.monotonic() + 10.0
        while not ready_flag.exists() and time.monotonic() < deadline:
            assert proc.poll() is None
            time.sleep(0.05)
        assert ready_flag.exists()

        # Second process/caller requesting 600 bytes (600 + 600 = 1200 > 1000) must be rejected.
        with pytest.raises(WatchSkillError) as excinfo:
            storage.reserve_storage(estimated_bytes=600, purpose="contender", auto_cleanup=False)
        assert excinfo.value.code == "storage.quota_exceeded"
        assert storage.collect_storage_inventory().active_reserved_bytes == 600

        release_flag.write_text("go", encoding="utf-8")
        assert proc.wait(timeout=10) == 0
    finally:
        release_flag.write_text("go", encoding="utf-8")
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # Once released, contender reservation succeeds cleanly.
    with storage.reserve_storage(estimated_bytes=600, purpose="contender", auto_cleanup=False) as lease:
        assert lease.reserved_bytes == 600


def test_dry_run_creates_no_files_and_failure_accounting_is_honest(tmp_path: Path, monkeypatch) -> None:
    missing_dir = tmp_path / "nonexistent_data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(missing_dir))
    config.reset_settings()

    clean.clean_all(dry_run=True)
    clean.clean_legacy(dry_run=True)
    clean.evict_indexed_videos(target_bytes=100, dry_run=True)
    assert not missing_dir.exists()

    # Partial / failed atomic deletion must not be reported as freed or removed.
    data_dir = tmp_path / "data2"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "10")
    config.reset_settings()

    locked_dir = data_dir / "cache" / "locked_entry"
    locked_dir.mkdir(parents=True)
    (locked_dir / "entry.json").write_text("{}", encoding="utf-8")
    (locked_dir / "blob.bin").write_bytes(b"b" * 1000)

    monkeypatch.setattr(clean, "atomic_delete_dir", lambda path: (False, 200))
    rep = clean.clean_cache(all_entries=True, dry_run=False)
    assert rep.estimated_reclaimable_bytes >= 1000
    assert rep.actual_reclaimed_bytes == 200
    assert rep.freed_bytes == 200
    assert str(locked_dir) in rep.failed
    assert str(locked_dir) not in rep.removed


def test_protected_cache_counts_against_cap_and_legacy_includes_loops_verifications(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "500")
    config.reset_settings()

    # Protected synchronous lease holds a 700-byte cache entry; cap is 500 -> un-evictable over-cap!
    src_url = "https://example.com/protected.mp4"
    from watch_skill.acquire.cache import cache_key

    cdir = data_dir / "cache" / cache_key(src_url)
    cdir.mkdir(parents=True)
    (cdir / "entry.json").write_text("{}", encoding="utf-8")
    (cdir / "video.mp4").write_bytes(b"p" * 700)

    with storage.reserve_storage(estimated_bytes=0, purpose="sync_watch", protected_refs=[src_url]):
        rep = clean.clean_cache(all_entries=False, dry_run=False)
    assert rep.cap_reached is False
    assert str(cdir) in rep.kept
    assert (cdir / "video.mp4").is_file()

    (data_dir / "loops").mkdir()
    (data_dir / "loops" / "l.txt").write_text("1", encoding="utf-8")
    (data_dir / "verifications").mkdir()
    (data_dir / "verifications" / "v.txt").write_text("1", encoding="utf-8")
    leg_rep = clean.clean_legacy(dry_run=False, yes=True)
    assert len(leg_rep.removed) == 2
    assert not (data_dir / "loops").exists()
    assert not (data_dir / "verifications").exists()


def test_incomplete_inventory_raises_conservatively(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    config.reset_settings()

    monkeypatch.setattr(storage, "safe_dir_bytes_checked", lambda p: (0, True, [f"{p}: Permission denied"]))
    (data_dir / "frames").mkdir()
    inv = storage.collect_storage_inventory()
    assert inv.incomplete is True
    assert inv.inventory_errors
    with pytest.raises(WatchSkillError) as excinfo:
        storage.reserve_storage(estimated_bytes=0, purpose="write", auto_cleanup=False)
    assert excinfo.value.code == "storage.quota_exceeded"


def test_evict_indexed_videos_and_interrupted_tombstone_consistency(tmp_path: Path, monkeypatch) -> None:
    from watch_skill.index import db as index_db

    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    config.reset_settings()

    frames_v1 = data_dir / "frames" / "vid_old"
    frames_v1.mkdir(parents=True)
    (frames_v1 / "frame_0001.jpg").write_bytes(b"a" * 800)

    frames_v2 = data_dir / "frames" / "vid_new"
    frames_v2.mkdir(parents=True)
    (frames_v2 / "frame_0001.jpg").write_bytes(b"b" * 800)

    # Simulate an interrupted tombstone directory left behind by an earlier crash.
    tombstone = data_dir / "frames" / ".deleting.vid_old.crash123"
    tombstone.mkdir(parents=True)
    (tombstone / "leftover.jpg").write_bytes(b"c" * 300)

    conn = index_db.connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO videos (id, source, title, duration_seconds, frames_dir, created_at, last_analyzed_at) "
                "VALUES ('vid_old', 'C:/v/old.mp4', 'Old', 10.0, ?, '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
                (str(frames_v1),),
            )
            conn.execute(
                "INSERT INTO videos (id, source, title, duration_seconds, frames_dir, created_at, last_analyzed_at) "
                "VALUES ('vid_new', 'C:/v/new.mp4', 'New', 10.0, ?, '2026-06-01 00:00:00', '2026-06-01 00:00:00')",
                (str(frames_v2),),
            )
    finally:
        conn.close()

    # dry_run reads read-only and leaves both DB rows and tombstone untouched.
    dry = clean.evict_indexed_videos(target_bytes=500, dry_run=True)
    assert "vid_old" in dry.removed
    assert dry.estimated_reclaimable_bytes >= 800
    assert dry.actual_reclaimed_bytes == 0
    assert not list(data_dir.glob(".storage_leases/*"))
    conn_ro = sqlite3.connect(f"file:{data_dir / 'index.db'}?mode=ro", uri=True)
    assert conn_ro.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 2
    conn_ro.close()
    assert tombstone.exists()

    # Eviction + tmp tombstone recovery leaves disk and DB consistent.
    rep = clean.evict_indexed_videos(target_bytes=700, dry_run=False, yes=True)
    rep_tmp = clean.clean_tmp(dry_run=False)
    assert not tombstone.exists()
    assert rep_tmp.freed_bytes >= 300
    assert not frames_v1.exists()
    assert frames_v2.exists()
    assert rep.actual_reclaimed_bytes >= 800
    conn_after = index_db.connect()
    try:
        remaining = [r[0] for r in conn_after.execute("SELECT id FROM videos").fetchall()]
        assert remaining == ["vid_new"]
    finally:
        conn_after.close()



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


def test_r2_callsite_download_and_model_quota_enforcement(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "150000")
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "150000")
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    config.reset_settings()

    # 1. Unknown-size HTTP download (cobalt stream without Content-Length) aborts mid-stream cleanly.
    from watch_skill.acquire import cobalt, resolver

    class _FakeStreamResp:
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, _chunk: int = 65536):
            for _ in range(10):
                yield b"V" * 40000

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    monkeypatch.setenv("WATCHSKILL_COBALT_API_URL", "http://127.0.0.1:9999/api")
    monkeypatch.setattr(cobalt, "_request_media_url", lambda _url: "http://127.0.0.1:9999/stream.mp4")
    monkeypatch.setattr(cobalt.httpx, "stream", lambda *_a, **_kw: _FakeStreamResp())

    # Force cobalt path directly with fallback ytdlp/direct failing so streaming enforcement runs.
    monkeypatch.setattr(
        resolver.ytdlp, "download",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            __import__("watch_skill.errors", fromlist=["AcquisitionError"]).AcquisitionError(
                "skip ytdlp", code="acquire.ytdlp_failed", fix="fallback"
            )
        ),
    )

    with pytest.raises(WatchSkillError) as q_err:
        resolver.acquire("https://example.com/watch?v=unknownsize", use_cache=True)
    assert q_err.value.code == "storage.quota_exceeded"
    # Partial file & temp cache dir must be cleaned up on quota failure.
    cache_entries = list((data_dir / "cache").glob("*")) if (data_dir / "cache").is_dir() else []
    assert cache_entries == []

    # 2. Tracked write reservation avoids double-counting committed bytes on renew().
    out_dir = data_dir / "cache" / "tracked_key"
    out_dir.mkdir(parents=True)
    with storage.reserve_storage(
        estimated_bytes=80000, purpose="tracked_dl", tracked_paths=[out_dir]
    ) as lease:
        (out_dir / "part.bin").write_bytes(b"A" * 80000)
        inv_after = lease.renew(planned_total_bytes=80000)
        assert inv_after.active_reserved_bytes == 0
        # Remaining headroom allows another 60KB, rejects 90KB.
        with pytest.raises(WatchSkillError) as over_err:
            storage.reserve_storage(estimated_bytes=90000, purpose="second_writer", auto_cleanup=False)
        assert over_err.value.code == "storage.quota_exceeded"
        (out_dir / "part.bin").unlink()

    # 3. Uncached FastEmbed, RapidOCR, and Whisper model init refuse under tight quota before downloading.
    from watch_skill.index import embeddings
    from watch_skill.perceive import ocr as ocr_mod
    from watch_skill.transcribe import local as local_tr

    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "500000")
    config.reset_settings()
    monkeypatch.setattr(embeddings, "_models", {})
    monkeypatch.setattr(embeddings, "_unavailable", False)
    monkeypatch.setattr(embeddings, "_locally_cached", set())
    with pytest.raises(WatchSkillError) as emb_q:
        # Simulate local cache miss falling through to model download reservation

        class _BoomOnce:
            calls = 0

            def __init__(self, *a, **kw):
                self.__class__.calls += 1
                if kw.get("local_files_only"):
                    raise RuntimeError("not cached")
                raise AssertionError("network download should have been blocked by storage quota!")

        import fastembed  # noqa: PLC0415

        monkeypatch.setattr(fastembed, "TextEmbedding", _BoomOnce)
        embeddings._get_model(embeddings.MODEL_NAME)
    assert emb_q.value.code == "storage.quota_exceeded"

    monkeypatch.setattr(ocr_mod, "_engines", {})
    with pytest.raises(WatchSkillError) as ocr_q:
        ocr_mod._build_engine("default")
    assert ocr_q.value.code == "storage.quota_exceeded"

    monkeypatch.setenv("WATCHSKILL_WHISPER_DEVICE", "cpu")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty_home"))
    with pytest.raises(WatchSkillError) as wh_q:
        local_tr.transcribe_local(tmp_path / "dummy.wav", model_size="tiny")
    assert wh_q.value.code == "storage.quota_exceeded"


def test_r2_lease_heartbeat_long_ttl_fail_closed_and_continuous_protection(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "100")
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    config.reset_settings()

    from watch_skill.acquire.cache import cache_key
    from watch_skill.index.db import connect as idx_connect

    # 1. Lease with ttl=0.25s survives 0.9s active run via heartbeat renewal while PID is alive.
    src_url = "https://example.com/heartbeat.mp4"
    cdir = data_dir / "cache" / cache_key(src_url)
    cdir.mkdir(parents=True)
    (cdir / "entry.json").write_text("{}", encoding="utf-8")
    (cdir / "media.mp4").write_bytes(b"H" * 1000)

    with storage.reserve_storage(
        estimated_bytes=200, purpose="long_op", protected_refs=[src_url], ttl_seconds=0.25
    ) as lease:
        time.sleep(0.9)
        active = storage._read_active_leases(data_dir, reap_stale=True)
        assert any(a["lease_id"] == lease.lease_id for a in active)
        rep = clean.clean_cache(all_entries=True, dry_run=False)
        assert str(cdir) in rep.kept
        assert (cdir / "media.mp4").is_file()

    # 2. Dead-PID abandoned lease is reaped cleanly.
    dead_lease = storage._leases_dir(data_dir) / "lease_dead.json"
    dead_lease.write_text(
        json.dumps({"lease_id": "lease_dead", "pid": 99999999, "reserved_bytes": 500, "expires_at": time.time() - 10}),
        encoding="utf-8",
    )
    assert storage._read_active_leases(data_dir, reap_stale=True) == []
    assert not dead_lease.exists()

    # 3. Corrupt unreadable lease JSON fails closed conservatively.
    bad_lease = storage._leases_dir(data_dir) / "lease_corrupt.json"
    bad_lease.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(WatchSkillError) as bad_q:
        storage.reserve_storage(estimated_bytes=10, purpose="fail_closed", auto_cleanup=False)
    assert bad_q.value.code == "storage.quota_exceeded"
    bad_lease.unlink()

    # 4. artifact_read_lease protects indexed video against evict_indexed_videos & clean_orphan_frames.
    fdir = data_dir / "frames" / "vid_reading"
    fdir.mkdir(parents=True)
    (fdir / "frame_0000.jpg").write_bytes(b"R" * 1500)
    conn = idx_connect()
    with conn:
        conn.execute(
            "INSERT INTO videos (id, source, title, duration_seconds, frames_dir, created_at) "
            "VALUES ('vid_reading', 'read.mp4', 'Reading', 5.0, ?, '2026-01-01 00:00:00')",
            (str(fdir),),
        )
    conn.close()

    with storage.artifact_read_lease(["vid_reading"], purpose="ask_video"):
        ev = clean.evict_indexed_videos(target_bytes=500, dry_run=False, yes=True)
        assert "vid_reading" not in ev.removed
        assert "vid_reading" in ev.kept
        assert (fdir / "frame_0000.jpg").is_file()

    # 5. watch_and_index protects cache & work artifacts continuously across watch -> index handoff.
    from watch_skill.acquire import AcquireResult
    from watch_skill.acquire.sources import SourceKind
    from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata
    from watch_skill.transcribe.types import Transcript
    from watch_skill.watch import WatchResult, watch_and_index

    src_handoff = "https://example.com/handoff.mp4"
    hkey = cache_key(src_handoff)
    hcdir = data_dir / "cache" / hkey
    hcdir.mkdir(parents=True, exist_ok=True)
    (hcdir / "entry.json").write_text("{}", encoding="utf-8")
    (hcdir / "media.mp4").write_bytes(b"H" * 1000)

    work_hand = tmp_path / "work_hand"
    work_hand.mkdir()
    hframe = work_hand / "hf0.jpg"
    hframe.write_bytes(b"F" * 300)
    fake_meta = VideoMetadata(
        duration_seconds=4.0, width=320, height=180, fps=10.0, codec="h264", has_audio=False, size_bytes=1000
    )
    fake_res = WatchResult(
        acquisition=AcquireResult(
            source=src_handoff, kind=SourceKind.DIRECT_URL, video_path=hcdir / "media.mp4", acquirer="cache"
        ),
        metadata=fake_meta,
        perception=PerceptionResult(
            source=src_handoff,
            metadata=fake_meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=hframe, scene_id=0, phash="0", reason="scene-start")],
            scene_count=1,
            candidate_count=1,
            deduped_count=0,
            engine="uniform",
        ),
        transcript=Transcript(segments=[], source="none"),
        work_dir=work_hand,
    )
    monkeypatch.setattr("watch_skill.watch.watch", lambda *_a, **_kw: fake_res)
    clean_ran: list[clean.CleanReport] = []

    def _run_clean_between_stages() -> None:
        rep_between = clean.clean_cache(all_entries=True, dry_run=False)
        clean_ran.append(rep_between)
        assert (hcdir / "media.mp4").is_file()

    wres = watch_and_index(src_handoff, before_index=_run_clean_between_stages, describe_scenes=False)
    assert wres.video_id
    assert len(clean_ran) == 1
    assert str(hcdir) in clean_ran[0].kept

    # 6. Two concurrent subprocess writers racing near quota: second rejects cleanly with storage.quota_exceeded.
    q_dir = tmp_path / "race_data"
    q_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(q_dir))
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "12000")
    config.reset_settings()
    r_flag = tmp_path / "p1_ready.flag"
    g_flag = tmp_path / "p1_go.flag"
    p1_code = (
        "import time\nfrom pathlib import Path\nfrom watch_skill import config\n"
        "from watch_skill.health.storage import reserve_storage\n"
        "config.reset_settings()\n"
        "with reserve_storage(estimated_bytes=8000, purpose='dl_worker_1'):\n"
        f"    Path({str(r_flag)!r}).write_text('1')\n"
        f"    while not Path({str(g_flag)!r}).exists():\n"
        "        time.sleep(0.05)\n"
    )
    p2_code = (
        "import sys\nfrom watch_skill import config\nfrom watch_skill.errors import WatchSkillError\n"
        "from watch_skill.health.storage import reserve_storage\n"
        "config.reset_settings()\n"
        "try:\n"
        "    with reserve_storage(estimated_bytes=8000, purpose='idx_worker_2', auto_cleanup=False):\n"
        "        sys.exit(1)\n"
        "except WatchSkillError as exc:\n"
        "    sys.exit(0 if exc.code == 'storage.quota_exceeded' else 2)\n"
    )
    env_r = os.environ.copy()
    env_r["WATCHSKILL_DATA_DIR"] = str(q_dir)
    env_r["WATCHSKILL_DATA_MAX_BYTES"] = "12000"
    env_r["WATCHSKILL_MIN_FREE_BYTES"] = "0"
    proc1 = subprocess.Popen([sys.executable, "-c", p1_code], env=env_r)
    try:
        dl = time.monotonic() + 10.0
        while not r_flag.exists() and time.monotonic() < dl:
            assert proc1.poll() is None
            time.sleep(0.05)
        assert r_flag.exists()
        proc2 = subprocess.run([sys.executable, "-c", p2_code], env=env_r, timeout=10, check=False)
        assert proc2.returncode == 0
        g_flag.write_text("go")
        assert proc1.wait(timeout=10) == 0
    finally:
        g_flag.write_text("go")
        if proc1.poll() is None:
            proc1.kill()
            proc1.wait(timeout=5)


def test_r2_dry_run_wal_shm_invariance_ancestor_junction_and_crash_recovery(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib

    from watch_skill.acquire import AcquireResult
    from watch_skill.acquire.sources import SourceKind
    from watch_skill.index.db import connect as idx_connect
    from watch_skill.index.store import _persist_frames, _rollback_frames
    from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata
    from watch_skill.transcribe.types import Transcript
    from watch_skill.watch import WatchResult

    data_dir = tmp_path / "data"
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "100")
    config.reset_settings()

    # 1. Live WAL + SHM with uncheckpointed writes must remain byte-for-byte identical after dry-run.
    fdir = data_dir / "frames" / "vid_wal"
    fdir.mkdir(parents=True)
    (fdir / "frame_0000.jpg").write_bytes(b"W" * 1500)
    conn = idx_connect()
    conn.execute(
        "INSERT INTO videos (id, source, title, duration_seconds, frames_dir) "
        "VALUES ('vid_wal', 'wal.mp4', 'WAL', 10.0, ?)",
        (str(fdir),),
    )
    conn.commit()
    (data_dir / "cache" / "oldcache").mkdir(parents=True)
    (data_dir / "cache" / "oldcache" / "m.bin").write_bytes(b"X" * 1000)

    def _snapshot_tree(root: Path) -> dict[str, tuple[int, str]]:
        out: dict[str, tuple[int, str]] = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                out[str(p.relative_to(root))] = (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
        return out

    snap_before = _snapshot_tree(data_dir)
    try:
        clean.clean_all(dry_run=True)
        clean.clean_orphan_frames(dry_run=True)
        clean.clean_legacy(dry_run=True)
        clean.evict_indexed_videos(target_bytes=500, dry_run=True)
        snap_after = _snapshot_tree(data_dir)
    finally:
        conn.close()
    assert snap_after == snap_before

    # 2. Real deletion failure (open OS file handle on Windows) reports honestly in failed & actual_reclaimed_bytes.
    locked_dir = data_dir / "cache" / "really_locked"
    locked_dir.mkdir(parents=True)
    locked_file = locked_dir / "in_use.bin"
    locked_file.write_bytes(b"L" * 2048)
    with locked_file.open("rb"):
        if sys.platform == "win32":
            rep_locked = clean.clean_cache(all_entries=True, dry_run=False)
            assert str(locked_dir) in rep_locked.failed or str(locked_dir) not in rep_locked.removed
            assert rep_locked.actual_reclaimed_bytes < 2048

    # 3. Ancestor symlink/junction refusers protect external directories even if root itself is mounted via junction.
    ext_secret = tmp_path / "ext_secret"
    ext_secret.mkdir()
    (ext_secret / "keep.txt").write_text("safe", encoding="utf-8")
    mounted = tmp_path / "mounted_data_dir"
    ok_link = False
    if sys.platform == "win32":
        p = subprocess.run(["cmd", "/c", "mklink", "/J", str(mounted), str(ext_secret)], capture_output=True, check=False)
        ok_link = p.returncode == 0
    if ok_link:
        monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(mounted))
        config.reset_settings()
        ok_m, _ = storage.validate_managed_path(mounted, mounted / "cache" / "item")
        assert ok_m is False
        assert (ext_secret / "keep.txt").exists()
        monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
        config.reset_settings()

    # 4. Interrupted re-index frame swap rollback keeps prior committed frames & DB consistent (0 dangling refs).
    work_new = tmp_path / "work_new"
    work_new.mkdir()
    new_frame = work_new / "new_0000.jpg"
    new_frame.write_bytes(b"N" * 500)
    src_file = tmp_path / "swap.mp4"
    src_file.write_bytes(b"swapbytes")
    meta = VideoMetadata(duration_seconds=5.0, width=320, height=180, fps=10.0, codec="h264", has_audio=False, size_bytes=9)
    res_swap = WatchResult(
        acquisition=AcquireResult(source=str(src_file), kind=SourceKind.LOCAL_FILE, video_path=src_file, acquirer="local"),
        metadata=meta,
        perception=PerceptionResult(
            source=str(src_file), metadata=meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=new_frame, scene_id=0, phash="0", reason="scene-start")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[], source="none"),
        work_dir=tmp_path,
    )
    dest_dir, previous_dir = _persist_frames(res_swap, "vid_wal")
    assert (dest_dir / "new_0000.jpg").is_file()
    _rollback_frames(dest_dir, previous_dir)
    assert (fdir / "frame_0000.jpg").is_file()
    assert not (fdir / "new_0000.jpg").exists()


def test_r3_concurrent_production_downloads_cannot_double_spend_quota(
    tmp_path: Path, monkeypatch
) -> None:
    """R3-A01: Concurrent chunked downloads, binaries, captions, and oversized child procs cannot bypass quota."""
    import httpx

    from watch_skill.acquire import cobalt, resolver, ytdlp
    from watch_skill.health import binaries

    data_dir = tmp_path / "r3_quota_data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "1000000")
    monkeypatch.setenv("WATCHSKILL_COBALT_API_URL", "https://cobalt.local/api")
    config.reset_settings()

    base_used = storage.collect_storage_inventory(include_reservations=False).total_bytes
    headroom = 140_000
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(base_used + headroom))
    config.reset_settings()

    # 1. Two concurrent chunked cobalt downloads without Content-Length: combined writes must NOT double-spend headroom.
    orig_ytdlp_dl = ytdlp.download
    monkeypatch.setattr(ytdlp, "download", lambda *_a, **_kw: (_ for _ in ()).throw(
        __import__("watch_skill.errors", fromlist=["AcquisitionError"]).AcquisitionError("force cobalt", code="acquire.force")
    ))
    monkeypatch.setattr(cobalt, "_request_media_url", lambda u, timeout=60.0: u)

    dl1_chunk1_written = threading.Event()
    allow_finish = threading.Event()
    outcomes: list[str] = []

    class _FakeResp:
        def __init__(self, idx: int) -> None:
            self.headers: dict[str, str] = {}
            self._idx = idx

        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, _chunk_size: int = 65536):
            yield b"A" * 80_000
            if self._idx == 1:
                dl1_chunk1_written.set()
                allow_finish.wait(timeout=5.0)
            yield b"B" * 30_000

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    call_counter = {"n": 0}
    counter_lock = threading.Lock()

    def fake_stream(_method: str, _url: str, **_kw):
        with counter_lock:
            call_counter["n"] += 1
            idx = call_counter["n"]
        return _FakeResp(idx)

    monkeypatch.setattr(httpx, "stream", fake_stream)

    def _run_dl(url: str) -> None:
        try:
            resolver.acquire(url, use_cache=False)
            outcomes.append("ok")
        except WatchSkillError as exc:
            outcomes.append(exc.code)

    t1 = threading.Thread(target=_run_dl, args=("https://example.com/v1",))
    t1.start()
    assert dl1_chunk1_written.wait(timeout=5.0)
    _run_dl("https://example.com/v2")
    allow_finish.set()
    t1.join(timeout=5.0)

    final_used = storage.collect_storage_inventory(include_reservations=False).total_bytes
    assert final_used <= base_used + headroom + 8192, f"quota blown by concurrent writers: {final_used} > {base_used + headroom}"
    assert "ok" in outcomes and "storage.quota_exceeded" in outcomes, (
        f"expected one winner and one quota_exceeded rejection, got {outcomes}"
    )

    # Clear cache before next checks.
    clean.clean_cache(all_entries=True, dry_run=False)

    # 2. health/binaries._download_file enforces storage quota on streamed bytes.
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(storage.collect_storage_inventory().total_bytes + 40_000))
    config.reset_settings()

    class _BigBinResp:
        headers = {"content-length": "90000"}

        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, _sz: int = 65536):
            yield b"Z" * 90_000

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(httpx, "stream", lambda *_a, **_kw: _BigBinResp())
    with pytest.raises(WatchSkillError) as bin_err:
        binaries._download_file("https://example.com/tool.zip", data_dir / "bin" / "tool.zip")
    assert bin_err.value.code == "storage.quota_exceeded"
    assert not (data_dir / "bin" / "tool.zip").exists()

    # 3. Real yt-dlp child subprocess growing multi-file work dir past quota is killed mid-flight.
    monkeypatch.setattr(ytdlp, "download", orig_ytdlp_dl)
    clean.clean_cache(all_entries=True, dry_run=False)
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(storage.collect_storage_inventory().total_bytes + 50_000))
    config.reset_settings()
    out_yt = data_dir / "cache" / "yt_over"
    out_yt.mkdir(parents=True, exist_ok=True)
    fake_ytdlp_py = tmp_path / "grow_writer.py"
    fake_ytdlp_py.write_text(
        "import time, pathlib\n"
        f"d = pathlib.Path({str(out_yt)!r})\n"
        "(d / 'media.en.vtt').write_bytes(b'V' * 30000)\n"
        "(d / 'media.mp4.part').write_bytes(b'P' * 40000)\n"
        "time.sleep(5.0)\n",
        encoding="utf-8",
    )
    fake_ytdlp_cmd = tmp_path / "fake-ytdlp.cmd"
    if sys.platform == "win32":
        fake_ytdlp_cmd.write_text(f'@echo off\n"{sys.executable}" "{fake_ytdlp_py}"\n', encoding="utf-8")
    else:
        fake_ytdlp_cmd.write_text(f'#!/bin/sh\n"{sys.executable}" "{fake_ytdlp_py}"\n', encoding="utf-8")
        fake_ytdlp_cmd.chmod(0o755)

    monkeypatch.setattr(ytdlp, "require_binary", lambda name: fake_ytdlp_cmd)
    with storage.reserve_storage(
        estimated_bytes=16384, minimum_bytes=1, purpose="test_yt_over", tracked_paths=[out_yt]
    ) as yt_lease:
        with storage.download_budget_scope(50_000, yt_lease):
            with pytest.raises(WatchSkillError) as yt_err:
                ytdlp.download("https://example.com/oversize", out_yt, audio_only=True)
            assert yt_err.value.code == "storage.quota_exceeded"

    # 4. fetch_captions_only rejects under exhausted quota BEFORE invoking yt-dlp.
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "1")
    config.reset_settings()
    monkeypatch.setattr(ytdlp, "fetch_captions", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("captions must be blocked under zero headroom")))
    with pytest.raises(WatchSkillError) as cap_err:
        resolver.fetch_captions_only("https://example.com/captions_over")
    assert cap_err.value.code == "storage.quota_exceeded"


def test_r3_artifact_read_lease_fail_closed_and_protects_until_bytes_encoded(
    tmp_path: Path, monkeypatch
) -> None:
    """R3-A02: Read leases never fail-open and protect frame bytes until MCP/REST encode finishes."""
    fresh_data = tmp_path / "brand_new_data_dir"
    assert not fresh_data.exists()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(fresh_data))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    config.reset_settings()

    # 1. Missing data_dir on first run still creates and holds a real active lease (NOT skipped!).
    with storage.artifact_read_lease(["first_vid"], purpose="first_use"):
        leases = storage._read_active_leases(fresh_data)
        assert any("first_vid" in (lease_item.get("protected_refs") or []) for lease_item in leases)

    # 2. Storage lock failure inside artifact_read_lease MUST fail closed (raise WatchSkillError, never yield).
    @storage.contextmanager
    def broken_lock(*_a, **_kw):
        raise WatchSkillError("lock timeout", code="storage.lock_timeout", fix="retry")
        yield

    monkeypatch.setattr(storage, "storage_lock", broken_lock)
    with pytest.raises(WatchSkillError) as lock_err:
        with storage.artifact_read_lease(["vid_fail"], purpose="read"):
            pytest.fail("artifact_read_lease must never yield when lease creation fails")
    assert lock_err.value.code == "storage.lock_timeout"
    monkeypatch.undo()

    # Re-apply env after undo.
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(fresh_data))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    config.reset_settings()

    # 3. MCP _frame_images buffers bytes under lease so post-call frame deletion cannot break serialization.
    from PIL import Image as PILImage

    from watch_skill.index.db import connect as idx_connect

    fdir = fresh_data / "frames" / "vid_buf"
    fdir.mkdir(parents=True)
    img_path = fdir / "frame_0000.jpg"
    PILImage.new("RGB", (32, 32), (10, 200, 30)).save(img_path)

    conn = idx_connect()
    with conn:
        conn.execute(
            "INSERT INTO videos (id, source, title, duration_seconds, frames_dir) VALUES (?,?,?,?,?)",
            ("vid_buf", "buf.mp4", "Buf", 5.0, str(fdir)),
        )
        conn.execute(
            "INSERT INTO scenes (video_id, scene_id, timestamp, frame_path, phash, reason) VALUES (?,?,?,?,?,?)",
            ("vid_buf", 0, 1.0, str(img_path), "0", "scene"),
        )
    conn.close()

    res_mcp = mcp_server.get_moment("vid_buf", "1")
    imgs = [item for item in res_mcp if hasattr(item, "to_image_content")]
    assert len(imgs) == 1
    # REST _frame_payload also holds read lease across inline base64 encoding.
    seen_rest_leases: list[list[str]] = []
    orig_encode = __import__("base64").b64encode

    def spy_b64(data: bytes) -> bytes:
        seen_rest_leases.append(
            [ref for lease_item in storage._read_active_leases(fresh_data) for ref in (lease_item.get("protected_refs") or [])]
        )
        return orig_encode(data)

    monkeypatch.setattr("watch_skill.surfaces.api.app.base64.b64encode", spy_b64)
    rest_client = TestClient(create_app())
    rest_r = rest_client.get("/v1/videos/vid_buf/moment", params={"timestamp": "1", "inline_frames": 1})
    assert rest_r.status_code == 200
    assert seen_rest_leases and "vid_buf" in seen_rest_leases[0]
    assert rest_r.json()["frames"][0].get("base64")

    # Delete the file on disk AFTER get_moment returned; MCP image content must already be safely buffered.
    img_path.unlink()
    content = imgs[0].to_image_content()
    assert len(content.data) > 20


def test_r3_coherent_job_snapshot_and_child_crash_frame_swap_journal(
    tmp_path: Path, monkeypatch
) -> None:
    """R3-A03: Torn SQLite snapshot fails closed cleanly, and real os._exit crashes self-heal via swap journal."""
    data_dir = tmp_path / "r3_crash_data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    config.reset_settings()

    # 1. Torn concurrent WAL snapshot test: mutate DB mtime/size mid-snapshot -> readonly_sqlite_snapshot refuses tear & active_job_guards returns guards_readable=False.
    jobs_store.submit("watch", {"source": "https://example.com/active.mp4"})
    orig_copy2 = storage.shutil.copy2

    def mutating_copy2(src, dst, *a, **kw):
        out = orig_copy2(src, dst, *a, **kw)
        if str(src).endswith("jobs.db"):
            wal = Path(f"{src}-wal")
            wal.write_bytes((wal.read_bytes() if wal.is_file() else b"") + b"\x00" * 64)
        return out

    monkeypatch.setattr(storage.shutil, "copy2", mutating_copy2)
    _, _, guards_ok = storage.active_job_guards()
    assert guards_ok is False, "active_job_guards must fail closed when WAL mutates mid-snapshot"
    monkeypatch.undo()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    config.reset_settings()

    # Re-create clean DB & initial committed video row + committed old frames.
    import shutil as _shutil

    _shutil.rmtree(data_dir)
    data_dir.mkdir()
    from watch_skill.index.db import connect as idx_connect
    from watch_skill.index.store import recover_frame_swap_journals

    fdir = data_dir / "frames" / "vid_crash"
    fdir.mkdir(parents=True)
    (fdir / "old_0000.jpg").write_bytes(b"OLD_COMMITTED" * 20)
    conn = idx_connect()
    with conn:
        conn.execute(
            "INSERT INTO videos (id, source, title, duration_seconds, frames_dir) VALUES (?,?,?,?,?)",
            ("vid_crash", "crash.mp4", "Crash", 5.0, str(fdir)),
        )
        conn.execute(
            "INSERT INTO scenes (video_id, scene_id, timestamp, frame_path, phash, reason) VALUES (?,?,?,?,?,?)",
            ("vid_crash", 0, 1.0, str(fdir / "old_0000.jpg"), "0", "old"),
        )
    conn.close()

    # Child runner helper for three real os._exit(1) crash points.
    env_c = os.environ.copy()
    env_c["WATCHSKILL_DATA_DIR"] = str(data_dir)
    env_c["WATCHSKILL_OFFLINE"] = "1"

    for crash_mode in ("before_new_replace", "before_db_commit", "after_db_commit"):
        new_src = tmp_path / f"work_{crash_mode}"
        new_src.mkdir(exist_ok=True)
        new_f = new_src / f"{crash_mode}_0000.jpg"
        new_f.write_bytes(f"NEW_{crash_mode}".encode() * 20)
        child_script = (
            "import os\nfrom pathlib import Path\n"
            "from watch_skill import config\n"
            "from watch_skill.acquire import AcquireResult\n"
            "from watch_skill.acquire.sources import SourceKind\n"
            "from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata\n"
            "from watch_skill.transcribe.types import Transcript\n"
            "from watch_skill.watch import WatchResult\n"
            "from watch_skill.index import store\n"
            "config.reset_settings()\n"
            f"mode = {crash_mode!r}\n"
            "orig_replace = os.replace\n"
            "def crash_replace(src, dst):\n"
            "    orig_replace(src, dst)\n"
            "    if mode == 'before_new_replace' and '.old-' in str(dst):\n"
            "        os._exit(91)\n"
            "os.replace = crash_replace\n"
            "meta = VideoMetadata(duration_seconds=5.0, width=320, height=180, fps=10.0, codec='h264', has_audio=False, size_bytes=10)\n"
            f"res = WatchResult(acquisition=AcquireResult(source='crash.mp4', kind=SourceKind.LOCAL_FILE, video_path=Path({str(new_f)!r}), acquirer='local'), "
            f"metadata=meta, perception=PerceptionResult(source='crash.mp4', metadata=meta, frames=[Frame(index=0, timestamp_seconds=1.0, path=Path({str(new_f)!r}), scene_id=0, phash='0', reason=mode)], scene_count=1, candidate_count=1, deduped_count=0, engine='uniform'), "
            "transcript=Transcript(segments=[], source='none'), work_dir=Path('.'))\n"
            "if mode in ('before_new_replace', 'before_db_commit'):\n"
            "    dest, prev = store._persist_frames(res, 'vid_crash')\n"
            "    os._exit(92)\n"
            "orig_commit_frames = store._commit_frames\n"
            "def crash_after_commit(_prev, **_kw):\n"
            "    os._exit(93)\n"
            "store._commit_frames = crash_after_commit\n"
            "store._video_id_for_result = lambda _c, _r: 'vid_crash'\n"
            "store.index_watch_result(res, describe_scenes=False)\n"
        )
        cp = subprocess.run([sys.executable, "-c", child_script], env=env_c, timeout=15, check=False)
        assert cp.returncode in (91, 92, 93), f"expected simulated os._exit crash, got {cp.returncode}"

        # Run recovery and verify DB vs disk frame consistency.
        recover_frame_swap_journals()
        chk = idx_connect()
        try:
            row_paths = [Path(r["frame_path"]) for r in chk.execute("SELECT frame_path FROM scenes WHERE video_id='vid_crash'")]
        finally:
            chk.close()
        assert row_paths and all(p.is_file() for p in row_paths), f"{crash_mode}: dangling frame_path after crash recovery: {row_paths}"
        if crash_mode in ("before_new_replace", "before_db_commit"):
            assert (fdir / "old_0000.jpg").is_file()
        else:
            assert new_f.name in {p.name for p in row_paths}


def test_r4_bounded_subprocess_pipe_drain_and_managed_write_reconciliation(
    tmp_path: Path, monkeypatch
) -> None:
    """R4-A01 & R4-A02: large stdout/stderr pipes never deadlock; concurrent subprocess
    downloads reserve before launch; silent watch, audio, DB/WAL, and models reconcile."""
    from PIL import Image as PILImage

    from watch_skill import watch as watch_mod
    from watch_skill.acquire import AcquireResult
    from watch_skill.acquire.sources import SourceKind
    from watch_skill.index import embeddings as emb_mod
    from watch_skill.index import store as idx_store
    from watch_skill.perceive import ocr as ocr_mod
    from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata
    from watch_skill.transcribe import audio as audio_mod
    from watch_skill.transcribe.types import Segment, Transcript

    data_dir = tmp_path / "r4_quota_data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("WATCHSKILL_CACHE_MAX_BYTES", "10000000")
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "10000000")
    config.reset_settings()

    # 1. R4-A01 Pipe drain: child writing >256 KiB to BOTH stdout and stderr must NOT deadlock.
    pipe_dir = data_dir / "tmp" / "pipe_drain"
    pipe_dir.mkdir(parents=True)
    flood_script = tmp_path / "pipe_flood.py"
    flood_script.write_text(
        "import sys\n"
        "sys.stdout.write(('O' * 2048 + '\\n') * 140)\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write(('E' * 2048 + '\\n') * 140)\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )
    with storage.reserve_storage(
        estimated_bytes=65536, minimum_bytes=1, purpose="pipe_drain", tracked_paths=[pipe_dir]
    ) as pipe_lease:
        proc_res = storage.run_subprocess_with_storage_budget(
            [sys.executable, str(flood_script)],
            tracked_dir=pipe_dir,
            timeout=5.0,
            max_bytes=65536,
            lease=pipe_lease,
        )
    assert proc_res.returncode == 0
    assert "OOOO" in proc_res.stdout and "EEEE" in proc_res.stderr

    # 2. R4-A01 Concurrent subprocess writers: 1st locks headroom before launch, 2nd is rejected before spawn.
    base_used = storage.collect_storage_inventory(include_reservations=False).total_bytes
    headroom = 100_000
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(base_used + headroom))
    config.reset_settings()

    sub1_dir = data_dir / "cache" / "sub1"
    sub2_dir = data_dir / "cache" / "sub2"
    sub1_dir.mkdir(parents=True)
    sub2_dir.mkdir(parents=True)
    sub1_started = threading.Event()
    release_flag = tmp_path / "release_sub1.flag"

    sub1_py = tmp_path / "sub1_slow.py"
    sub1_py.write_text(
        "import pathlib, time\n"
        f"pathlib.Path({str(sub1_dir / 'part1.bin')!r}).write_bytes(b'X' * 60000)\n"
        "deadline = time.monotonic() + 8.0\n"
        f"while not pathlib.Path({str(release_flag)!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    sub2_py = tmp_path / "sub2_never.py"
    sub2_marker = tmp_path / "sub2_spawned.flag"
    sub2_py.write_text(
        "import pathlib\n"
        f"pathlib.Path({str(sub2_marker)!r}).write_text('ran', encoding='utf-8')\n"
        f"pathlib.Path({str(sub2_dir / 'part2.bin')!r}).write_bytes(b'Y' * 60000)\n",
        encoding="utf-8",
    )

    sub_outcomes: list[str] = []

    def _run_sub1():
        try:
            with storage.reserve_storage(
                estimated_bytes=65536, minimum_bytes=1, purpose="sub1", tracked_paths=[sub1_dir]
            ) as l1:
                avail1 = (l1.remaining_budget() or 0) + l1.reserved_bytes
                # Wait until lease holds full pre-write budget before launching child
                sub1_started.set()
                storage.run_subprocess_with_storage_budget(
                    [sys.executable, str(sub1_py)],
                    tracked_dir=sub1_dir,
                    timeout=10.0,
                    max_bytes=avail1,
                    lease=l1,
                )
            sub_outcomes.append("sub1:ok")
        except WatchSkillError as exc:
            sub_outcomes.append(f"sub1:{exc.code}")

    t_sub1 = threading.Thread(target=_run_sub1)
    t_sub1.start()
    assert sub1_started.wait(timeout=5.0)
    # Give sub1 a brief moment to reserve before sub2 enters
    deadline_poll = time.monotonic() + 3.0
    while not (sub1_dir / "part1.bin").exists() and time.monotonic() < deadline_poll:
        time.sleep(0.02)

    with pytest.raises(WatchSkillError) as sub2_err:
        with storage.reserve_storage(
            estimated_bytes=65536, minimum_bytes=1, purpose="sub2", tracked_paths=[sub2_dir]
        ) as l2:
            avail2 = (l2.remaining_budget() or 0) + l2.reserved_bytes
            storage.run_subprocess_with_storage_budget(
                [sys.executable, str(sub2_py)],
                tracked_dir=sub2_dir,
                timeout=5.0,
                max_bytes=avail2,
                lease=l2,
            )
    assert sub2_err.value.code == "storage.quota_exceeded"
    release_flag.write_text("go", encoding="utf-8")
    t_sub1.join(timeout=10.0)
    assert sub_outcomes == ["sub1:ok"]
    assert not sub2_marker.exists(), "contender subprocess must NOT spawn when headroom is already reserved"

    # 3. R4-A02 Silent video (has_audio=False) watch() reconciles actual frame bytes beyond 32768 estimate.
    monkeypatch.setattr(storage, "storage_lock", storage.storage_lock)
    silent_src = tmp_path / "silent_clip.mp4"
    silent_src.write_bytes(b"MP4STUB")
    silent_meta = VideoMetadata(duration_seconds=4.0, width=320, height=180, fps=10.0, codec="h264", has_audio=False, size_bytes=7)
    monkeypatch.setattr(watch_mod, "probe", lambda _p: silent_meta)
    monkeypatch.setattr(watch_mod, "discover_cues", lambda _p, _d: None)
    monkeypatch.setattr(watch_mod, "acquire", lambda _s, **_kw: AcquireResult(source=str(silent_src), kind=SourceKind.LOCAL_FILE, video_path=silent_src, acquirer="local"))

    def oversized_perceive(_vp, out_dir: Path, **_kw):
        out_dir.mkdir(parents=True, exist_ok=True)
        # Estimate for max_frames=2 is 2*32768 = 65536; write 150000 B (> headroom 80000 B)!
        big_frame = out_dir / "frame_0000.jpg"
        big_frame.write_bytes(b"J" * 150_000)
        return PerceptionResult(
            source=str(silent_src),
            metadata=silent_meta,
            frames=[Frame(index=0, timestamp_seconds=0.5, path=big_frame, scene_id=0, phash="0", reason="scene-start")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        )

    monkeypatch.setattr(watch_mod, "perceive", oversized_perceive)
    cur_used = storage.collect_storage_inventory(include_reservations=False).total_bytes
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(cur_used + 80_000))
    config.reset_settings()
    with pytest.raises(WatchSkillError) as silent_err:
        watch_mod.watch(str(silent_src), max_frames=2, run_ocr=False, allow_local_whisper=False)
    assert silent_err.value.code == "storage.quota_exceeded"
    tmp_root = data_dir / "tmp"
    if tmp_root.exists():
        assert list(tmp_root.glob("watch-skill-*")) == []

    # 4. R4-A02 index_watch_result rolls back DB inserts and restores prior frames when post-insert commit exceeds quota.
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "10000000")
    config.reset_settings()
    monkeypatch.setattr(emb_mod, "embed_texts", lambda texts, **_kw: [[0.1] * 384 for _ in texts])
    prior_src = tmp_path / "prior_idx.mp4"
    prior_src.write_bytes(b"PRIOR")
    prior_frame = tmp_path / "prior_frame.jpg"
    PILImage.new("RGB", (16, 16), (1, 2, 3)).save(prior_frame)
    prior_res = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(prior_src), kind=SourceKind.LOCAL_FILE, video_path=prior_src, acquirer="local"),
        metadata=silent_meta,
        perception=PerceptionResult(
            source=str(prior_src), metadata=silent_meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=prior_frame, scene_id=0, phash="0", reason="scene")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="prior baseline text")], source="captions"),
        work_dir=tmp_path,
    )
    vid_idx = idx_store.index_watch_result(prior_res, describe_scenes=False)
    # Tight quota leaves room for fixed estimate, yet huge DB payload forces real DB/WAL growth over cap.
    tight_base = storage.collect_storage_inventory(include_reservations=False).total_bytes
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(tight_base + 45_000))
    config.reset_settings()

    huge_segs = [Segment(start=float(i), end=float(i) + 0.5, text=("tok " * 120) + str(i)) for i in range(40)]
    new_frame_idx = tmp_path / "new_idx.jpg"
    PILImage.new("RGB", (16, 16), (250, 10, 10)).save(new_frame_idx)
    over_res = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(prior_src), kind=SourceKind.LOCAL_FILE, video_path=prior_src, acquirer="local"),
        metadata=silent_meta,
        perception=PerceptionResult(
            source=str(prior_src), metadata=silent_meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=new_frame_idx, scene_id=0, phash="0", reason="scene")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=huge_segs, source="captions"),
        work_dir=tmp_path,
    )
    with pytest.raises(WatchSkillError) as idx_err:
        idx_store.index_watch_result(over_res, describe_scenes=False)
    assert idx_err.value.code == "storage.quota_exceeded"
    row_after = idx_store.get_video(vid_idx)
    assert row_after is not None and row_after["source"] == str(prior_src)
    chk_conn = __import__("watch_skill.index.db", fromlist=["connect"]).connect()
    try:
        segs_after = chk_conn.execute("SELECT text FROM segments WHERE video_id=?", (vid_idx,)).fetchall()
        assert [r["text"] for r in segs_after] == ["prior baseline text"]
        assert (data_dir / "frames" / vid_idx / "prior_frame.jpg").is_file()
        assert not (data_dir / "frames" / vid_idx / "new_idx.jpg").exists()
    finally:
        chk_conn.close()

    # 5. R4-A02 audio_mod.extract_audio under tight quota cleans partial output and blocks oversize audio.
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(storage.collect_storage_inventory().total_bytes + 40_000))
    config.reset_settings()
    fake_ffmpeg = tmp_path / ("fake-ffmpeg.cmd" if sys.platform == "win32" else "fake-ffmpeg.sh")
    fake_ff_py = tmp_path / "fake_ff_audio.py"
    fake_ff_py.write_text(
        "import sys, pathlib, time\n"
        "out = pathlib.Path(sys.argv[-1])\n"
        "out.write_bytes(b'M' * 80000)\n"
        "time.sleep(2.0)\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        fake_ffmpeg.write_text(f'@echo off\n"{sys.executable}" "{fake_ff_py}" %*\n', encoding="utf-8")
    else:
        fake_ffmpeg.write_text(f'#!/bin/sh\n"{sys.executable}" "{fake_ff_py}" "$@"\n', encoding="utf-8")
        fake_ffmpeg.chmod(0o755)
    monkeypatch.setattr(audio_mod, "require_binary", lambda _name: fake_ffmpeg)
    audio_out = data_dir / "tmp" / "aud_over" / "audio.mp3"
    with storage.reserve_storage(
        estimated_bytes=16_000, minimum_bytes=1, purpose="watch", tracked_paths=[audio_out.parent]
    ) as a_lease:
        with storage.storage_lease_scope(a_lease):
            with pytest.raises(WatchSkillError) as aud_err:
                audio_mod.extract_audio(silent_src, audio_out)
            assert aud_err.value.code == "storage.quota_exceeded"
    assert not audio_out.exists()

    # 6. R4-A02 OCR model download cleanup when actual downloaded assets exceed post-write headroom.
    ocr_models_dir = data_dir / "models" / "ocr"
    ocr_models_dir.mkdir(parents=True, exist_ok=True)
    # Give enough room for estimated 25 MiB? Instead shrink cap right after initial reserve via fake download size
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(storage.collect_storage_inventory().total_bytes + 30_000_000))
    config.reset_settings()

    class _GreedyRapidOCR:
        def __init__(self, params=None):
            d = Path(params["Global.model_root_dir"])
            d.mkdir(parents=True, exist_ok=True)
            (d / "greedy_det.onnx").write_bytes(b"O" * 35_000_000)

    import rapidocr as real_rapidocr

    monkeypatch.setattr(real_rapidocr, "RapidOCR", _GreedyRapidOCR)
    monkeypatch.setattr(ocr_mod, "_engines", {})
    with pytest.raises(WatchSkillError) as ocr_dl_err:
        ocr_mod._build_engine("default")
    assert ocr_dl_err.value.code == "storage.quota_exceeded"
    assert not (ocr_models_dir / "greedy_det.onnx").exists()


def test_r4_live_writer_swap_race_and_forget_lease_protection(
    tmp_path: Path, monkeypatch
) -> None:
    """R4-A03 & R4-A04: Concurrent get_video/doctor/clean cannot roll back a live writer mid-swap;
    forget_video refuses active read leases/unreadable guards; MCP/REST get_moment hold uninterrupted lease."""
    from PIL import Image as PILImage

    from watch_skill import watch as watch_mod
    from watch_skill.acquire import AcquireResult
    from watch_skill.acquire.sources import SourceKind
    from watch_skill.index import embeddings as emb_mod
    from watch_skill.index import store as idx_store
    from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata
    from watch_skill.transcribe.types import Segment, Transcript

    data_dir = tmp_path / "r4_race_data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "0")
    config.reset_settings()
    monkeypatch.setattr(emb_mod, "embed_texts", lambda texts, **_kw: [[0.1] * 384 for _ in texts])

    # 1. R4-A03 Live writer mid-swap paused BEFORE SQLite commit while get_video/doctor/clean/index run concurrently.
    src_live = tmp_path / "live_swap.mp4"
    src_live.write_bytes(b"LIVE_BYTES")
    other_src = tmp_path / "other_vid.mp4"
    other_src.write_bytes(b"OTHER_BYTES")
    meta = VideoMetadata(duration_seconds=4.0, width=64, height=64, fps=10.0, codec="h264", has_audio=False, size_bytes=10)

    old_f = tmp_path / "old_live.jpg"
    PILImage.new("RGB", (32, 32), (10, 20, 30)).save(old_f)
    res_old = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(src_live), kind=SourceKind.LOCAL_FILE, video_path=src_live, acquirer="local"),
        metadata=meta,
        perception=PerceptionResult(
            source=str(src_live), metadata=meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=old_f, scene_id=0, phash="0", reason="old")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="old live transcript")], source="captions"),
        work_dir=tmp_path,
    )
    vid_live = idx_store.index_watch_result(res_old, describe_scenes=False)

    new_f = tmp_path / "new_live.jpg"
    PILImage.new("RGB", (32, 32), (200, 10, 10)).save(new_f)
    res_new = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(src_live), kind=SourceKind.LOCAL_FILE, video_path=src_live, acquirer="local"),
        metadata=meta,
        perception=PerceptionResult(
            source=str(src_live), metadata=meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=new_f, scene_id=0, phash="1", reason="new")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="new live transcript")], source="captions"),
        work_dir=tmp_path,
    )
    other_f = tmp_path / "other.jpg"
    PILImage.new("RGB", (16, 16), (0, 250, 0)).save(other_f)
    res_other = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(other_src), kind=SourceKind.LOCAL_FILE, video_path=other_src, acquirer="local"),
        metadata=meta,
        perception=PerceptionResult(
            source=str(other_src), metadata=meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=other_f, scene_id=0, phash="2", reason="other")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="other transcript")], source="captions"),
        work_dir=tmp_path,
    )

    swapped_paused = threading.Event()
    allow_commit = threading.Event()
    writer_errors: list[BaseException] = []
    orig_insert_video = idx_store._insert_video

    def pausing_insert_video(conn, result, vid, frames_dir):
        if vid == vid_live:
            swapped_paused.set()
            assert allow_commit.wait(timeout=10.0), "timed out waiting to resume live writer"
        return orig_insert_video(conn, result, vid, frames_dir)

    monkeypatch.setattr(idx_store, "_insert_video", pausing_insert_video)

    def _run_live_writer():
        try:
            idx_store.index_watch_result(res_new, describe_scenes=False)
        except BaseException as exc:
            writer_errors.append(exc)

    wt = threading.Thread(target=_run_live_writer)
    wt.start()
    assert swapped_paused.wait(timeout=5.0)

    # Concurrent readers/maintenance/other-video index MUST NOT roll back paused writer!
    got_during_swap = idx_store.get_video(vid_live)
    assert got_during_swap is not None
    doc_check = doctor.check_index_integrity(fix=True)
    assert doc_check.status in {"ok", "warn"}
    clean_rep = clean.clean_orphan_frames(dry_run=False)
    assert clean_rep is not None
    vid_other = idx_store.index_watch_result(res_other, describe_scenes=False)
    assert vid_other != vid_live

    allow_commit.set()
    wt.join(timeout=10.0)
    assert writer_errors == []

    # Committed DB and on-disk frames must consistently contain new_live.jpg (zero dangling refs!).
    conn = __import__("watch_skill.index.db", fromlist=["connect"]).connect()
    try:
        rows = conn.execute("SELECT frame_path FROM scenes WHERE video_id = ?", (vid_live,)).fetchall()
        segs = conn.execute("SELECT text FROM segments WHERE video_id = ?", (vid_live,)).fetchall()
    finally:
        conn.close()
    assert [Path(r["frame_path"]).name for r in rows] == ["new_live.jpg"]
    assert all(Path(r["frame_path"]).is_file() for r in rows), f"dangling frame after concurrent ops: {rows}"
    assert [s["text"] for s in segs] == ["new live transcript"]

    # 2. R4-A04 forget_video refuses while an active read lease holds the video.
    with storage.artifact_read_lease([vid_live], purpose="active_reader_test"):
        with pytest.raises(WatchSkillError) as in_use_err:
            idx_store.forget_video(vid_live)
        assert in_use_err.value.code == "storage.in_use"
    assert idx_store.get_video(vid_live) is not None
    assert (data_dir / "frames" / vid_live / "new_live.jpg").is_file()

    # 3. R4-A04 forget_video fails closed when active_job_guards returns guards_readable=False.
    orig_guards = storage.active_job_guards
    monkeypatch.setattr(storage, "active_job_guards", lambda: (set(), set(), False))
    with pytest.raises(WatchSkillError) as busy_err:
        idx_store.forget_video(vid_live)
    assert busy_err.value.code == "storage.busy"
    assert idx_store.get_video(vid_live) is not None
    monkeypatch.setattr(storage, "active_job_guards", orig_guards)

    # 4. R4-A04 Uninterrupted protection in MCP & REST get_moment between core return and image buffering.
    gap_attempts_mcp: list[str] = []
    orig_frame_images = mcp_server._frame_images

    def forget_at_mcp_handoff(frame_paths, cap=None):
        try:
            idx_store.forget_video(vid_live)
            gap_attempts_mcp.append("deleted")
        except WatchSkillError as exc:
            gap_attempts_mcp.append(exc.code)
        return orig_frame_images(frame_paths, cap=cap)

    monkeypatch.setattr(mcp_server, "_frame_images", forget_at_mcp_handoff)
    mcp_res = mcp_server.get_moment(vid_live, "1")
    assert gap_attempts_mcp == ["storage.in_use"], f"handoff gap exposed in MCP get_moment: {gap_attempts_mcp}"
    assert any(hasattr(item, "to_image_content") for item in mcp_res)

    gap_attempts_rest: list[str] = []
    orig_frame_payload = __import__("watch_skill.surfaces.api.app", fromlist=["_frame_payload"])._frame_payload
    import watch_skill.surfaces.api.app as api_app_mod

    def forget_at_rest_handoff(frame_paths, inline, *, read_refs=()):
        try:
            idx_store.forget_video(vid_live)
            gap_attempts_rest.append("deleted")
        except WatchSkillError as exc:
            gap_attempts_rest.append(exc.code)
        return orig_frame_payload(frame_paths, inline, read_refs=read_refs)

    monkeypatch.setattr(api_app_mod, "_frame_payload", forget_at_rest_handoff)
    rest_client = TestClient(create_app())
    rest_resp = rest_client.get(f"/v1/videos/{vid_live}/moment", params={"timestamp": "1", "inline_frames": 1})
    assert rest_resp.status_code == 200
    assert gap_attempts_rest == ["storage.in_use"], f"handoff gap exposed in REST get_moment: {gap_attempts_rest}"
    assert rest_resp.json()["frames"][0].get("base64")

    # Once all leases are released cleanly, forget_video succeeds.
    forgotten = idx_store.forget_video(vid_live)
    assert forgotten["id"] == vid_live
    assert idx_store.get_video(vid_live) is None
    assert not (data_dir / "frames" / vid_live).exists()


def test_r5_bounded_writes_embeddings_fallback_and_augmentation_quota(
    tmp_path: Path, monkeypatch
) -> None:
    """R5-A01 & R5-A02: Conservative multi-stream external write bounds (pre-launch + live max observed),
    audio split/perception mid-write bounds, embeddings partial/foreign ONNX online reservation/rollback,
    and scene-description augmentation pre-commit rollback."""
    import shutil
    import threading
    import time

    from fastapi.testclient import TestClient  # noqa: F401
    from PIL import Image as PILImage

    from watch_skill import watch as watch_mod
    from watch_skill.acquire import AcquireResult, direct, ytdlp
    from watch_skill.acquire.sources import SourceKind
    from watch_skill.errors import WatchSkillError
    from watch_skill.index import embeddings as emb_mod
    from watch_skill.index import store as idx_store
    from watch_skill.perceive import hybrid as hybrid_mod
    from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata
    from watch_skill.transcribe import audio as audio_mod
    from watch_skill.transcribe.types import Segment, Transcript

    data_dir = tmp_path / "r5_quota_data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "0")
    config.reset_settings()

    # 1. R5-A01 ytdlp multi-stream conservative --max-filesize & pre-launch tiny headroom refusal.
    base_used = storage.collect_storage_inventory().total_bytes
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(base_used + 300_000))
    config.reset_settings()
    dl_dir = data_dir / "cache" / "ytdlp_agg"
    seen_args: list[list[str]] = []
    max_observed = 0
    stop_sample = threading.Event()

    def _sampler() -> None:
        nonlocal max_observed
        while not stop_sample.is_set():
            b = storage.safe_dir_bytes(dl_dir)
            if b > max_observed:
                max_observed = b
            time.sleep(0.005)

    def _compliant_ytdlp(args: list[str], url: str, timeout: float = 3600.0):
        import subprocess as _sp  # noqa: PLC0415

        seen_args.append(list(args))
        cap = int(args[args.index("--max-filesize") + 1]) if "--max-filesize" in args else 10**9
        if "--skip-download" in args:
            (dl_dir / "media.en.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nok\n", encoding="utf-8")
            return _sp.CompletedProcess(["yt-dlp"], 0, "", "")
        # Simulate simultaneous video stream + audio stream + merged mp4 obeying cap + metadata.
        v_part = dl_dir / "media.f137.mp4"
        a_part = dl_dir / "media.f140.m4a"
        v_part.write_bytes(b"V" * cap)
        a_part.write_bytes(b"A" * cap)
        time.sleep(0.03)
        merged = dl_dir / "media.mp4"
        merged.write_bytes(b"M" * cap)
        time.sleep(0.03)
        v_part.unlink(missing_ok=True)
        a_part.unlink(missing_ok=True)
        (dl_dir / "media.info.json").write_text('{"title":"agg","language":"en"}', encoding="utf-8")
        (dl_dir / "media.en.vtt").write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhi\n", encoding="utf-8")
        return _sp.CompletedProcess(["yt-dlp"], 0, "", "")

    monkeypatch.setattr(ytdlp, "_run_yt_dlp", _compliant_ytdlp)
    t_samp = threading.Thread(target=_sampler, daemon=True)
    t_samp.start()
    try:
        with storage.reserve_storage(estimated_bytes=200_000, purpose="ytdlp_agg", tracked_paths=[dl_dir]) as y_lease:
            res_dl = ytdlp._download_once(
                "https://example.com/v", dl_dir, audio_only=False, max_bytes=250_000, lease=y_lease
            )
    finally:
        stop_sample.set()
        t_samp.join(timeout=2.0)
    assert res_dl["video_path"].is_file()
    max_filesize_passed = int(seen_args[0][seen_args[0].index("--max-filesize") + 1])
    assert max_filesize_passed <= 250_000 // 3, f"expected conservative multi-stream cap, got {max_filesize_passed}"
    assert max_observed <= 250_000, f"peak observed {max_observed} exceeded aggregate budget 250000"

    # Pre-launch refusal when remaining headroom cannot fit minimal media+meta margin.
    spawned_tiny = 0

    def _fail_if_spawned(*_a, **_kw):
        nonlocal spawned_tiny
        spawned_tiny += 1
        raise AssertionError("yt-dlp should not launch under tiny headroom")

    monkeypatch.setattr(ytdlp, "_run_yt_dlp", _fail_if_spawned)
    tiny_dir = data_dir / "cache" / "ytdlp_tiny"
    with storage.reserve_storage(estimated_bytes=1, purpose="ytdlp_tiny", tracked_paths=[tiny_dir]) as t_lease:
        with pytest.raises(WatchSkillError) as tiny_err:
            ytdlp._download_once("https://example.com/v", tiny_dir, audio_only=False, max_bytes=256, lease=t_lease)
        assert tiny_err.value.code == "storage.quota_exceeded"
    assert spawned_tiny == 0

    # R5-A01 split_audio must pass -fs and refuse before launch when remaining headroom <= 0.
    split_cmds: list[list[str]] = []

    def _fake_split_sub(cmd, **_kw):
        import subprocess as _sp  # noqa: PLC0415

        split_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"C" * 512)
        return _sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(storage, "run_subprocess_with_storage_budget", _fake_split_sub)
    monkeypatch.setattr(audio_mod, "require_binary", lambda _n: Path("ffmpeg"))
    full_aud = tmp_path / "full.mp3"
    full_aud.write_bytes(b"FULL")
    split_work = data_dir / "tmp" / "split_ok"
    split_work.mkdir(parents=True, exist_ok=True)
    with storage.reserve_storage(estimated_bytes=50_000, purpose="split", tracked_paths=[split_work]) as s_lease:
        with storage.storage_lease_scope(s_lease):
            chunks = audio_mod.split_audio(full_aud, split_work, [(0.0, 2.0)])
    assert len(chunks) == 1
    assert "-fs" in split_cmds[0], f"split_audio omitted -fs bound: {split_cmds[0]}"

    # R5-A01 direct.ffmpeg_pull refuses before launch if max_bytes < 512.
    direct_spawned = 0
    monkeypatch.setattr(direct, "require_binary", lambda _n: Path("ffmpeg"))
    monkeypatch.setattr(
        storage, "run_subprocess_with_storage_budget",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("ffmpeg_pull must refuse tiny cap before launch")),
    )
    with pytest.raises(WatchSkillError) as dir_err:
        direct.ffmpeg_pull("https://example.com/a.mp4", data_dir / "cache" / "d.mp4", max_bytes=256)
    assert dir_err.value.code == "storage.quota_exceeded"
    assert direct_spawned == 0

    # 2. R5-A02 embeddings._get_model() must NOT zero-reserve or skip rollback when another model's .onnx exists.
    shutil.rmtree(dl_dir, ignore_errors=True)
    shutil.rmtree(split_work, ignore_errors=True)
    fast_dir = data_dir / "models" / "fastembed"
    foreign_dir = fast_dir / "models--other--foreign"
    foreign_dir.mkdir(parents=True, exist_ok=True)
    foreign_onnx = foreign_dir / "model.onnx"
    foreign_onnx.write_bytes(b"F" * 10_000)

    monkeypatch.setenv("WATCHSKILL_OFFLINE", "0")
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(storage.collect_storage_inventory().total_bytes + 40_000))
    config.reset_settings()
    monkeypatch.setattr(emb_mod, "_models", {})
    monkeypatch.setattr(emb_mod, "_unavailable", False)
    seen_emb_reserved: list[int] = []
    orig_reserve = storage.reserve_storage

    def _spy_reserve(*args, **kwargs):
        if kwargs.get("purpose") == "embedding_model_download":
            seen_emb_reserved.append(int(kwargs.get("estimated_bytes", 0)))
        return orig_reserve(*args, **kwargs)

    monkeypatch.setattr(storage, "reserve_storage", _spy_reserve)

    class _FakeTextEmbedding:
        def __init__(self, *, model_name: str, cache_dir: str, local_files_only: bool = False):
            if local_files_only:
                raise RuntimeError("missing target model locally")
            target_dir = Path(cache_dir) / "models--qdrant--target"
            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / "model.onnx").write_bytes(b"N" * 80_000)

    import fastembed as real_fastembed  # noqa: PLC0415

    monkeypatch.setattr(real_fastembed, "TextEmbedding", _FakeTextEmbedding)
    with pytest.raises(WatchSkillError) as emb_err:
        emb_mod._get_model("BAAI/bge-small-en-v1.5")
    assert emb_err.value.code == "storage.quota_exceeded"
    assert seen_emb_reserved and seen_emb_reserved[0] > 0, "foreign .onnx must not cause zero-byte online reservation"
    assert foreign_onnx.is_file(), "rollback must preserve pre-existing foreign model files"
    assert not (fast_dir / "models--qdrant--target").exists(), "oversized new model dir must roll back"

    # 3. R5-A02 index_watch_result(describe_scenes=True) must roll back scene descriptions BEFORE commit on quota overflow.
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "20000000")
    config.reset_settings()
    monkeypatch.setattr(emb_mod, "embed_texts", lambda texts, **_kw: [[0.1] * 384 for _ in texts])
    idx_src = tmp_path / "aug_quota.mp4"
    idx_src.write_bytes(b"AUG_SRC")
    idx_frame = tmp_path / "aug_frame.jpg"
    PILImage.new("RGB", (16, 16), (12, 34, 56)).save(idx_frame)
    meta_a = VideoMetadata(duration_seconds=4.0, width=64, height=64, fps=10.0, codec="h264", has_audio=False, size_bytes=7)
    res_aug = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(idx_src), kind=SourceKind.LOCAL_FILE, video_path=idx_src, acquirer="local"),
        metadata=meta_a,
        perception=PerceptionResult(
            source=str(idx_src), metadata=meta_a,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=idx_frame, scene_id=0, phash="0", reason="scene")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="baseline short")], source="captions"),
        work_dir=tmp_path,
    )
    # Pre-initialize index schema so base commit overhead stays minimal, while _maybe_describe_scenes bursts past cap.
    idx_db = __import__("watch_skill.index.db", fromlist=["connect"])
    idx_db.connect().close()
    tight_cap = storage.collect_storage_inventory().total_bytes + 96_000
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(tight_cap))
    config.reset_settings()
    describe_called = False

    def _huge_describe(conn, video_id):
        nonlocal describe_called
        describe_called = True
        row = conn.execute("SELECT id FROM scenes WHERE video_id = ? LIMIT 1", (video_id,)).fetchone()
        huge_desc = "DESCRIBE_OVERFLOW " * 12_000
        idx_store.set_scene_description(conn, int(row["id"]), huge_desc)

    monkeypatch.setattr(idx_store, "_maybe_describe_scenes", _huge_describe)
    with pytest.raises(WatchSkillError) as aug_err:
        idx_store.index_watch_result(res_aug, describe_scenes=True)
    assert describe_called is True
    assert aug_err.value.code == "storage.quota_exceeded"
    vid_a = idx_store.get_video(str(idx_src))["id"]
    c_chk = idx_db.connect()
    try:
        sc_rows = c_chk.execute("SELECT description FROM scenes WHERE video_id = ?", (vid_a,)).fetchall()
        fts_desc = c_chk.execute("SELECT text FROM fts WHERE video_id = ? AND kind = 'description'", (vid_a,)).fetchall()
    finally:
        c_chk.close()
    assert [r["description"] for r in sc_rows] == [None], f"description must roll back before commit: {sc_rows}"
    assert fts_desc == [], "FTS description row must roll back atomically"

    # 4. R5-A02 perception mid-extraction quota enforcement stops subsequent clusters & cleans temp frames.
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", str(storage.collect_storage_inventory().total_bytes + 30_000))
    config.reset_settings()
    perc_out = data_dir / "tmp" / "perc_mid_over" / "frames"
    cluster_calls = 0

    def _oversize_cluster(_ff, _vp, cluster, out_d: Path, cid: int, **_kw):
        nonlocal cluster_calls
        cluster_calls += 1
        out_d.mkdir(parents=True, exist_ok=True)
        for i, _t in enumerate(cluster):
            (out_d / f"hybrid_{cid:03d}_{i:04d}.jpg").write_bytes(b"J" * 25_000)
        return {}, []

    monkeypatch.setattr(hybrid_mod, "_need_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(hybrid_mod, "_extract_cluster", _oversize_cluster)
    with storage.reserve_storage(estimated_bytes=16_000, minimum_bytes=1, purpose="perc_mid", tracked_paths=[perc_out.parent]) as p_lease:
        with storage.storage_lease_scope(p_lease):
            with pytest.raises(WatchSkillError) as perc_err:
                hybrid_mod.extract_frames_at(
                    idx_src, [1.0, 2.0, 3.0, 20.0, 21.0, 22.0, 40.0, 41.0, 42.0], perc_out, max_concurrent=1
                )
            assert perc_err.value.code == "storage.quota_exceeded"
    assert 1 <= cluster_calls < 3, f"expected early abort across clusters, ran {cluster_calls}"
    assert not list(perc_out.glob("*")) if perc_out.exists() else True


def test_r5_fail_closed_read_lease_extension_and_reindex_consistency(
    tmp_path: Path, monkeypatch
) -> None:
    """R5-A03 & R5-A04: Fail-closed read-lease extension (never mutating self._refs on error),
    paused live writer forces structured busy on concurrent readers, and active read leases block
    frame directory replacement before _persist_frames mutates disk."""
    import threading

    from fastapi.testclient import TestClient
    from PIL import Image as PILImage

    from watch_skill import watch as watch_mod
    from watch_skill.acquire import AcquireResult
    from watch_skill.acquire.sources import SourceKind
    from watch_skill.errors import WatchSkillError
    from watch_skill.index import embeddings as emb_mod
    from watch_skill.index import retrieval as ret_mod
    from watch_skill.index import store as idx_store
    from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata
    from watch_skill.surfaces.api.app import create_app
    from watch_skill.surfaces.mcp import server as mcp_server
    from watch_skill.transcribe.types import Segment, Transcript

    data_dir = tmp_path / "r5_c9_data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    monkeypatch.setenv("WATCHSKILL_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("WATCHSKILL_DATA_MAX_BYTES", "0")
    config.reset_settings()
    monkeypatch.setattr(emb_mod, "embed_texts", lambda texts, **_kw: [[0.1] * 384 for _ in texts])

    alias_src = tmp_path / "alias_source.mp4"
    alias_src.write_bytes(b"ALIAS_VIDEO")
    meta = VideoMetadata(duration_seconds=4.0, width=32, height=32, fps=10.0, codec="h264", has_audio=False, size_bytes=11)

    old_img = tmp_path / "frame_old.jpg"
    PILImage.new("RGB", (32, 32), (220, 20, 20)).save(old_img)
    res_old = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(alias_src), kind=SourceKind.LOCAL_FILE, video_path=alias_src, acquirer="local"),
        metadata=meta,
        perception=PerceptionResult(
            source=str(alias_src), metadata=meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=old_img, scene_id=0, phash="0", reason="old")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="old red frame alpha")], source="captions"),
        work_dir=tmp_path,
    )
    vid = idx_store.index_watch_result(res_old, describe_scenes=False)

    # 1. R5-A03 Inject disk persistence failure during ActiveReadLease.protect -> fail closed & keep _refs intact.
    orig_write_atomic = storage._write_lease_atomic
    fail_next = True

    def _flaky_write_atomic(lease_path: Path, payload: dict):
        if (
            fail_next
            and lease_path.name.startswith("read_")
            and payload.get("purpose") == "alias_reader"
            and len(payload.get("protected_refs", [])) > 1
        ):
            raise OSError("simulated atomic write failure on extend")
        return orig_write_atomic(lease_path, payload)

    monkeypatch.setattr(storage, "_write_lease_atomic", _flaky_write_atomic)
    with storage.artifact_read_lease([str(alias_src)], purpose="alias_reader") as outer:
        assert outer is not None
        with pytest.raises(WatchSkillError) as ext_err:
            ret_mod.get_moment(str(alias_src), 1.0)
        assert ext_err.value.code == "storage.busy"
        assert vid not in outer._refs, "self._refs must NOT update before persisted lease write succeeds"

        # Retry once disk error clears -> extends cleanly & blocks forget_video(vid)!
        fail_next = False
        mom_ok = ret_mod.get_moment(str(alias_src), 1.0)
        assert vid in outer._refs
        assert Path(mom_ok.frames[0]["frame_path"]).is_file()
        with pytest.raises(WatchSkillError) as fg_err:
            idx_store.forget_video(vid)
        assert fg_err.value.code == "storage.in_use"

    # 2. R5-A04 Pause live writer AFTER _persist_frames swap & BEFORE DB commit; concurrent readers fail closed (storage.busy), zero torn frames.
    new_img = tmp_path / "frame_new.jpg"
    PILImage.new("RGB", (32, 32), (20, 20, 220)).save(new_img)
    res_new = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(alias_src), kind=SourceKind.LOCAL_FILE, video_path=alias_src, acquirer="local"),
        metadata=meta,
        perception=PerceptionResult(
            source=str(alias_src), metadata=meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=new_img, scene_id=0, phash="1", reason="new")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="new blue frame beta")], source="captions"),
        work_dir=tmp_path,
    )

    swapped = threading.Event()
    release_writer = threading.Event()
    w_errs: list[BaseException] = []
    orig_insert_vid = idx_store._insert_video

    def _pause_mid_swap(conn, result, v_id, frames_dir):
        if v_id == vid:
            swapped.set()
            assert release_writer.wait(timeout=10.0)
        return orig_insert_vid(conn, result, v_id, frames_dir)

    monkeypatch.setattr(idx_store, "_insert_video", _pause_mid_swap)

    def _writer_fn():
        try:
            idx_store.index_watch_result(res_new, describe_scenes=False)
        except BaseException as exc:
            w_errs.append(exc)

    t_w = threading.Thread(target=_writer_fn)
    t_w.start()
    assert swapped.wait(timeout=5.0)

    # All readers hitting paused swap receive structured storage.busy (never reading missing old_img).
    with pytest.raises(WatchSkillError) as gm_busy:
        ret_mod.get_moment(vid, 1.0)
    assert gm_busy.value.code == "storage.busy"
    with pytest.raises(WatchSkillError) as ask_busy:
        ret_mod.ask_video(vid, "frame")
    assert ask_busy.value.code == "storage.busy"

    mcp_busy = mcp_server.get_moment(vid, "1")
    assert any("storage.busy" in str(getattr(c, "text", c)) for c in mcp_busy)

    client = TestClient(create_app())
    r_busy = client.get(f"/v1/videos/{vid}/moment", params={"timestamp": "1", "inline_frames": 1})
    assert r_busy.status_code in {409, 503}
    assert r_busy.json()["detail"]["error"] == "storage.busy"

    release_writer.set()
    t_w.join(timeout=10.0)
    assert w_errs == []
    monkeypatch.setattr(idx_store, "_insert_video", orig_insert_vid)

    # 3. R5-A04 Active read lease holds vid FIRST -> concurrent re-index refuses BEFORE replacing frames/<vid>.
    res_v3 = watch_mod.WatchResult(
        acquisition=AcquireResult(source=str(alias_src), kind=SourceKind.LOCAL_FILE, video_path=alias_src, acquirer="local"),
        metadata=meta,
        perception=PerceptionResult(
            source=str(alias_src), metadata=meta,
            frames=[Frame(index=0, timestamp_seconds=1.0, path=old_img, scene_id=0, phash="2", reason="v3")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=[Segment(start=0.0, end=1.0, text="v3 gamma")], source="captions"),
        work_dir=tmp_path,
    )
    committed_frame_bytes = (data_dir / "frames" / vid / "frame_new.jpg").read_bytes()
    with storage.artifact_read_lease([vid], purpose="get_moment"):
        with pytest.raises(WatchSkillError) as writer_blocked:
            idx_store.index_watch_result(res_v3, describe_scenes=False)
        assert writer_blocked.value.code == "storage.in_use"
        assert (data_dir / "frames" / vid / "frame_new.jpg").read_bytes() == committed_frame_bytes
        assert not (data_dir / "frames" / vid / "frame_old.jpg").exists()

    # After reader releases lease, re-index succeeds cleanly.
    idx_store.index_watch_result(res_v3, describe_scenes=False)
    assert (data_dir / "frames" / vid / "frame_old.jpg").is_file()


def test_r5_inventory_ignores_vanished_ephemeral_entries_while_failing_closed_on_permission_error(
    tmp_path: Path, monkeypatch
) -> None:
    """Transient FileNotFoundError (e.g. concurrent SQLite index.db-journal vanish during os.scandir)
    must not abort inventory with storage.quota_exceeded, whereas PermissionError still fails closed."""
    data_dir = tmp_path / "r5_enoent_data"
    data_dir.mkdir()
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(data_dir))
    config.reset_settings()
    (data_dir / "stable.bin").write_bytes(b"S" * 128)
    sub = data_dir / "frames" / "v1"
    sub.mkdir(parents=True)
    (sub / "f0.jpg").write_bytes(b"F" * 64)

    class _VanishingEntry:
        def __init__(self, path: Path, mode: str) -> None:
            self.name = path.name
            self.path = str(path)
            self._mode = mode

        def is_dir(self, *, follow_symlinks: bool = False) -> bool:
            if self._mode == "enoent_stat":
                raise FileNotFoundError(self.path)
            if self._mode == "perm":
                raise PermissionError(self.path)
            return False

        def is_file(self, *, follow_symlinks: bool = False) -> bool:
            return False

        def stat(self, *, follow_symlinks: bool = False):
            raise FileNotFoundError(self.path)

    real_scandir = os.scandir

    class _ScandirWithExtra:
        def __init__(self, real_it, extras):
            self._real_it = real_it
            self._extras = extras

        def __enter__(self):
            real_entries = list(self._real_it.__enter__())
            return iter([*real_entries, *self._extras])

        def __exit__(self, *args):
            return self._real_it.__exit__(*args)

    def _scandir_vanish(path):
        it = real_scandir(path)
        p = Path(path)
        if p == data_dir:
            return _ScandirWithExtra(it, [_VanishingEntry(data_dir / "index.db-journal", "enoent_stat")])
        if p == sub:
            return _ScandirWithExtra(it, [_VanishingEntry(sub / ".tmp_frame", "enoent_stat")])
        return it

    monkeypatch.setattr(os, "scandir", _scandir_vanish)
    total_sub, sub_inc, sub_errs = storage.safe_dir_bytes_checked(sub)
    assert sub_inc is False and sub_errs == [] and total_sub == 64

    inv = storage.collect_storage_inventory(include_reservations=False)
    assert inv.incomplete is False and inv.inventory_errors == []
    assert inv.total_bytes >= 192

    # PermissionError MUST still mark inventory incomplete (fail-closed).
    def _scandir_perm(path):
        it = real_scandir(path)
        if Path(path) == data_dir:
            return _ScandirWithExtra(it, [_VanishingEntry(data_dir / "locked_file", "perm")])
        return it

    monkeypatch.setattr(os, "scandir", _scandir_perm)
    inv_perm = storage.collect_storage_inventory(include_reservations=False)
    assert inv_perm.incomplete is True
    assert any("locked_file" in e for e in inv_perm.inventory_errors)





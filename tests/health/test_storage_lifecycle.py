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



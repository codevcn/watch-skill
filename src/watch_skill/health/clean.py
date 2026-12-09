"""Disk housekeeping: bounded caches, orphan removal, temp TTL, legacy cleanup, and explicit video eviction."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from watch_skill.config import get_settings
from watch_skill.errors import ConfigError
from watch_skill.health.storage import (
    _LEGACY_DATA_ENTRIES,
    active_job_guards,
    atomic_delete_dir,
    collect_storage_inventory,
    is_symlink_or_junction,
    recover_incomplete_deletions,
    safe_dir_bytes,
    storage_lock,
)


@dataclass
class CleanReport:
    """What clean did (or would do, in dry-run)."""

    freed_bytes: int = 0
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "freed_bytes": self.freed_bytes,
            "freed_human": f"{self.freed_bytes / 1024**2:.1f} MiB",
            "removed": self.removed,
            "kept_count": len(self.kept),
            "warnings": self.warnings,
        }


def _remove(directory: Path, report: CleanReport, dry_run: bool) -> None:
    if is_symlink_or_junction(directory):
        report.kept.append(f"{directory} (skipped: symlink/junction)")
        report.warnings.append(f"skipped symlink/junction {directory}")
        return
    size = safe_dir_bytes(directory) if directory.is_dir() else (
        directory.stat().st_size if directory.is_file() else 0
    )
    if not dry_run:
        if directory.is_dir():
            atomic_delete_dir(directory)
        else:
            directory.unlink(missing_ok=True)
    report.freed_bytes += size
    report.removed.append(str(directory))


def clean_cache(all_entries: bool = False, dry_run: bool = False) -> CleanReport:
    """Evict the download cache: LRU-to-cap by default, everything (except active jobs) with all_entries."""
    from watch_skill.acquire.cache import ENTRY_FILE

    report = CleanReport()
    with storage_lock():
        cache_dir = get_settings().cache_dir
        if not cache_dir.is_dir() or is_symlink_or_junction(cache_dir):
            return report

        _, protected_keys, jobs_ok = active_job_guards()
        if not jobs_ok:
            report.warnings.append("jobs.db unreadable; keeping all cache entries conservatively")

        entries: list[tuple[float, Path]] = []
        for d in cache_dir.iterdir():
            if not d.is_dir():
                continue
            if is_symlink_or_junction(d):
                report.kept.append(f"{d} (skipped: symlink/junction)")
                report.warnings.append(f"skipped symlink/junction {d}")
                continue
            if not jobs_ok or d.name in protected_keys:
                report.kept.append(str(d))
                continue
            meta = d / ENTRY_FILE
            mtime = meta.stat().st_mtime if meta.is_file() else d.stat().st_mtime
            entries.append((mtime, d))

        entries.sort(key=lambda item: item[0])  # oldest first
        if all_entries:
            for _, entry in entries:
                _remove(entry, report, dry_run)
            return report

        cap = get_settings().cache_max_bytes
        total = sum(safe_dir_bytes(d) for _, d in entries)
        for _, entry in entries:
            if total <= cap:
                report.kept.append(str(entry))
                continue
            size = safe_dir_bytes(entry)
            _remove(entry, report, dry_run)
            total -= size
    return report


def clean_orphan_frames(dry_run: bool = False) -> CleanReport:
    """Remove frame dirs whose video is no longer in the index (preserving active jobs)."""
    from watch_skill.index.db import connect

    report = CleanReport()
    with storage_lock():
        frames_root = get_settings().data_dir / "frames"
        if not frames_root.is_dir() or is_symlink_or_junction(frames_root):
            return report
        protected_refs, _, jobs_ok = active_job_guards()
        if not jobs_ok:
            report.warnings.append("jobs.db unreadable; refusing destructive orphan sweep")
            return report

        conn = connect()
        try:
            known = {r["id"] for r in conn.execute("SELECT id FROM videos")}
        finally:
            conn.close()

        for directory in frames_root.iterdir():
            if not directory.is_dir():
                continue
            if is_symlink_or_junction(directory):
                report.kept.append(f"{directory} (skipped: symlink/junction)")
                report.warnings.append(f"skipped symlink/junction {directory}")
                continue
            if directory.name in known or directory.name in protected_refs:
                report.kept.append(str(directory))
            else:
                _remove(directory, report, dry_run)
    return report


def clean_tmp(all_entries: bool = False, dry_run: bool = False) -> CleanReport:
    """Clean expired temp files in ``<data_dir>/tmp`` and resume interrupted ``.deleting.*`` cleanup."""
    report = CleanReport()
    settings = get_settings()
    with storage_lock():
        rem_cnt, rem_bytes = recover_incomplete_deletions(settings.data_dir, dry_run=dry_run)
        if rem_cnt:
            report.freed_bytes += rem_bytes
            report.removed.append(f".deleting.* ({rem_cnt} tombstones)")

        tmp_root = settings.tmp_dir
        if not tmp_root.is_dir() or is_symlink_or_junction(tmp_root):
            return report

        protected_refs, _, jobs_ok = active_job_guards()
        cutoff = time.time() - max(60, int(settings.temp_ttl_seconds))
        for item in tmp_root.iterdir():
            if is_symlink_or_junction(item):
                report.kept.append(f"{item} (skipped: symlink/junction)")
                report.warnings.append(f"skipped symlink/junction {item}")
                continue
            if not jobs_ok or item.name in protected_refs:
                report.kept.append(str(item))
                continue
            try:
                mtime = os.lstat(item).st_mtime
            except OSError:
                continue
            if all_entries or mtime <= cutoff:
                _remove(item, report, dry_run)
            else:
                report.kept.append(str(item))
    return report


def clean_legacy(dry_run: bool = False, yes: bool = False) -> CleanReport:
    """Remove legacy pre-2.0 folders inside ``<data_dir>`` when explicitly confirmed."""
    if not dry_run and not yes:
        raise ConfigError(
            "removing legacy directories requires explicit confirmation (--yes)",
            code="clean.confirmation_required",
            fix="run `watch-skill clean --legacy --dry-run` to preview or add `--yes` to delete",
        )
    report = CleanReport()
    with storage_lock():
        root = get_settings().data_dir
        if not root.is_dir():
            return report
        for name in sorted(_LEGACY_DATA_ENTRIES):
            cand = root / name
            if cand.exists() or is_symlink_or_junction(cand):
                _remove(cand, report, dry_run)
    return report


def evict_indexed_videos(
    target_bytes: int | None = None,
    *,
    dry_run: bool = False,
    yes: bool = False,
) -> CleanReport:
    """Explicitly evict indexed videos (oldest first) via cascading ``forget_video``.

    Never deletes without ``--yes`` unless ``--dry-run`` is passed. Skips any
    video owned by an active/queued job.
    """
    if not dry_run and not yes:
        raise ConfigError(
            "evicting indexed videos requires explicit confirmation (--yes)",
            code="clean.confirmation_required",
            fix="run `watch-skill clean --evict-videos --dry-run` to preview or add `--yes` to evict",
        )

    from watch_skill.index.db import connect
    from watch_skill.index.store import forget_video
    from watch_skill.index.usage import index_usage

    report = CleanReport()
    with storage_lock():
        protected_refs, _, jobs_ok = active_job_guards()
        if not jobs_ok:
            report.warnings.append("jobs.db unreadable; refusing eviction of indexed videos")
            return report

        inv = collect_storage_inventory()
        quota = get_settings().data_max_bytes
        bytes_to_free = (
            max(0, int(target_bytes))
            if target_bytes is not None
            else (max(0, inv.total_bytes - quota) if quota > 0 else 0)
        )
        if bytes_to_free <= 0:
            return report

        usage_by_id = {v.video_id: v.total_bytes for v in index_usage().videos}
        conn = connect()
        try:
            rows = conn.execute(
                "SELECT id, source, title FROM videos "
                "ORDER BY COALESCE(last_analyzed_at, created_at, '') ASC, duration_seconds DESC"
            ).fetchall()
        finally:
            conn.close()

        freed = 0
        for row in rows:
            vid = str(row["id"])
            src = str(row["source"])
            if vid in protected_refs or src in protected_refs:
                report.kept.append(vid)
                continue
            if freed >= bytes_to_free:
                report.kept.append(vid)
                continue
            est = usage_by_id.get(vid, 0)
            if not dry_run:
                forget_video(vid)
            report.removed.append(vid)
            freed += est
            report.freed_bytes += est
    return report


def clean_all(dry_run: bool = False) -> dict[str, CleanReport]:
    """Run safe automatic cleanup: cache-to-cap, orphan frames, expired tmp, interrupted deletes."""
    with storage_lock():
        return {
            "cache": clean_cache(all_entries=False, dry_run=dry_run),
            "orphans": clean_orphan_frames(dry_run=dry_run),
            "tmp": clean_tmp(all_entries=False, dry_run=dry_run),
        }

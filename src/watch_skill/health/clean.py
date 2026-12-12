"""Disk housekeeping: bounded caches, orphan removal, temp TTL, legacy cleanup, and explicit video eviction."""
from __future__ import annotations

import os
import sqlite3
import time
from contextlib import nullcontext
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
    readonly_sqlite_snapshot,
    recover_incomplete_deletions_checked,
    safe_dir_bytes,
    safe_dir_bytes_checked,
    storage_lock,
    validate_managed_path,
)


@dataclass
class CleanReport:
    """What clean did (or would do, in dry-run)."""

    freed_bytes: int = 0
    estimated_reclaimable_bytes: int = 0
    actual_reclaimed_bytes: int = 0
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cap_reached: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "freed_bytes": self.freed_bytes,
            "freed_human": f"{self.freed_bytes / 1024**2:.1f} MiB",
            "estimated_reclaimable_bytes": self.estimated_reclaimable_bytes,
            "actual_reclaimed_bytes": self.actual_reclaimed_bytes,
            "removed": self.removed,
            "kept_count": len(self.kept),
            "failed": self.failed,
            "warnings": self.warnings,
            "cap_reached": self.cap_reached,
        }


def _maybe_lock(dry_run: bool):
    return nullcontext() if dry_run else storage_lock()


def _remove(directory: Path, report: CleanReport, dry_run: bool, *, managed_root: Path | None = None) -> int:
    root = managed_root or directory.parent
    ok_path, reason_path = validate_managed_path(root, directory)
    if not ok_path:
        report.kept.append(f"{directory} (skipped: {reason_path})")
        report.warnings.append(reason_path)
        return 0
    is_dir = directory.is_dir()
    if is_dir:
        est_size, inc, errs = safe_dir_bytes_checked(directory)
        if inc:
            report.warnings.extend(errs[:3])
            if not dry_run:
                report.failed.append(str(directory))
                report.kept.append(f"{directory} (skipped: incomplete inventory)")
                return 0
    elif directory.is_file():
        try:
            est_size = directory.stat().st_size
        except OSError as exc:
            report.failed.append(str(directory))
            report.warnings.append(f"failed to stat {directory}: {exc}")
            return 0
    else:
        return 0

    report.estimated_reclaimable_bytes += est_size
    if dry_run:
        report.freed_bytes += est_size
        report.removed.append(str(directory))
        return est_size

    if is_dir:
        deleted, actual = atomic_delete_dir(directory)
        report.actual_reclaimed_bytes += actual
        report.freed_bytes += actual
        if deleted:
            report.removed.append(str(directory))
        else:
            report.failed.append(str(directory))
            report.warnings.append(f"failed or incomplete deletion for {directory}")
        return actual

    try:
        directory.unlink()
        actual = est_size
        report.actual_reclaimed_bytes += actual
        report.freed_bytes += actual
        report.removed.append(str(directory))
        return actual
    except OSError as exc:
        report.failed.append(str(directory))
        report.warnings.append(f"failed to remove {directory}: {exc}")
        return 0


def clean_cache(all_entries: bool = False, dry_run: bool = False) -> CleanReport:
    """Evict the download cache: LRU-to-cap by default, everything (except active jobs) with all_entries."""
    from watch_skill.acquire.cache import ENTRY_FILE

    report = CleanReport()
    with _maybe_lock(dry_run):
        root = get_settings().data_dir
        cache_dir = get_settings().cache_dir
        ok_root, reason_root = validate_managed_path(root, cache_dir)
        if not ok_root:
            report.warnings.append(reason_root)
            return report
        if not cache_dir.is_dir():
            return report

        _, protected_keys, jobs_ok = active_job_guards()
        if not jobs_ok:
            report.warnings.append("jobs/leases unreadable; keeping all cache entries conservatively")

        protected_bytes = 0
        entries: list[tuple[float, Path, int]] = []
        for d in cache_dir.iterdir():
            if not d.is_dir():
                continue
            if is_symlink_or_junction(d):
                report.kept.append(f"{d} (skipped: symlink/junction)")
                report.warnings.append(f"skipped symlink/junction {d}")
                continue
            size, inc, errs = safe_dir_bytes_checked(d)
            if inc:
                report.warnings.extend(errs[:2])
            if not jobs_ok or inc or d.name in protected_keys:
                report.kept.append(str(d))
                protected_bytes += size
                continue
            meta = d / ENTRY_FILE
            mtime = meta.stat().st_mtime if meta.is_file() else d.stat().st_mtime
            entries.append((mtime, d, size))

        entries.sort(key=lambda item: item[0])  # oldest first
        if all_entries:
            for _, entry, _ in entries:
                _remove(entry, report, dry_run, managed_root=root)
            if protected_bytes > 0:
                cap = get_settings().cache_max_bytes
                if cap >= 0 and protected_bytes > cap:
                    report.cap_reached = False
                    report.warnings.append(
                        f"cache cap ({cap} B) cannot be reached: protected entries occupy {protected_bytes} B"
                    )
            return report

        cap = get_settings().cache_max_bytes
        total = protected_bytes + sum(size for _, _, size in entries)
        for _, entry, size in entries:
            if total <= cap:
                report.kept.append(str(entry))
                continue
            reclaimed = _remove(entry, report, dry_run, managed_root=root)
            total -= size if dry_run else reclaimed
        if total > cap:
            report.cap_reached = False
            report.warnings.append(
                f"cache cap ({cap} B) not reached: {total} B remain (protected={protected_bytes} B)"
            )
    return report


def clean_orphan_frames(dry_run: bool = False) -> CleanReport:
    """Remove frame dirs whose video is no longer in the index (preserving active jobs)."""
    from watch_skill.index.db import connect
    from watch_skill.index.store import recover_frame_swap_journals

    report = CleanReport()
    settings = get_settings()
    with _maybe_lock(dry_run):
        root = settings.data_dir
        frames_root = root / "frames"
        ok_root, reason_root = validate_managed_path(root, frames_root)
        if not ok_root:
            report.warnings.append(reason_root)
            return report
        if not frames_root.is_dir():
            return report
        if not dry_run:
            recover_frame_swap_journals(dry_run=False)
        protected_refs, _, jobs_ok = active_job_guards()
        if not jobs_ok:
            report.warnings.append("jobs/leases unreadable; refusing destructive orphan sweep")
            return report

        if dry_run:
            db_path = settings.index_path
            if not db_path.is_file():
                known: set[str] = set()
            else:
                try:
                    with readonly_sqlite_snapshot(db_path) as conn:
                        if conn is None:
                            report.warnings.append("index.db unreadable in dry-run; refusing speculative orphan listing")
                            return report
                        known = {str(r["id"]) for r in conn.execute("SELECT id FROM videos")}
                except (sqlite3.Error, OSError):
                    report.warnings.append("index.db unreadable in dry-run; refusing speculative orphan listing")
                    return report
        else:
            conn = connect()
            try:
                known = {r["id"] for r in conn.execute("SELECT id FROM videos")}
            finally:
                conn.close()

        for directory in frames_root.iterdir():
            if not directory.is_dir():
                continue
            if directory.name.startswith("."):
                report.kept.append(str(directory))
                continue
            if is_symlink_or_junction(directory):
                report.kept.append(f"{directory} (skipped: symlink/junction)")
                report.warnings.append(f"skipped symlink/junction {directory}")
                continue
            if directory.name in known or directory.name in protected_refs:
                report.kept.append(str(directory))
            else:
                _remove(directory, report, dry_run, managed_root=root)
    return report


def clean_tmp(all_entries: bool = False, dry_run: bool = False) -> CleanReport:
    """Clean expired temp files in ``<data_dir>/tmp`` and resume interrupted ``.deleting.*`` cleanup."""
    report = CleanReport()
    settings = get_settings()
    with _maybe_lock(dry_run):
        root = settings.data_dir
        rem_cnt, rem_bytes, rem_failed, rem_warnings = recover_incomplete_deletions_checked(root, dry_run=dry_run)
        report.failed.extend(rem_failed)
        report.warnings.extend(rem_warnings)
        if rem_cnt:
            report.estimated_reclaimable_bytes += rem_bytes
            if not dry_run:
                report.actual_reclaimed_bytes += rem_bytes
            report.freed_bytes += rem_bytes
            report.removed.append(f".deleting.* ({rem_cnt} tombstones)")

        tmp_root = settings.tmp_dir
        ok_tmp, reason_tmp = validate_managed_path(root, tmp_root)
        if not ok_tmp:
            report.warnings.append(reason_tmp)
            return report
        if not tmp_root.is_dir():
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
                _remove(item, report, dry_run, managed_root=root)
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
    with _maybe_lock(dry_run):
        root = get_settings().data_dir
        ok_root, reason_root = validate_managed_path(root)
        if not ok_root:
            report.warnings.append(reason_root)
            return report
        if not root.is_dir():
            return report
        for name in sorted(_LEGACY_DATA_ENTRIES):
            cand = root / name
            if cand.exists() or is_symlink_or_junction(cand):
                _remove(cand, report, dry_run, managed_root=root)
    return report


def evict_indexed_videos(
    target_bytes: int | None = None,
    *,
    dry_run: bool = False,
    yes: bool = False,
) -> CleanReport:
    """Explicitly evict indexed videos (oldest first) via cascading ``forget_video``.

    Never deletes without ``--yes`` unless ``--dry-run`` is passed. Skips any
    video owned by an active/queued job or active storage lease.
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
    settings = get_settings()
    with _maybe_lock(dry_run):
        ok_root, reason_root = validate_managed_path(settings.data_dir)
        if not ok_root:
            report.warnings.append(reason_root)
            return report
        protected_refs, _, jobs_ok = active_job_guards()
        if not jobs_ok:
            report.warnings.append("jobs/leases unreadable; refusing eviction of indexed videos")
            return report

        inv = collect_storage_inventory()
        if inv.incomplete:
            report.warnings.append("storage inventory incomplete; refusing eviction of indexed videos")
            return report
        quota = settings.data_max_bytes
        bytes_to_free = (
            max(0, int(target_bytes))
            if target_bytes is not None
            else (max(0, inv.total_bytes - quota) if quota > 0 else 0)
        )
        if bytes_to_free <= 0:
            return report

        if dry_run:
            db_path = settings.index_path
            if not db_path.is_file():
                return report
            try:
                with readonly_sqlite_snapshot(db_path) as conn:
                    if conn is None:
                        report.warnings.append("index.db unreadable in dry-run; skipping video eviction preview")
                        return report
                    rows = conn.execute(
                        "SELECT id, source, title, frames_dir FROM videos "
                        "ORDER BY COALESCE(last_analyzed_at, created_at, '') ASC, duration_seconds DESC"
                    ).fetchall()
            except (sqlite3.Error, OSError):
                report.warnings.append("index.db unreadable in dry-run; skipping video eviction preview")
                return report
            usage_by_id = {
                str(r["id"]): safe_dir_bytes(Path(r["frames_dir"])) if r["frames_dir"] else 0
                for r in rows
            }
        else:
            usage_by_id = {v.video_id: v.total_bytes for v in index_usage().videos}
            conn = connect()
            try:
                rows = conn.execute(
                    "SELECT id, source, title FROM videos "
                    "ORDER BY COALESCE(last_analyzed_at, created_at, '') ASC, duration_seconds DESC"
                ).fetchall()
            finally:
                conn.close()

        reclaimed_total = 0
        for row in rows:
            vid = str(row["id"])
            src = str(row["source"])
            if vid in protected_refs or src in protected_refs:
                report.kept.append(vid)
                continue
            if reclaimed_total >= bytes_to_free:
                report.kept.append(vid)
                continue
            est = usage_by_id.get(vid, 0)
            report.estimated_reclaimable_bytes += est
            if dry_run:
                report.removed.append(vid)
                report.freed_bytes += est
                reclaimed_total += est
                continue

            before_bytes = collect_storage_inventory(include_reservations=False).total_bytes
            forget_video(vid)
            after_bytes = collect_storage_inventory(include_reservations=False).total_bytes
            actual = max(0, before_bytes - after_bytes)
            report.removed.append(vid)
            report.actual_reclaimed_bytes += actual
            report.freed_bytes += actual
            reclaimed_total += actual
    return report


def clean_all(dry_run: bool = False) -> dict[str, CleanReport]:
    """Run safe automatic cleanup: cache-to-cap, orphan frames, expired tmp, interrupted deletes."""
    with _maybe_lock(dry_run):
        return {
            "cache": clean_cache(all_entries=False, dry_run=dry_run),
            "orphans": clean_orphan_frames(dry_run=dry_run),
            "tmp": clean_tmp(all_entries=False, dry_run=dry_run),
        }

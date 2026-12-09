"""Safe storage lifecycle: cross-process locking, full inventory, quota reservation,
reparse-point/symlink guards, active-job protection, and atomic tombstone deletion.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from watch_skill.config import get_settings
from watch_skill.errors import WatchSkillError

_DELETING_PREFIX = ".deleting."
_LEGACY_DATA_ENTRIES = frozenset({"workspace", "live", "sessions", "observer", "bridge"})

_THREAD_LOCK_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_PROCESS_LOCK_DEPTH = threading.local()


@dataclass
class StorageInventory:
    """Complete byte accounting across <data_dir> with quota and free-space status."""

    data_dir: str
    categories: dict[str, int]
    total_bytes: int
    quota_bytes: int
    cache_max_bytes: int
    warn_ratio: float
    usage_ratio: float
    warning: bool
    over_quota: bool
    volume_free_bytes: int
    min_free_bytes: int
    low_free_space: bool
    deleting_remnants: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["usage_ratio"] = round(self.usage_ratio, 4)
        return payload


def is_symlink_or_junction(path: Path) -> bool:
    """True when ``path`` is a POSIX/Windows symlink OR Windows NTFS junction/reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & reparse)


def safe_dir_bytes(path: Path) -> int:
    """Sum file bytes beneath ``path`` without ever traversing symlinks or NTFS junctions."""
    if not path.exists() or is_symlink_or_junction(path):
        return 0
    if path.is_file():
        try:
            return os.lstat(path).st_size
        except OSError:
            return 0
    total = 0
    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    if is_symlink_or_junction(entry_path):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry_path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _remove_tree_no_follow(root: Path) -> None:
    """Delete files and subdirectories inside ``root`` without descending into symlinks/junctions."""
    if not root.exists():
        return
    if is_symlink_or_junction(root):
        return
    for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
        cur_path = Path(current)
        # Never traverse into symlinked/junctioned subdirs.
        safe_dirs: list[str] = []
        for d in dirs:
            dp = cur_path / d
            if is_symlink_or_junction(dp):
                # Do not follow or delete targets behind external reparse points.
                continue
            safe_dirs.append(d)
        for fn in files:
            fp = cur_path / fn
            if is_symlink_or_junction(fp):
                continue
            try:
                fp.unlink(missing_ok=True)
            except OSError:
                pass
        for d in safe_dirs:
            dp = cur_path / d
            try:
                dp.rmdir()
            except OSError:
                pass
    try:
        root.rmdir()
    except OSError:
        pass


def atomic_delete_dir(target: Path) -> tuple[bool, int]:
    """Safely remove ``target`` via atomic rename to ``.deleting.<uuid>``.

    Returns ``(deleted, bytes_reclaimed)``. Refuses to follow or delete targets
    of symlinks or Windows junctions.
    """
    if not target.exists():
        return False, 0
    if is_symlink_or_junction(target):
        return False, 0
    size = safe_dir_bytes(target)
    tombstone = target.parent / f"{_DELETING_PREFIX}{uuid.uuid4().hex[:10]}"
    try:
        os.replace(target, tombstone)
    except OSError:
        # Cross-device or locked handle fallback: remove contents safely in place.
        _remove_tree_no_follow(target)
        return not target.exists(), size
    _remove_tree_no_follow(tombstone)
    return True, size


def recover_incomplete_deletions(data_dir: Path | None = None, *, dry_run: bool = False) -> tuple[int, int]:
    """Resume interrupted ``.deleting.*`` tombstones inside ``data_dir``.

    Returns ``(count, reclaimed_bytes)``.
    """
    root = data_dir or get_settings().data_dir
    if not root.is_dir():
        return 0, 0
    count = 0
    reclaimed = 0
    scan_roots = [root, root / "cache", root / "frames", root / "tmp"]
    for parent in scan_roots:
        if not parent.is_dir() or is_symlink_or_junction(parent):
            continue
        try:
            with os.scandir(parent) as it:
                for entry in it:
                    if not entry.name.startswith(_DELETING_PREFIX):
                        continue
                    ep = Path(entry.path)
                    if is_symlink_or_junction(ep):
                        continue
                    sz = safe_dir_bytes(ep) if ep.is_dir() else (ep.stat().st_size if ep.is_file() else 0)
                    count += 1
                    reclaimed += sz
                    if not dry_run:
                        if ep.is_dir():
                            _remove_tree_no_follow(ep)
                        else:
                            ep.unlink(missing_ok=True)
        except OSError:
            continue
    return count, reclaimed


def _acquire_file_lock(fd: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _release_file_lock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def storage_lock(timeout: float = 30.0) -> Iterator[None]:
    """Cross-process + thread-reentrant lock protecting quota & cleanup mutations."""
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = (settings.data_dir / ".storage.lock").resolve()

    depth_map = getattr(_PROCESS_LOCK_DEPTH, "depths", None)
    if depth_map is None:
        depth_map = {}
        _PROCESS_LOCK_DEPTH.depths = depth_map

    if depth_map.get(lock_path, 0) > 0:
        depth_map[lock_path] += 1
        try:
            yield
        finally:
            depth_map[lock_path] -= 1
        return

    with _THREAD_LOCK_GUARD:
        tlock = _THREAD_LOCKS.setdefault(lock_path, threading.RLock())

    with tlock:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            # Ensure at least 1 byte exists for msvcrt byte-range locking.
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\x00")
            deadline = time.monotonic() + max(0.1, timeout)
            while not _acquire_file_lock(fd):
                if time.monotonic() >= deadline:
                    raise WatchSkillError(
                        f"timed out waiting for storage lock ({lock_path})",
                        code="storage.lock_timeout",
                        fix="wait for concurrent download/clean jobs to finish and retry",
                    )
                time.sleep(0.05)
            depth_map[lock_path] = 1
            try:
                yield
            finally:
                depth_map[lock_path] = 0
                _release_file_lock(fd)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


def active_job_guards() -> tuple[set[str], set[str], bool]:
    """Inspect existing jobs.db (read-only) for active jobs.

    Returns ``(protected_refs, protected_cache_keys, jobs_readable)``.
    Does NOT create ``jobs.db`` if absent.
    """
    from watch_skill.acquire.cache import cache_key  # noqa: PLC0415
    from watch_skill.jobs.db import jobs_path  # noqa: PLC0415

    db_file = jobs_path()
    if not db_file.is_file():
        return set(), set(), True

    protected_refs: set[str] = set()
    protected_keys: set[str] = set()
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return set(), set(), False
    try:
        import json  # noqa: PLC0415

        rows = conn.execute(
            "SELECT job_id, result_ref, payload_json FROM jobs "
            "WHERE state IN ('queued','running','cancelling')"
        ).fetchall()
        for row in rows:
            protected_refs.add(str(row["job_id"]))
            if row["result_ref"]:
                protected_refs.add(str(row["result_ref"]))
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            src = payload.get("source")
            if isinstance(src, str) and src.strip():
                protected_keys.add(cache_key(src))
                protected_refs.add(src)
            for src_item in payload.get("sources", []) or []:
                if isinstance(src_item, str) and src_item.strip():
                    protected_keys.add(cache_key(src_item))
                    protected_refs.add(src_item)
        return protected_refs, protected_keys, True
    except sqlite3.Error:
        return set(), set(), False
    finally:
        conn.close()


def collect_storage_inventory() -> StorageInventory:
    """Measure every directory and database inside ``<data_dir>`` cleanly."""
    settings = get_settings()
    root = settings.data_dir
    cats = {
        "index_db": 0,
        "jobs_db": 0,
        "lessons_db": 0,
        "frames": 0,
        "cache": 0,
        "tmp": 0,
        "models": 0,
        "logs": 0,
        "exports": 0,
        "legacy": 0,
        "other": 0,
    }
    deleting_remnants = 0

    if root.is_dir() and not is_symlink_or_junction(root):
        try:
            with os.scandir(root) as it:
                for entry in it:
                    name = entry.name
                    ep = Path(entry.path)
                    if is_symlink_or_junction(ep):
                        continue
                    if name.startswith(_DELETING_PREFIX):
                        deleting_remnants += 1
                    sz = safe_dir_bytes(ep) if entry.is_dir(follow_symlinks=False) else (
                        entry.stat(follow_symlinks=False).st_size
                        if entry.is_file(follow_symlinks=False) else 0
                    )
                    if name in {"index.db", "index.db-wal", "index.db-shm"}:
                        cats["index_db"] += sz
                    elif name in {"jobs.db", "jobs.db-wal", "jobs.db-shm"}:
                        cats["jobs_db"] += sz
                    elif name in {"lessons.db", "lessons.db-wal", "lessons.db-shm"} or name == "lessons":
                        cats["lessons_db"] += sz
                    elif name == "frames":
                        cats["frames"] += sz
                    elif name == "cache":
                        cats["cache"] += sz
                    elif name == "tmp":
                        cats["tmp"] += sz
                    elif name == "models":
                        cats["models"] += sz
                    elif name in {"logs", "health.jsonl", ".storage.lock", "update-check.json", "update-check.lock"}:
                        cats["logs"] += sz
                    elif name in {"exports", "evals"}:
                        cats["exports"] += sz
                    elif name in _LEGACY_DATA_ENTRIES:
                        cats["legacy"] += sz
                    else:
                        cats["other"] += sz
        except OSError:
            pass

    probe = root if root.exists() else root.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free_bytes = shutil.disk_usage(probe).free
    except OSError:
        free_bytes = 0

    total = sum(cats.values())
    quota = int(settings.data_max_bytes)
    usage_ratio = (total / quota) if quota > 0 else 0.0
    warn_ratio = float(settings.data_warn_ratio)
    warning = bool(quota > 0 and usage_ratio >= warn_ratio)
    over_quota = bool(quota > 0 and total > quota)
    low_free = bool(settings.min_free_bytes > 0 and free_bytes < settings.min_free_bytes)

    return StorageInventory(
        data_dir=str(root),
        categories=cats,
        total_bytes=total,
        quota_bytes=quota,
        cache_max_bytes=int(settings.cache_max_bytes),
        warn_ratio=warn_ratio,
        usage_ratio=usage_ratio,
        warning=warning,
        over_quota=over_quota,
        volume_free_bytes=free_bytes,
        min_free_bytes=int(settings.min_free_bytes),
        low_free_space=low_free,
        deleting_remnants=deleting_remnants,
    )


def reserve_storage(
    estimated_bytes: int = 0,
    *,
    purpose: str = "operation",
    auto_cleanup: bool = True,
) -> StorageInventory:
    """Enforce filesystem headroom and ``data_max_bytes`` under a storage lock.

    When pressure is detected and ``auto_cleanup`` is True, expired ``tmp`` and
    LRU ``cache`` entries (respecting active jobs) are evicted first. Indexed
    videos are NEVER evicted unless ``settings.auto_evict_indexed`` is True.
    """
    settings = get_settings()
    need = max(0, int(estimated_bytes))

    with storage_lock():
        inv = collect_storage_inventory()
        quota_bad = settings.data_max_bytes > 0 and (inv.total_bytes + need) > settings.data_max_bytes
        free_bad = settings.min_free_bytes > 0 and inv.volume_free_bytes < (settings.min_free_bytes + need)

        if auto_cleanup and (quota_bad or free_bad):
            from watch_skill.health.clean import clean_all, evict_indexed_videos  # noqa: PLC0415

            clean_all(dry_run=False)
            inv = collect_storage_inventory()
            if settings.auto_evict_indexed and (
                (settings.data_max_bytes > 0 and inv.total_bytes + need > settings.data_max_bytes)
                or (settings.min_free_bytes > 0 and inv.volume_free_bytes < settings.min_free_bytes + need)
            ):
                deficit = max(
                    0,
                    (inv.total_bytes + need) - settings.data_max_bytes
                    if settings.data_max_bytes > 0 else need,
                )
                if deficit > 0:
                    evict_indexed_videos(target_bytes=deficit, dry_run=False, yes=True)
                inv = collect_storage_inventory()

        if settings.min_free_bytes > 0 and inv.volume_free_bytes < (settings.min_free_bytes + need):
            raise WatchSkillError(
                f"insufficient disk space for {purpose}: "
                f"{inv.volume_free_bytes / 1024**2:.1f} MiB free, need at least "
                f"{(settings.min_free_bytes + need) / 1024**2:.1f} MiB",
                code="storage.quota_exceeded",
                fix="free volume space or run `watch-skill clean --all` / lower WATCHSKILL_MIN_FREE_BYTES",
                details={"purpose": purpose, "inventory": inv.to_dict()},
            )

        if settings.data_max_bytes > 0 and (inv.total_bytes + need) > settings.data_max_bytes:
            raise WatchSkillError(
                f"storage quota exceeded for {purpose}: "
                f"{inv.total_bytes / 1024**2:.1f} MiB used (+{need / 1024**2:.1f} MiB) exceeds "
                f"cap {settings.data_max_bytes / 1024**2:.1f} MiB",
                code="storage.quota_exceeded",
                fix="run `watch-skill stats --disk` and `watch-skill clean --all` "
                "(or `watch-skill clean --evict-videos --yes`), or raise WATCHSKILL_DATA_MAX_BYTES",
                details={"purpose": purpose, "inventory": inv.to_dict()},
            )

        return inv

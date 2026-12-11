"""Safe storage lifecycle: cross-process locking, full inventory, quota reservation,
reparse-point/symlink guards, active-job protection, and atomic tombstone deletion.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from watch_skill.config import get_settings
from watch_skill.errors import WatchSkillError

_DELETING_PREFIX = ".deleting."
_LEASES_DIR = ".storage_leases"
_DEFAULT_LEASE_TTL = 600.0
_LEGACY_DATA_ENTRIES = frozenset({
    "workspace",
    "live",
    "sessions",
    "observer",
    "bridge",
    "loops",
    "verifications",
})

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
    active_reserved_bytes: int = 0
    incomplete: bool = False
    inventory_errors: list[str] = field(default_factory=list)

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


def safe_dir_bytes_checked(path: Path) -> tuple[int, bool, list[str]]:
    """Sum file bytes beneath ``path`` without traversing symlinks/junctions.

    Returns ``(total_bytes, incomplete, errors)`` so unreadable directories are
    reported honestly rather than silently treated as zero bytes.
    """
    errors: list[str] = []
    if not path.exists() or is_symlink_or_junction(path):
        return 0, False, errors
    if path.is_file():
        try:
            return os.lstat(path).st_size, False, errors
        except OSError as exc:
            errors.append(f"{path}: {exc}")
            return 0, True, errors
    total = 0
    incomplete = False
    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        if is_symlink_or_junction(cur):
            continue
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
                    except OSError as exc:
                        incomplete = True
                        errors.append(f"{entry_path}: {exc}")
        except OSError as exc:
            incomplete = True
            errors.append(f"{cur}: {exc}")
    return total, incomplete, errors


def safe_dir_bytes(path: Path) -> int:
    """Sum file bytes beneath ``path`` without ever traversing symlinks or NTFS junctions."""
    total, _, _ = safe_dir_bytes_checked(path)
    return total


def _remove_tree_no_follow(root: Path) -> tuple[bool, list[str]]:
    """Delete files and subdirectories inside ``root`` top-down without descending into symlinks/junctions."""
    errors: list[str] = []
    if not root.exists():
        return True, errors
    if is_symlink_or_junction(root):
        errors.append(f"refused symlink/junction root: {root}")
        return False, errors

    post_order_dirs: list[Path] = []
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        cur_path = Path(current)
        if cur_path != root and is_symlink_or_junction(cur_path):
            dirs[:] = []
            continue
        # Prune reparse-point/symlink directories BEFORE os.walk descends into them.
        safe_dirs: list[str] = []
        for d in dirs:
            dp = cur_path / d
            if is_symlink_or_junction(dp):
                errors.append(f"spared symlink/junction: {dp}")
                continue
            safe_dirs.append(d)
        dirs[:] = safe_dirs

        for fn in files:
            fp = cur_path / fn
            if is_symlink_or_junction(fp):
                errors.append(f"spared symlink: {fp}")
                continue
            try:
                fp.unlink(missing_ok=True)
            except OSError as exc:
                errors.append(f"{fp}: {exc}")

        if cur_path != root:
            post_order_dirs.append(cur_path)

    for dp in reversed(post_order_dirs):
        try:
            dp.rmdir()
        except OSError as exc:
            errors.append(f"{dp}: {exc}")

    try:
        root.rmdir()
    except OSError as exc:
        if root.exists():
            errors.append(f"{root}: {exc}")
    return not root.exists(), errors


def atomic_delete_dir(target: Path) -> tuple[bool, int]:
    """Safely remove ``target`` via atomic rename to ``.deleting.<uuid>``.

    Returns ``(deleted_completely, actual_bytes_reclaimed)``. Refuses to follow
    or delete targets of symlinks or Windows junctions, and verifies remaining
    disk bytes instead of claiming full removal on partial failure.
    """
    if not target.exists():
        return False, 0
    if is_symlink_or_junction(target):
        return False, 0
    size_before = safe_dir_bytes(target)
    tombstone = target.parent / f"{_DELETING_PREFIX}{uuid.uuid4().hex[:10]}"
    try:
        os.replace(target, tombstone)
    except OSError:
        deleted, _ = _remove_tree_no_follow(target)
        remaining = safe_dir_bytes(target) if target.exists() else 0
        return deleted and not target.exists(), max(0, size_before - remaining)
    deleted, _ = _remove_tree_no_follow(tombstone)
    remaining = safe_dir_bytes(tombstone) if tombstone.exists() else 0
    return deleted and not tombstone.exists(), max(0, size_before - remaining)


def recover_incomplete_deletions(data_dir: Path | None = None, *, dry_run: bool = False) -> tuple[int, int]:
    """Resume interrupted ``.deleting.*`` tombstones inside ``data_dir``.

    Returns ``(tombstones_count_or_removed, bytes_reclaimable_or_reclaimed)``.
    """
    root = data_dir or get_settings().data_dir
    if not root.is_dir() or is_symlink_or_junction(root):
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
                    is_dir = entry.is_dir(follow_symlinks=False)
                    sz = safe_dir_bytes(ep) if is_dir else (entry.stat(follow_symlinks=False).st_size if entry.is_file(follow_symlinks=False) else 0)
                    if dry_run:
                        count += 1
                        reclaimed += sz
                        continue
                    if is_dir:
                        _remove_tree_no_follow(ep)
                        remaining = safe_dir_bytes(ep) if ep.exists() else 0
                        freed = max(0, sz - remaining)
                    else:
                        try:
                            ep.unlink(missing_ok=True)
                        except OSError:
                            pass
                        remaining = 0 if not ep.exists() else sz
                        freed = max(0, sz - remaining)
                    if not ep.exists() or freed > 0:
                        count += 1
                        reclaimed += freed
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


def _leases_dir(data_dir: Path | None = None) -> Path:
    root = data_dir or get_settings().data_dir
    return root / _LEASES_DIR


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return err == 5  # ERROR_ACCESS_DENIED -> process exists
        try:
            code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_active_leases(
    data_dir: Path | None = None, *, reap_stale: bool = False
) -> list[dict[str, Any]]:
    ldir = _leases_dir(data_dir)
    if not ldir.is_dir() or is_symlink_or_junction(ldir):
        return []
    now = time.time()
    active: list[dict[str, Any]] = []
    try:
        with os.scandir(ldir) as it:
            for entry in it:
                if not entry.name.endswith(".json") or is_symlink_or_junction(Path(entry.path)):
                    continue
                ep = Path(entry.path)
                try:
                    data = json.loads(ep.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    if reap_stale:
                        ep.unlink(missing_ok=True)
                    continue
                if not isinstance(data, dict):
                    if reap_stale:
                        ep.unlink(missing_ok=True)
                    continue
                expires_at = float(data.get("expires_at") or 0.0)
                pid = int(data.get("pid") or 0)
                if expires_at <= now or not _pid_is_alive(pid):
                    if reap_stale:
                        ep.unlink(missing_ok=True)
                    continue
                data["_path"] = str(ep)
                active.append(data)
    except OSError:
        pass
    return active


def active_job_guards() -> tuple[set[str], set[str], bool]:
    """Inspect existing jobs.db (read-only) and active storage leases.

    Returns ``(protected_refs, protected_cache_keys, jobs_readable)``.
    Does NOT create ``jobs.db`` if absent.
    """
    from watch_skill.acquire.cache import cache_key  # noqa: PLC0415
    from watch_skill.jobs.db import jobs_path  # noqa: PLC0415

    protected_refs: set[str] = set()
    protected_keys: set[str] = set()

    for lease in _read_active_leases(reap_stale=False):
        for ref in lease.get("protected_refs") or []:
            if isinstance(ref, str) and ref.strip():
                protected_refs.add(ref)
                protected_keys.add(cache_key(ref))

    db_file = jobs_path()
    if not db_file.is_file():
        return protected_refs, protected_keys, True

    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return protected_refs, protected_keys, False
    try:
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
        return protected_refs, protected_keys, False
    finally:
        conn.close()


def collect_storage_inventory(*, include_reservations: bool = True) -> StorageInventory:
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
    incomplete = False
    errors: list[str] = []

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
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            sz, sub_inc, sub_errs = safe_dir_bytes_checked(ep)
                            if sub_inc:
                                incomplete = True
                                errors.extend(sub_errs)
                        elif entry.is_file(follow_symlinks=False):
                            sz = entry.stat(follow_symlinks=False).st_size
                        else:
                            sz = 0
                    except OSError as exc:
                        sz = 0
                        incomplete = True
                        errors.append(f"{ep}: {exc}")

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
                    elif name in {
                        "logs",
                        "health.jsonl",
                        ".storage.lock",
                        _LEASES_DIR,
                        "update-check.json",
                        "update-check.lock",
                    }:
                        cats["logs"] += sz
                    elif name in {"exports", "evals"}:
                        cats["exports"] += sz
                    elif name in _LEGACY_DATA_ENTRIES:
                        cats["legacy"] += sz
                    else:
                        cats["other"] += sz
        except OSError as exc:
            incomplete = True
            errors.append(f"{root}: {exc}")

    active_reserved = 0
    if include_reservations:
        active_reserved = sum(
            max(0, int(lease.get("reserved_bytes") or 0))
            for lease in _read_active_leases(root, reap_stale=False)
        )

    probe = root if root.exists() else root.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free_bytes = shutil.disk_usage(probe).free
    except OSError as exc:
        free_bytes = 0
        incomplete = True
        errors.append(f"disk_usage({probe}): {exc}")

    total = sum(cats.values())
    quota = int(settings.data_max_bytes)
    usage_ratio = (total / quota) if quota > 0 else 0.0
    warn_ratio = float(settings.data_warn_ratio)
    warning = bool(quota > 0 and usage_ratio >= warn_ratio)
    over_quota = bool(quota > 0 and (total + active_reserved) > quota)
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
        active_reserved_bytes=active_reserved,
        incomplete=incomplete,
        inventory_errors=errors[:20],
    )


class StorageReservation:
    """Context-managed cross-process storage reservation backed by an on-disk lease."""

    def __init__(
        self,
        *,
        lease_path: Path,
        lease_id: str,
        purpose: str,
        reserved_bytes: int,
        inventory: StorageInventory,
        ttl_seconds: float,
    ) -> None:
        self._lease_path = lease_path
        self.lease_id = lease_id
        self.purpose = purpose
        self.reserved_bytes = reserved_bytes
        self.inventory = inventory
        self._ttl_seconds = ttl_seconds
        self._released = False
        self._finalizer = weakref.finalize(self, _unlink_lease_quietly, lease_path)

    def __enter__(self) -> StorageReservation:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._finalizer.detach()
        _unlink_lease_quietly(self._lease_path)

    def renew(
        self,
        *,
        estimated_bytes: int | None = None,
        ttl_seconds: float | None = None,
    ) -> StorageInventory:
        if self._released:
            raise WatchSkillError(
                f"cannot renew released storage lease ({self.lease_id})",
                code="storage.lease_released",
                fix="acquire a fresh storage reservation before writing more data",
            )
        ttl = self._ttl_seconds if ttl_seconds is None else max(1.0, float(ttl_seconds))
        new_bytes = self.reserved_bytes if estimated_bytes is None else max(0, int(estimated_bytes))
        with storage_lock():
            existing = json.loads(self._lease_path.read_text(encoding="utf-8")) if self._lease_path.is_file() else {}
            inv = collect_storage_inventory(include_reservations=False)
            other_reserved = sum(
                max(0, int(lease.get("reserved_bytes") or 0))
                for lease in _read_active_leases(Path(inv.data_dir), reap_stale=True)
                if lease.get("lease_id") != self.lease_id
            )
            inv.active_reserved_bytes = other_reserved
            _enforce_headroom(inv, new_bytes, other_reserved, self.purpose)
            existing.update({
                "lease_id": self.lease_id,
                "pid": os.getpid(),
                "purpose": self.purpose,
                "reserved_bytes": new_bytes,
                "expires_at": time.time() + ttl,
            })
            _write_lease_atomic(self._lease_path, existing)
            self.reserved_bytes = new_bytes
            self._ttl_seconds = ttl
            self.inventory = inv
            return inv

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inventory, name)


def _unlink_lease_quietly(lease_path: Path) -> None:
    try:
        lease_path.unlink(missing_ok=True)
    except OSError:
        pass


def _write_lease_atomic(lease_path: Path, payload: dict[str, Any]) -> None:
    lease_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = lease_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, lease_path)


def _enforce_headroom(
    inv: StorageInventory,
    need: int,
    other_reserved: int,
    purpose: str,
) -> None:
    settings = get_settings()
    if settings.min_free_bytes > 0 and inv.volume_free_bytes < (settings.min_free_bytes + other_reserved + need):
        raise WatchSkillError(
            f"insufficient disk space for {purpose}: "
            f"{inv.volume_free_bytes / 1024**2:.1f} MiB free, need at least "
            f"{(settings.min_free_bytes + other_reserved + need) / 1024**2:.1f} MiB",
            code="storage.quota_exceeded",
            fix="free volume space or run `watch-skill clean --all` / lower WATCHSKILL_MIN_FREE_BYTES",
            details={"purpose": purpose, "inventory": inv.to_dict()},
        )

    effective_used = inv.total_bytes + other_reserved
    if settings.data_max_bytes > 0 and (effective_used + need) > settings.data_max_bytes:
        raise WatchSkillError(
            f"storage quota exceeded for {purpose}: "
            f"{effective_used / 1024**2:.1f} MiB committed (+{need / 1024**2:.1f} MiB) exceeds "
            f"cap {settings.data_max_bytes / 1024**2:.1f} MiB",
            code="storage.quota_exceeded",
            fix="run `watch-skill stats --disk` and `watch-skill clean --all` "
            "(or `watch-skill clean --evict-videos --yes`), or raise WATCHSKILL_DATA_MAX_BYTES",
            details={"purpose": purpose, "inventory": inv.to_dict()},
        )


def reserve_storage(
    estimated_bytes: int = 0,
    *,
    purpose: str = "operation",
    auto_cleanup: bool = True,
    protected_refs: tuple[str, ...] | list[str] = (),
    ttl_seconds: float = _DEFAULT_LEASE_TTL,
) -> StorageReservation:
    """Enforce headroom + ``data_max_bytes`` and record a cross-process lease under lock.

    When pressure is detected and ``auto_cleanup`` is True, expired ``tmp`` and
    LRU ``cache`` entries (respecting active jobs and active leases) are evicted
    first. Indexed videos are NEVER evicted unless ``settings.auto_evict_indexed``
    is True. Callers should enter the returned :class:`StorageReservation` as a
    context manager (or call ``.release()``) when the operation completes.
    """
    settings = get_settings()
    need = max(0, int(estimated_bytes))
    ttl = max(1.0, float(ttl_seconds))

    with storage_lock():
        _read_active_leases(settings.data_dir, reap_stale=True)
        inv = collect_storage_inventory(include_reservations=True)
        other_reserved = inv.active_reserved_bytes

        quota_bad = settings.data_max_bytes > 0 and (inv.total_bytes + other_reserved + need) > settings.data_max_bytes
        free_bad = settings.min_free_bytes > 0 and inv.volume_free_bytes < (settings.min_free_bytes + other_reserved + need)

        if auto_cleanup and (quota_bad or free_bad):
            from watch_skill.health.clean import clean_all, evict_indexed_videos  # noqa: PLC0415

            clean_all(dry_run=False)
            inv = collect_storage_inventory(include_reservations=True)
            other_reserved = inv.active_reserved_bytes
            if settings.auto_evict_indexed and (
                (settings.data_max_bytes > 0 and (inv.total_bytes + other_reserved + need) > settings.data_max_bytes)
                or (settings.min_free_bytes > 0 and inv.volume_free_bytes < (settings.min_free_bytes + other_reserved + need))
            ):
                deficit = max(
                    0,
                    (inv.total_bytes + other_reserved + need) - settings.data_max_bytes
                    if settings.data_max_bytes > 0 else need,
                )
                if deficit > 0:
                    evict_indexed_videos(target_bytes=deficit, dry_run=False, yes=True)
                inv = collect_storage_inventory(include_reservations=True)
                other_reserved = inv.active_reserved_bytes

        if inv.incomplete:
            raise WatchSkillError(
                f"storage inventory incomplete for {purpose}: {'; '.join(inv.inventory_errors[:3])}",
                code="storage.quota_exceeded",
                fix="check directory permissions inside WATCHSKILL_DATA_DIR before running write operations",
                details={"purpose": purpose, "inventory": inv.to_dict()},
            )

        _enforce_headroom(inv, need, other_reserved, purpose)

        lease_id = f"lease_{uuid.uuid4().hex[:12]}"
        lease_path = _leases_dir(settings.data_dir) / f"{lease_id}.json"
        now = time.time()
        _write_lease_atomic(
            lease_path,
            {
                "lease_id": lease_id,
                "pid": os.getpid(),
                "purpose": purpose,
                "reserved_bytes": need,
                "protected_refs": [r for r in protected_refs if isinstance(r, str) and r.strip()],
                "created_at": now,
                "expires_at": now + ttl,
            },
        )
        inv.active_reserved_bytes = other_reserved + need
        return StorageReservation(
            lease_path=lease_path,
            lease_id=lease_id,
            purpose=purpose,
            reserved_bytes=need,
            inventory=inv,
            ttl_seconds=ttl,
        )

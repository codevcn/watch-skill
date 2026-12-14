"""Safe storage lifecycle: cross-process locking, full inventory, quota reservation,
reparse-point/symlink guards, active-job protection, and atomic tombstone deletion.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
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
_DOWNLOAD_BUDGET_CTX: ContextVar[tuple[int | None, Any]] = ContextVar(
    "watch_skill_download_budget", default=(None, None)
)
_ACTIVE_STORAGE_LEASE: ContextVar[Any] = ContextVar(
    "watch_skill_active_storage_lease", default=None
)
_ACTIVE_READ_LEASES: ContextVar[tuple[Any, ...]] = ContextVar(
    "watch_skill_active_read_leases", default=()
)


def protect_active_read_leases(
    *refs: str | None,
    lease_kinds: tuple[str, ...] | None = None,
) -> None:
    """Extend all open context read leases with newly resolved IDs/refs cleanly (fail-closed)."""
    clean_refs = [r for r in refs if isinstance(r, str) and r.strip()]
    if not clean_refs:
        return
    for lease in _ACTIVE_READ_LEASES.get():
        if lease_kinds is not None and getattr(lease, "lease_kind", "read") not in lease_kinds:
            continue
        lease.protect(*clean_refs)


@contextmanager
def storage_lease_scope(lease: Any) -> Iterator[None]:
    """Bind the active outer storage reservation for nested phase reconciliations."""
    token = _ACTIVE_STORAGE_LEASE.set(lease)
    try:
        yield
    finally:
        _ACTIVE_STORAGE_LEASE.reset(token)


def active_storage_lease() -> Any:
    return _ACTIVE_STORAGE_LEASE.get()


def rollback_new_children(root: Path, before_names: set[str]) -> None:
    """Remove only files or directories newly created inside ``root`` on quota failure."""
    if not root.is_dir() or is_symlink_or_junction(root):
        return
    for child in list(root.iterdir()):
        if child.name in before_names:
            continue
        if is_symlink_or_junction(child):
            continue
        if child.is_dir():
            atomic_delete_dir(child, managed_root=root)
        else:
            child.unlink(missing_ok=True)


@contextmanager
def download_budget_scope(max_bytes: int | None, lease: Any) -> Iterator[None]:
    """Bind active download byte cap and lease without altering positional call signatures."""
    token = _DOWNLOAD_BUDGET_CTX.set((max_bytes, lease))
    try:
        yield
    finally:
        _DOWNLOAD_BUDGET_CTX.reset(token)


def current_download_budget() -> tuple[int | None, Any]:
    return _DOWNLOAD_BUDGET_CTX.get()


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


def _is_macos_system_link(path: Path) -> bool:
    if sys.platform != "darwin":
        return False
    return str(path) in {"/var", "/tmp", "/etc"}


def validate_managed_path(root: Path, target: Path | None = None) -> tuple[bool, str]:
    """Validate that ``root``, all existing ancestors of ``root``, and ``target`` contain no symlinks/junctions."""
    # Check ancestor chain from filesystem anchor down to root.
    chain_to_root = [root, *root.parents]
    for ancestor in reversed(chain_to_root):
        if ancestor == ancestor.parent:
            continue
        if _is_macos_system_link(ancestor):
            continue
        if is_symlink_or_junction(ancestor):
            return False, f"refused symlink/junction in managed root or ancestor: {ancestor}"

    if target is None:
        return True, ""

    try:
        abs_root = Path(os.path.abspath(root))
        abs_target = Path(os.path.abspath(target))
        rel = abs_target.relative_to(abs_root)
    except ValueError:
        return False, f"target {target} escapes managed root {root}"

    cur = abs_root
    for part in rel.parts:
        cur = cur / part
        if is_symlink_or_junction(cur):
            return False, f"refused symlink/junction path component: {cur}"

    # Verify resolved path remains inside resolved root (catches subtle reparse indirections).
    try:
        res_root = abs_root.resolve(strict=False)
        res_target = abs_target.resolve(strict=False)
        res_target.relative_to(res_root)
    except (OSError, ValueError):
        return False, f"resolved target {target} escapes resolved managed root {root}"

    return True, ""


def _sqlite_triplet_signature(db_path: Path) -> tuple[tuple[str, bool, int, int], ...]:
    sig: list[tuple[str, bool, int, int]] = []
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        try:
            st = os.lstat(p)
            sig.append((suffix, True, int(st.st_size), int(st.st_mtime_ns)))
        except OSError:
            sig.append((suffix, False, 0, 0))
    return tuple(sig)


@contextmanager
def readonly_sqlite_snapshot(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    """Open an isolated coherent read-only snapshot copy outside ``<data_dir>``.

    Uses lock-free double-checked file metadata signatures plus SQLite quick_check
    across retries so dry-run never mutates DB/WAL/SHM or ``.storage.lock`` and
    fails closed instead of serving a torn snapshot under concurrent writers.
    """
    if not db_path.is_file() or is_symlink_or_junction(db_path):
        yield None
        return

    snap_dir_obj: tempfile.TemporaryDirectory[str] | None = None
    conn: sqlite3.Connection | None = None
    last_err: Exception | None = None
    for attempt in range(5):
        tmp_obj = tempfile.TemporaryDirectory(prefix="ws-ro-snap-")
        snap_dir = Path(tmp_obj.name)
        candidate_conn: sqlite3.Connection | None = None
        try:
            sig_before = _sqlite_triplet_signature(db_path)
            for suffix in ("", "-wal", "-shm"):
                src = Path(f"{db_path}{suffix}")
                if src.is_file() and not is_symlink_or_junction(src):
                    shutil.copy2(src, snap_dir / src.name)
            sig_after = _sqlite_triplet_signature(db_path)
            if sig_before != sig_after:
                raise OSError("concurrent write detected during sqlite snapshot copy")
            snap_db = snap_dir / db_path.name
            candidate_conn = sqlite3.connect(
                f"file:{snap_db.as_posix()}?mode=ro", uri=True, timeout=5.0
            )
            candidate_conn.row_factory = sqlite3.Row
            chk = candidate_conn.execute("PRAGMA quick_check(1)").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                raise sqlite3.DatabaseError(f"sqlite snapshot quick_check failed: {chk}")
            snap_dir_obj = tmp_obj
            conn = candidate_conn
            break
        except (OSError, sqlite3.Error) as exc:
            last_err = exc
            if candidate_conn is not None:
                try:
                    candidate_conn.close()
                except sqlite3.Error:
                    pass
            tmp_obj.cleanup()
            if attempt < 4:
                time.sleep(0.015)

    if conn is None or snap_dir_obj is None:
        raise OSError(f"failed to capture coherent sqlite snapshot: {last_err}")

    try:
        yield conn
    finally:
        try:
            conn.close()
        finally:
            snap_dir_obj.cleanup()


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
        except FileNotFoundError:
            return 0, False, errors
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
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        incomplete = True
                        errors.append(f"{entry_path}: {exc}")
        except FileNotFoundError:
            continue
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


def atomic_delete_dir(target: Path, *, managed_root: Path | None = None) -> tuple[bool, int]:
    """Safely remove ``target`` via atomic rename to ``.deleting.<uuid>``.

    Returns ``(deleted_completely, actual_bytes_reclaimed)``. Refuses to follow
    or delete targets of symlinks/Windows junctions (including root/ancestors),
    and reports reclaimed bytes conservatively whenever before/after inventory is
    incomplete or deletion leaves files behind.
    """
    ok, _ = validate_managed_path(managed_root or target.parent, target)
    if not ok:
        return False, 0
    if not target.exists():
        return False, 0
    size_before, inc_before, _ = safe_dir_bytes_checked(target)
    tombstone = target.parent / f"{_DELETING_PREFIX}{uuid.uuid4().hex[:10]}"
    try:
        os.replace(target, tombstone)
    except OSError:
        deleted, _ = _remove_tree_no_follow(target)
        if not target.exists():
            return (not inc_before) and deleted, 0 if inc_before else size_before
        remaining, inc_after, _ = safe_dir_bytes_checked(target)
        if inc_before or inc_after:
            return False, 0
        return False, max(0, size_before - remaining)
    deleted, _ = _remove_tree_no_follow(tombstone)
    if not tombstone.exists():
        return (not inc_before) and deleted, 0 if inc_before else size_before
    remaining, inc_after, _ = safe_dir_bytes_checked(tombstone)
    if inc_before or inc_after:
        return False, 0
    return False, max(0, size_before - remaining)


def recover_incomplete_deletions_checked(
    data_dir: Path | None = None, *, dry_run: bool = False
) -> tuple[int, int, list[str], list[str]]:
    """Resume interrupted ``.deleting.*`` tombstones inside ``data_dir``.

    Returns ``(tombstones_count_or_removed, bytes_reclaimable_or_reclaimed, failed, warnings)``.
    """
    root = data_dir or get_settings().data_dir
    failed: list[str] = []
    warnings: list[str] = []
    ok, reason = validate_managed_path(root)
    if not ok:
        warnings.append(reason)
        return 0, 0, [str(root)], warnings
    if not root.is_dir():
        return 0, 0, failed, warnings

    count = 0
    reclaimed = 0
    scan_roots = [root, root / "cache", root / "frames", root / "tmp"]
    for parent in scan_roots:
        p_ok, p_reason = validate_managed_path(root, parent)
        if not p_ok:
            warnings.append(p_reason)
            failed.append(str(parent))
            continue
        if not parent.is_dir():
            continue
        try:
            with os.scandir(parent) as it:
                for entry in it:
                    if not entry.name.startswith(_DELETING_PREFIX):
                        continue
                    ep = Path(entry.path)
                    ep_ok, ep_reason = validate_managed_path(root, ep)
                    if not ep_ok:
                        warnings.append(ep_reason)
                        failed.append(str(ep))
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if is_dir:
                        sz, inc_before, errs = safe_dir_bytes_checked(ep)
                        if inc_before:
                            warnings.extend(errs[:2])
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            sz, inc_before = entry.stat(follow_symlinks=False).st_size, False
                        except OSError as exc:
                            sz, inc_before = 0, True
                            warnings.append(f"{ep}: {exc}")
                    else:
                        sz, inc_before = 0, False

                    if dry_run:
                        count += 1
                        reclaimed += sz
                        continue

                    if is_dir:
                        deleted_ok, _ = _remove_tree_no_follow(ep)
                        if not ep.exists():
                            count += 1
                            reclaimed += 0 if inc_before else sz
                        else:
                            remaining, inc_after, _ = safe_dir_bytes_checked(ep)
                            failed.append(str(ep))
                            warnings.append(f"tombstone removal incomplete: {ep}")
                            if not inc_before and not inc_after and deleted_ok is False:
                                reclaimed += max(0, sz - remaining)
                    else:
                        try:
                            ep.unlink(missing_ok=True)
                        except OSError as exc:
                            failed.append(str(ep))
                            warnings.append(f"{ep}: {exc}")
                            continue
                        if not ep.exists():
                            count += 1
                            reclaimed += 0 if inc_before else sz
        except OSError as exc:
            failed.append(str(parent))
            warnings.append(f"{parent}: {exc}")
            continue
    return count, reclaimed, failed, warnings


def recover_incomplete_deletions(data_dir: Path | None = None, *, dry_run: bool = False) -> tuple[int, int]:
    """Resume interrupted ``.deleting.*`` tombstones inside ``data_dir``.

    Returns ``(tombstones_count_or_removed, bytes_reclaimable_or_reclaimed)``.
    """
    cnt, rec, _, _ = recover_incomplete_deletions_checked(data_dir, dry_run=dry_run)
    return cnt, rec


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
def _named_file_lock(
    lock_path: Path,
    *,
    timeout: float = 30.0,
    wait: bool = True,
) -> Iterator[bool]:
    """Cross-process + thread-reentrant lock on ``lock_path``. Yields acquisition status."""
    lock_path = lock_path.resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    depth_map = getattr(_PROCESS_LOCK_DEPTH, "depths", None)
    if depth_map is None:
        depth_map = {}
        _PROCESS_LOCK_DEPTH.depths = depth_map

    if depth_map.get(lock_path, 0) > 0:
        depth_map[lock_path] += 1
        try:
            yield True
        finally:
            depth_map[lock_path] -= 1
        return

    with _THREAD_LOCK_GUARD:
        tlock = _THREAD_LOCKS.setdefault(lock_path, threading.RLock())

    acquired_tlock = tlock.acquire(blocking=True if wait else False)
    if not acquired_tlock:
        yield False
        return
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            if not wait:
                locked = _acquire_file_lock(fd)
                if not locked:
                    yield False
                    return
            else:
                deadline = time.monotonic() + max(0.1, timeout)
                while not _acquire_file_lock(fd):
                    if time.monotonic() >= deadline:
                        raise WatchSkillError(
                            f"timed out waiting for lock ({lock_path})",
                            code="storage.lock_timeout",
                            fix="wait for concurrent operations to finish and retry",
                        )
                    time.sleep(0.05)
                locked = True
            depth_map[lock_path] = 1
            try:
                yield True
            finally:
                depth_map[lock_path] = 0
                if locked:
                    _release_file_lock(fd)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    finally:
        tlock.release()


@contextmanager
def storage_lock(timeout: float = 30.0) -> Iterator[None]:
    """Cross-process + thread-reentrant lock protecting quota & cleanup mutations."""
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with _named_file_lock(settings.data_dir / ".storage.lock", timeout=timeout, wait=True):
        yield


def _video_lock_path(video_id: str, data_dir: Path | None = None) -> Path:
    root = data_dir or get_settings().data_dir
    safe_vid = re.sub(r"[^A-Za-z0-9._-]", "_", video_id)
    return root / ".swap_journals" / f"{safe_vid}.lock"


@contextmanager
def video_mutation_lock(
    video_id: str, *, timeout: float = 30.0, data_dir: Path | None = None
) -> Iterator[None]:
    """Exclusive per-video cross-process lock serializing swap, commit, forget, and recovery."""
    with _named_file_lock(_video_lock_path(video_id, data_dir), timeout=timeout, wait=True):
        yield


@contextmanager
def try_video_mutation_lock(
    video_id: str, *, data_dir: Path | None = None
) -> Iterator[bool]:
    """Non-blocking try-acquire for per-video lock; yields False when a live writer owns it."""
    with _named_file_lock(_video_lock_path(video_id, data_dir), timeout=0.0, wait=False) as ok:
        yield ok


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


def _read_active_leases_checked(
    data_dir: Path | None = None, *, reap_stale: bool = False
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    ldir = _leases_dir(data_dir)
    if is_symlink_or_junction(ldir):
        return [], False, [f"refused symlink/junction leases dir: {ldir}"]
    if not ldir.is_dir():
        return [], True, []
    now = time.time()
    active: list[dict[str, Any]] = []
    read_ok = True
    errors: list[str] = []
    try:
        with os.scandir(ldir) as it:
            for entry in it:
                if not entry.name.endswith(".json"):
                    continue
                ep = Path(entry.path)
                if is_symlink_or_junction(ep):
                    read_ok = False
                    errors.append(f"refused symlink/junction lease: {ep}")
                    continue
                try:
                    data = json.loads(ep.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    read_ok = False
                    errors.append(f"unreadable lease {ep.name}: {exc}")
                    continue
                if not isinstance(data, dict):
                    read_ok = False
                    errors.append(f"invalid lease payload in {ep.name}")
                    continue
                try:
                    expires_at = float(data.get("expires_at") or 0.0)
                    pid = int(data.get("pid") or 0)
                except (TypeError, ValueError) as exc:
                    read_ok = False
                    errors.append(f"corrupt lease metadata in {ep.name}: {exc}")
                    continue
                alive = _pid_is_alive(pid)
                has_heartbeat = bool(data.get("heartbeat"))
                # Dead owner -> abandoned -> reap safely.
                # Alive owner -> keep alive if TTL has not elapsed OR if lease carries active heartbeat.
                if not alive or (expires_at <= now and not has_heartbeat):
                    if reap_stale:
                        try:
                            ep.unlink(missing_ok=True)
                        except OSError as exc:
                            read_ok = False
                            errors.append(f"failed to reap stale lease {ep.name}: {exc}")
                    continue
                data["_path"] = str(ep)
                active.append(data)
    except OSError as exc:
        return active, False, [f"failed scanning leases dir {ldir}: {exc}"]
    return active, read_ok, errors


def _read_active_leases(
    data_dir: Path | None = None, *, reap_stale: bool = False
) -> list[dict[str, Any]]:
    active, _, _ = _read_active_leases_checked(data_dir, reap_stale=reap_stale)
    return active


def active_job_guards() -> tuple[set[str], set[str], bool]:
    """Inspect existing jobs.db (zero-mutation snapshot) and active storage leases.

    Returns ``(protected_refs, protected_cache_keys, guards_readable)``.
    Does NOT create or modify ``jobs.db`` or its WAL/SHM files.
    """
    from watch_skill.acquire.cache import cache_key  # noqa: PLC0415
    from watch_skill.jobs.db import jobs_path  # noqa: PLC0415

    protected_refs: set[str] = set()
    protected_keys: set[str] = set()

    leases, leases_ok, _ = _read_active_leases_checked(reap_stale=False)
    for lease in leases:
        for ref in lease.get("protected_refs") or []:
            if isinstance(ref, str) and ref.strip():
                protected_refs.add(ref)
                protected_keys.add(cache_key(ref))

    db_file = jobs_path()
    if not db_file.is_file():
        return protected_refs, protected_keys, leases_ok

    try:
        with readonly_sqlite_snapshot(db_file) as conn:
            if conn is None:
                return protected_refs, protected_keys, False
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
            return protected_refs, protected_keys, leases_ok
    except (sqlite3.Error, OSError):
        return protected_refs, protected_keys, False


def _effective_lease_reserved(lease: dict[str, Any]) -> int:
    """Unwritten future bytes claimed by a lease without double-counting tracked disk bytes."""
    reserved = max(0, int(lease.get("reserved_bytes") or 0))
    tracked_raw = lease.get("tracked_paths") or []
    ceiling = lease.get("tracked_ceiling")
    if tracked_raw and ceiling is not None:
        try:
            paths = tuple(Path(p) for p in tracked_raw if isinstance(p, str) and p.strip())
            if paths:
                on_disk, inc, _ = _tracked_disk_bytes(paths)
                if not inc:
                    return max(0, min(reserved, int(ceiling) - on_disk))
        except (OSError, TypeError, ValueError):
            pass
    return reserved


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
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        sz = 0
                        incomplete = True
                        errors.append(f"{ep}: {exc}")

                    if name in {"index.db", "index.db-wal", "index.db-shm", "index.db-journal"}:
                        cats["index_db"] += sz
                    elif name in {"jobs.db", "jobs.db-wal", "jobs.db-shm", "jobs.db-journal"}:
                        cats["jobs_db"] += sz
                    elif (
                        name in {"lessons.db", "lessons.db-wal", "lessons.db-shm", "lessons.db-journal"}
                        or name == "lessons"
                    ):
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
                        ".swap_journals",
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
        leases, leases_ok, lease_errs = _read_active_leases_checked(root, reap_stale=False)
        if not leases_ok:
            incomplete = True
            errors.extend(lease_errs)
        active_reserved = sum(_effective_lease_reserved(lease) for lease in leases)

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


def _tracked_disk_bytes(paths: tuple[Path, ...]) -> tuple[int, bool, list[str]]:
    total = 0
    inc = False
    errs: list[str] = []
    for p in paths:
        if not p.exists():
            continue
        b, p_inc, p_errs = safe_dir_bytes_checked(p)
        total += b
        if p_inc:
            inc = True
            errs.extend(p_errs)
    return total, inc, errs


def _heartbeat_worker(
    res_ref: weakref.ref[StorageReservation], stop_event: threading.Event, interval: float
) -> None:
    while not stop_event.wait(interval):
        res = res_ref()
        if res is None or res._released:
            return
        try:
            res.heartbeat()
        except Exception:  # noqa: BLE001
            # Do not crash background thread; explicit renew/reserve fails closed if broken.
            pass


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
        tracked_paths: tuple[Path, ...] = (),
        planned_total_bytes: int | None = None,
        tracked_ceiling: int | None = None,
        enable_heartbeat: bool = True,
    ) -> None:
        self._lease_path = lease_path
        self.lease_id = lease_id
        self.purpose = purpose
        self.reserved_bytes = reserved_bytes
        self.inventory = inventory
        self._ttl_seconds = ttl_seconds
        self._tracked_paths = tuple(tracked_paths)
        self._planned_total_bytes = planned_total_bytes if planned_total_bytes is not None else reserved_bytes
        self.tracked_ceiling = (
            int(tracked_ceiling) if tracked_ceiling is not None else int(reserved_bytes)
        )
        self._released = False
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._finalizer = weakref.finalize(
            self, _cleanup_lease_and_heartbeat, lease_path, self._hb_stop
        )
        if enable_heartbeat and ttl_seconds > 0:
            interval = max(0.05, min(30.0, float(ttl_seconds) / 3.0))
            t = threading.Thread(
                target=_heartbeat_worker,
                args=(weakref.ref(self), self._hb_stop, interval),
                name=f"ws-lease-{lease_id}",
                daemon=True,
            )
            self._hb_thread = t
            t.start()

    def __enter__(self) -> StorageReservation:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._hb_stop.set()
        self._finalizer.detach()
        _unlink_lease_quietly(self._lease_path)

    def remaining_budget(self, inv: StorageInventory | None = None) -> int | None:
        """Bytes still available before quota or volume free-space ceiling; None if uncapped."""
        settings = get_settings()
        cur = inv or self.inventory
        caps: list[int] = []
        if settings.data_max_bytes > 0:
            caps.append(max(0, int(settings.data_max_bytes) - int(cur.total_bytes) - int(cur.active_reserved_bytes)))
        if settings.min_free_bytes > 0:
            caps.append(max(0, int(cur.volume_free_bytes) - int(settings.min_free_bytes) - int(cur.active_reserved_bytes)))
        return min(caps) if caps else None

    def heartbeat(self) -> None:
        """Refresh lease TTL/heartbeat_at while alive without relaxing quota checks."""
        if self._released or not self._lease_path.is_file():
            return
        with storage_lock(timeout=5.0):
            if self._released or not self._lease_path.is_file():
                return
            try:
                existing = json.loads(self._lease_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            now = time.time()
            existing["heartbeat"] = True
            existing["heartbeat_at"] = now
            existing["expires_at"] = now + self._ttl_seconds
            _write_lease_atomic(self._lease_path, existing)

    def reserve_ahead(self, next_bytes: int, *, slab_bytes: int = 65536) -> int:
        """Reserve at least ``next_bytes`` (up to ``slab_bytes``) ahead of current tracked bytes.

        Returns the updated ``tracked_ceiling`` (bytes allowed on ``tracked_paths``
        before the caller must reserve another slab).
        """
        if self._released:
            raise WatchSkillError(
                f"cannot reserve ahead on released storage lease ({self.lease_id})",
                code="storage.lease_released",
                fix="acquire a fresh storage reservation before writing more data",
            )
        settings = get_settings()
        need_min = max(0, int(next_bytes))
        desired = max(need_min, int(slab_bytes))
        with storage_lock():
            inv = collect_storage_inventory(include_reservations=False)
            leases, leases_ok, lease_errs = _read_active_leases_checked(
                Path(inv.data_dir), reap_stale=True
            )
            if inv.incomplete or not leases_ok:
                errs = [*inv.inventory_errors, *lease_errs][:3]
                raise WatchSkillError(
                    f"storage inventory incomplete for {self.purpose}: {'; '.join(errs)}",
                    code="storage.quota_exceeded",
                    fix="check permissions/leases inside WATCHSKILL_DATA_DIR before continuing writes",
                    details={"purpose": self.purpose, "inventory": inv.to_dict()},
                )
            existing: dict[str, Any] = {}
            if self._lease_path.is_file():
                try:
                    existing = json.loads(self._lease_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise WatchSkillError(
                        f"failed to read storage lease ({self.lease_id}): {exc}",
                        code="storage.quota_exceeded",
                        fix="retry operation with a fresh reservation",
                    ) from exc

            other_reserved = sum(
                _effective_lease_reserved(lease)
                for lease in leases
                if lease.get("lease_id") != self.lease_id
            )
            tracked_on_disk, t_inc, t_errs = _tracked_disk_bytes(self._tracked_paths)
            if t_inc:
                raise WatchSkillError(
                    f"tracked write path unreadable for {self.purpose}: {'; '.join(t_errs[:3])}",
                    code="storage.quota_exceeded",
                    fix="check permissions inside WATCHSKILL_DATA_DIR",
                )

            caps: list[int] = []
            if settings.data_max_bytes > 0:
                caps.append(int(settings.data_max_bytes) - (inv.total_bytes + other_reserved))
            if settings.min_free_bytes > 0:
                caps.append(int(inv.volume_free_bytes) - int(settings.min_free_bytes) - other_reserved)
            if caps:
                avail = min(caps)
                if need_min > avail:
                    _enforce_headroom(inv, need_min, other_reserved, self.purpose)
                new_reserved = min(desired, max(need_min, avail))
            else:
                new_reserved = desired

            _enforce_headroom(inv, new_reserved, other_reserved, self.purpose)
            inv.active_reserved_bytes = other_reserved + new_reserved
            new_ceiling = tracked_on_disk + new_reserved
            now = time.time()
            existing.update({
                "lease_id": self.lease_id,
                "pid": os.getpid(),
                "purpose": self.purpose,
                "reserved_bytes": new_reserved,
                "tracked_paths": [str(p) for p in self._tracked_paths],
                "tracked_ceiling": new_ceiling,
                "heartbeat": True,
                "heartbeat_at": now,
                "expires_at": now + self._ttl_seconds,
            })
            _write_lease_atomic(self._lease_path, existing)
            self.reserved_bytes = new_reserved
            self.tracked_ceiling = new_ceiling
            self.inventory = inv
            return new_ceiling

    def reserve_budget_up_to(
        self, max_bytes: int | None, *, minimum_bytes: int = 1
    ) -> int | None:
        """Atomically lock conservative write headroom before launching a writer subprocess.

        Unlike post-write polling against a stale budget snapshot, this reserves the
        permitted ceiling inside ``tracked_ceiling`` under ``storage_lock()`` prior to
        process launch so concurrent processes cannot double-spend shared headroom.
        """
        if self._released:
            raise WatchSkillError(
                f"cannot reserve budget on released storage lease ({self.lease_id})",
                code="storage.lease_released",
                fix="acquire a fresh storage reservation before writing more data",
            )
        settings = get_settings()
        min_req = max(0, int(minimum_bytes))
        with storage_lock():
            inv = collect_storage_inventory(include_reservations=False)
            leases, leases_ok, lease_errs = _read_active_leases_checked(
                Path(inv.data_dir), reap_stale=True
            )
            if inv.incomplete or not leases_ok:
                errs = [*inv.inventory_errors, *lease_errs][:3]
                raise WatchSkillError(
                    f"storage inventory incomplete for {self.purpose}: {'; '.join(errs)}",
                    code="storage.quota_exceeded",
                    fix="check permissions/leases inside WATCHSKILL_DATA_DIR before continuing writes",
                    details={"purpose": self.purpose, "inventory": inv.to_dict()},
                )
            existing: dict[str, Any] = {}
            if self._lease_path.is_file():
                try:
                    existing = json.loads(self._lease_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise WatchSkillError(
                        f"failed to read storage lease ({self.lease_id}): {exc}",
                        code="storage.quota_exceeded",
                        fix="retry operation with a fresh reservation",
                    ) from exc

            other_reserved = sum(
                _effective_lease_reserved(lease)
                for lease in leases
                if lease.get("lease_id") != self.lease_id
            )
            tracked_on_disk, t_inc, t_errs = _tracked_disk_bytes(self._tracked_paths)
            if t_inc:
                raise WatchSkillError(
                    f"tracked write path unreadable for {self.purpose}: {'; '.join(t_errs[:3])}",
                    code="storage.quota_exceeded",
                    fix="check permissions inside WATCHSKILL_DATA_DIR",
                )

            caps: list[int] = []
            if settings.data_max_bytes > 0:
                caps.append(int(settings.data_max_bytes) - (inv.total_bytes + other_reserved))
            if settings.min_free_bytes > 0:
                caps.append(int(inv.volume_free_bytes) - int(settings.min_free_bytes) - other_reserved)
            if not caps and max_bytes is None:
                return None

            avail = min(caps) if caps else None
            if avail is not None and avail < min_req:
                _enforce_headroom(inv, max(1, min_req), other_reserved, self.purpose)

            if max_bytes is not None:
                req_max = max(0, int(max_bytes))
                if req_max < tracked_on_disk + min_req:
                    _enforce_headroom(inv, max(1, req_max - tracked_on_disk), other_reserved, self.purpose)
                    raise WatchSkillError(
                        f"insufficient storage budget for {self.purpose} ({req_max} B ceiling vs {tracked_on_disk} B used)",
                        code="storage.quota_exceeded",
                        fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                        details={"purpose": self.purpose, "max_bytes": req_max, "used_bytes": tracked_on_disk},
                    )
                target_ceiling = (
                    min(req_max, tracked_on_disk + avail) if avail is not None else req_max
                )
            else:
                assert avail is not None
                target_ceiling = tracked_on_disk + avail

            grant_add = max(0, target_ceiling - tracked_on_disk)
            if grant_add < min_req:
                _enforce_headroom(inv, max(1, min_req), other_reserved, self.purpose)
            _enforce_headroom(inv, grant_add, other_reserved, self.purpose)
            inv.active_reserved_bytes = other_reserved + grant_add
            now = time.time()
            existing.update({
                "lease_id": self.lease_id,
                "pid": os.getpid(),
                "purpose": self.purpose,
                "reserved_bytes": grant_add,
                "tracked_paths": [str(p) for p in self._tracked_paths],
                "tracked_ceiling": target_ceiling,
                "heartbeat": True,
                "heartbeat_at": now,
                "expires_at": now + self._ttl_seconds,
            })
            _write_lease_atomic(self._lease_path, existing)
            self.reserved_bytes = grant_add
            self.tracked_ceiling = target_ceiling
            self.inventory = inv
            return target_ceiling

    def check_additional_write(self, next_chunk_bytes: int) -> StorageInventory:
        """Verify writing ``next_chunk_bytes`` on top of current committed bytes fits quota."""
        return self.renew(
            estimated_bytes=max(0, int(next_chunk_bytes)),
            tracked_override=False,
        )

    def renew(
        self,
        *,
        estimated_bytes: int | None = None,
        planned_total_bytes: int | None = None,
        ttl_seconds: float | None = None,
        tracked_override: bool = True,
    ) -> StorageInventory:
        if self._released:
            raise WatchSkillError(
                f"cannot renew released storage lease ({self.lease_id})",
                code="storage.lease_released",
                fix="acquire a fresh storage reservation before writing more data",
            )
        ttl = self._ttl_seconds if ttl_seconds is None else max(0.1, float(ttl_seconds))
        with storage_lock():
            inv = collect_storage_inventory(include_reservations=False)
            leases, leases_ok, lease_errs = _read_active_leases_checked(
                Path(inv.data_dir), reap_stale=True
            )
            if inv.incomplete or not leases_ok:
                errs = [*inv.inventory_errors, *lease_errs][:3]
                raise WatchSkillError(
                    f"storage inventory incomplete for {self.purpose}: {'; '.join(errs)}",
                    code="storage.quota_exceeded",
                    fix="check permissions/leases inside WATCHSKILL_DATA_DIR before continuing writes",
                    details={"purpose": self.purpose, "inventory": inv.to_dict()},
                )

            existing = {}
            if self._lease_path.is_file():
                try:
                    existing = json.loads(self._lease_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise WatchSkillError(
                        f"failed to read storage lease ({self.lease_id}): {exc}",
                        code="storage.quota_exceeded",
                        fix="retry operation with a fresh reservation",
                    ) from exc

            other_reserved = sum(
                _effective_lease_reserved(lease)
                for lease in leases
                if lease.get("lease_id") != self.lease_id
            )
            tracked_on_disk, t_inc, t_errs = _tracked_disk_bytes(self._tracked_paths)
            if t_inc and (planned_total_bytes is not None or (estimated_bytes is not None and tracked_override)):
                raise WatchSkillError(
                    f"tracked write path unreadable for {self.purpose}: {'; '.join(t_errs[:3])}",
                    code="storage.quota_exceeded",
                    fix="check permissions inside WATCHSKILL_DATA_DIR",
                )

            if planned_total_bytes is not None:
                planned = max(0, int(planned_total_bytes))
                self._planned_total_bytes = planned
                new_bytes = max(0, planned - tracked_on_disk)
            elif estimated_bytes is not None:
                req = max(0, int(estimated_bytes))
                new_bytes = max(0, req - tracked_on_disk) if (tracked_override and self._tracked_paths) else req
            else:
                new_bytes = self.reserved_bytes

            inv.active_reserved_bytes = other_reserved + new_bytes
            _enforce_headroom(inv, new_bytes, other_reserved, self.purpose)
            new_ceiling = tracked_on_disk + new_bytes
            now = time.time()
            existing.update({
                "lease_id": self.lease_id,
                "pid": os.getpid(),
                "purpose": self.purpose,
                "reserved_bytes": new_bytes,
                "tracked_paths": [str(p) for p in self._tracked_paths],
                "tracked_ceiling": new_ceiling,
                "heartbeat": True,
                "heartbeat_at": now,
                "expires_at": now + ttl,
            })
            _write_lease_atomic(self._lease_path, existing)
            self.reserved_bytes = new_bytes
            self.tracked_ceiling = new_ceiling
            self._ttl_seconds = ttl
            self.inventory = inv
            return inv

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inventory, name)


def _cleanup_lease_and_heartbeat(lease_path: Path, stop_event: threading.Event) -> None:
    stop_event.set()
    _unlink_lease_quietly(lease_path)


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
    tracked_paths: tuple[Path, ...] | list[Path] = (),
    minimum_bytes: int | None = None,
    ttl_seconds: float = _DEFAULT_LEASE_TTL,
    enable_heartbeat: bool = True,
) -> StorageReservation:
    """Enforce headroom + ``data_max_bytes`` and record a cross-process lease under lock.

    When pressure is detected and ``auto_cleanup`` is True, expired ``tmp`` and
    LRU ``cache`` entries (respecting active jobs and active leases) are evicted
    first. Indexed videos are NEVER evicted unless ``settings.auto_evict_indexed``
    is True. If ``minimum_bytes`` is specified, the initial reservation claims up
    to ``estimated_bytes`` clamped cleanly inside locked available headroom (down
    to ``minimum_bytes``) without racing other writers. Callers should enter the
    returned :class:`StorageReservation` as a context manager (or call ``.release()``)
    when the operation completes.
    """
    settings = get_settings()
    ok_root, reason_root = validate_managed_path(settings.data_dir)
    if not ok_root:
        raise WatchSkillError(
            reason_root,
            code="storage.quota_exceeded",
            fix="configure WATCHSKILL_DATA_DIR to a non-symlink/non-junction directory",
        )
    need = max(0, int(estimated_bytes))
    min_need = None if minimum_bytes is None else max(0, int(minimum_bytes))
    ttl = max(0.1, float(ttl_seconds))
    tracked = tuple(tracked_paths)

    def _effective_need(cur_inv: StorageInventory, cur_other: int) -> int:
        if min_need is None:
            return need
        caps: list[int] = []
        if settings.data_max_bytes > 0:
            caps.append(int(settings.data_max_bytes) - (cur_inv.total_bytes + cur_other))
        if settings.min_free_bytes > 0:
            caps.append(int(cur_inv.volume_free_bytes) - int(settings.min_free_bytes) - cur_other)
        if not caps:
            return max(min_need, need)
        avail = min(caps)
        if avail < min_need:
            return max(min_need, 1)
        return min(need, max(min_need, avail))

    with storage_lock():
        _read_active_leases_checked(settings.data_dir, reap_stale=True)
        inv = collect_storage_inventory(include_reservations=True)
        other_reserved = inv.active_reserved_bytes
        eff_need = _effective_need(inv, other_reserved)

        quota_bad = settings.data_max_bytes > 0 and (inv.total_bytes + other_reserved + eff_need) > settings.data_max_bytes
        free_bad = settings.min_free_bytes > 0 and inv.volume_free_bytes < (settings.min_free_bytes + other_reserved + eff_need)

        if auto_cleanup and (quota_bad or free_bad):
            from watch_skill.health.clean import clean_all, evict_indexed_videos  # noqa: PLC0415

            clean_all(dry_run=False)
            inv = collect_storage_inventory(include_reservations=True)
            other_reserved = inv.active_reserved_bytes
            eff_need = _effective_need(inv, other_reserved)
            if settings.auto_evict_indexed and (
                (settings.data_max_bytes > 0 and (inv.total_bytes + other_reserved + eff_need) > settings.data_max_bytes)
                or (settings.min_free_bytes > 0 and inv.volume_free_bytes < (settings.min_free_bytes + other_reserved + eff_need))
            ):
                deficit = max(
                    0,
                    (inv.total_bytes + other_reserved + eff_need) - settings.data_max_bytes
                    if settings.data_max_bytes > 0 else eff_need,
                )
                if deficit > 0:
                    evict_indexed_videos(target_bytes=deficit, dry_run=False, yes=True)
                inv = collect_storage_inventory(include_reservations=True)
                other_reserved = inv.active_reserved_bytes
                eff_need = _effective_need(inv, other_reserved)

        if inv.incomplete:
            raise WatchSkillError(
                f"storage inventory incomplete for {purpose}: {'; '.join(inv.inventory_errors[:3])}",
                code="storage.quota_exceeded",
                fix="check directory permissions inside WATCHSKILL_DATA_DIR before running write operations",
                details={"purpose": purpose, "inventory": inv.to_dict()},
            )

        _enforce_headroom(inv, eff_need, other_reserved, purpose)

        tracked_on_disk, t_inc, t_errs = _tracked_disk_bytes(tracked)
        if t_inc:
            raise WatchSkillError(
                f"tracked write path unreadable for {purpose}: {'; '.join(t_errs[:3])}",
                code="storage.quota_exceeded",
                fix="check directory permissions inside WATCHSKILL_DATA_DIR",
            )
        tracked_ceiling = tracked_on_disk + eff_need

        lease_id = f"lease_{uuid.uuid4().hex[:12]}"
        lease_path = _leases_dir(settings.data_dir) / f"{lease_id}.json"
        now = time.time()
        _write_lease_atomic(
            lease_path,
            {
                "lease_id": lease_id,
                "pid": os.getpid(),
                "purpose": purpose,
                "reserved_bytes": eff_need,
                "tracked_paths": [str(p) for p in tracked],
                "tracked_ceiling": tracked_ceiling,
                "protected_refs": [r for r in protected_refs if isinstance(r, str) and r.strip()],
                "heartbeat": bool(enable_heartbeat),
                "heartbeat_at": now,
                "created_at": now,
                "expires_at": now + ttl,
            },
        )
        inv.active_reserved_bytes = other_reserved + eff_need
        return StorageReservation(
            lease_path=lease_path,
            lease_id=lease_id,
            purpose=purpose,
            reserved_bytes=eff_need,
            inventory=inv,
            ttl_seconds=ttl,
            tracked_paths=tracked,
            planned_total_bytes=eff_need,
            tracked_ceiling=tracked_ceiling,
            enable_heartbeat=enable_heartbeat,
        )


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        else:
            import signal  # noqa: PLC0415

            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass
    except OSError:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def run_subprocess_with_storage_budget(
    cmd: list[str],
    *,
    tracked_dir: Path | None,
    timeout: float,
    max_bytes: int | None,
    lease: StorageReservation | None,
) -> subprocess.CompletedProcess[str]:
    """Run an external process bounded by pre-launch caps, locked reservation, and live fallback.

    Wait-free pre-launch checks + caller CLI size caps prevent compliant tools from
    overshooting; the 10ms polling loop and ``_cleanup_tracked`` provide containment
    and cleanup if a child crashes or ignores size flags.
    """
    settings = get_settings()
    effective_max = max_bytes
    if lease is not None and (
        max_bytes is not None or settings.data_max_bytes > 0 or settings.min_free_bytes > 0
    ):
        granted = lease.reserve_budget_up_to(max_bytes, minimum_bytes=1)
        if granted is not None:
            effective_max = min(effective_max, granted) if effective_max is not None else granted

    if effective_max is not None:
        already_used = safe_dir_bytes(tracked_dir) if tracked_dir is not None and tracked_dir.exists() else 0
        if effective_max <= 0 or already_used > effective_max:
            raise WatchSkillError(
                f"insufficient remaining storage quota ({effective_max} B, used {already_used} B) "
                "before subprocess launch",
                code="storage.quota_exceeded",
                fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                details={"tracked_dir": str(tracked_dir) if tracked_dir else None, "bytes": already_used, "max_bytes": effective_max},
            )

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    deadline = time.monotonic() + max(1.0, float(timeout))

    # Continuously drain stdout/stderr pipes in daemon threads so large child output never deadlocks.
    max_capture_chars = 2 * 1024 * 1024

    def _drain_stream(stream: Any, chunks: list[str]) -> None:
        if stream is None:
            return
        kept = 0
        try:
            while True:
                piece = stream.read(8192)
                if not piece:
                    break
                if kept < max_capture_chars:
                    take = piece[: max_capture_chars - kept]
                    chunks.append(take)
                    kept += len(take)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    out_chunks: list[str] = []
    err_chunks: list[str] = []
    t_out = threading.Thread(
        target=_drain_stream, args=(proc.stdout, out_chunks), name="ws-sub-stdout", daemon=True
    )
    t_err = threading.Thread(
        target=_drain_stream, args=(proc.stderr, err_chunks), name="ws-sub-stderr", daemon=True
    )
    t_out.start()
    t_err.start()

    def _finish_io() -> tuple[str, str]:
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        return "".join(out_chunks), "".join(err_chunks)

    def _cleanup_tracked() -> None:
        if tracked_dir is not None and tracked_dir.is_dir():
            for child in list(tracked_dir.iterdir()):
                if child.name == "entry.json":
                    continue
                if child.is_dir():
                    atomic_delete_dir(child, managed_root=tracked_dir)
                else:
                    child.unlink(missing_ok=True)
        if lease is not None and tracked_dir is not None:
            try:
                lease.renew(planned_total_bytes=safe_dir_bytes(tracked_dir))
            except WatchSkillError:
                pass

    try:
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                _kill_process_tree(proc)
                out, err = _finish_io()
                _cleanup_tracked()
                raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)

            if tracked_dir is not None and tracked_dir.exists():
                cur_bytes = safe_dir_bytes(tracked_dir)
                if effective_max is not None and cur_bytes > effective_max:
                    _kill_process_tree(proc)
                    _finish_io()
                    _cleanup_tracked()
                    raise WatchSkillError(
                        f"subprocess write ({cur_bytes} B) exceeded remaining storage quota ({effective_max} B)",
                        code="storage.quota_exceeded",
                        fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                        details={"tracked_dir": str(tracked_dir), "bytes": cur_bytes, "max_bytes": effective_max},
                    )
                if lease is not None and cur_bytes > lease.tracked_ceiling:
                    try:
                        lease.reserve_ahead(max(1, cur_bytes - lease.tracked_ceiling))
                    except WatchSkillError:
                        _kill_process_tree(proc)
                        _finish_io()
                        _cleanup_tracked()
                        raise
            time.sleep(0.01)

        stdout, stderr = _finish_io()
        if tracked_dir is not None and tracked_dir.exists():
            cur_bytes = safe_dir_bytes(tracked_dir)
            if effective_max is not None and cur_bytes > effective_max:
                _cleanup_tracked()
                raise WatchSkillError(
                    f"subprocess write ({cur_bytes} B) exceeded remaining storage quota ({effective_max} B)",
                    code="storage.quota_exceeded",
                    fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                    details={"tracked_dir": str(tracked_dir), "bytes": cur_bytes, "max_bytes": effective_max},
                )
            if lease is not None:
                try:
                    lease.renew(planned_total_bytes=cur_bytes)
                except WatchSkillError:
                    _cleanup_tracked()
                    raise
        return subprocess.CompletedProcess(cmd, int(proc.returncode or 0), stdout, stderr)
    except BaseException:
        if proc.poll() is None:
            _kill_process_tree(proc)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        raise


class ActiveReadLease:
    """Handle to an open read-protection lease allowing fail-closed ref extension."""

    def __init__(
        self,
        lease_path: Path,
        refs: list[str],
        ttl: float,
        *,
        lease_id: str = "",
        lease_kind: str = "read",
    ) -> None:
        self._lease_path = lease_path
        self._refs = list(dict.fromkeys(r for r in refs if isinstance(r, str) and r.strip()))
        self._ttl = ttl
        self.lease_id = lease_id
        self.lease_kind = lease_kind
        self._lock = threading.Lock()
        self._released = False

    def protect(self, *more_refs: str | None) -> None:
        clean_more = [r for r in more_refs if isinstance(r, str) and r.strip()]
        if not clean_more:
            return
        with self._lock:
            if self._released:
                raise WatchSkillError(
                    "cannot extend a released read lease",
                    code="storage.busy",
                    fix="open a fresh read lease and retry the read operation",
                    details={"lease_id": self.lease_id},
                )
            new_list = list(dict.fromkeys([*self._refs, *clean_more]))
            if new_list == self._refs and self._lease_path.is_file():
                return
            with storage_lock(timeout=10.0):
                if self._released or not self._lease_path.is_file():
                    raise WatchSkillError(
                        f"active read lease {self.lease_id or self._lease_path.name} missing or released before extension",
                        code="storage.busy",
                        fix="retry the read operation inside a fresh read lease",
                        details={"lease_id": self.lease_id},
                    )
                try:
                    payload = json.loads(self._lease_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise WatchSkillError(
                        f"failed reading active read lease {self._lease_path.name}: {exc}",
                        code="storage.busy",
                        fix="retry once storage metadata is readable again",
                        details={"lease_id": self.lease_id},
                    ) from exc
                merged = list(dict.fromkeys([*(payload.get("protected_refs") or []), *new_list]))
                t_now = time.time()
                payload["protected_refs"] = merged
                payload["heartbeat"] = True
                payload["heartbeat_at"] = t_now
                payload["expires_at"] = t_now + self._ttl
                try:
                    _write_lease_atomic(self._lease_path, payload)
                except (OSError, ValueError) as exc:
                    raise WatchSkillError(
                        f"failed persisting extended read lease {self._lease_path.name}: {exc}",
                        code="storage.busy",
                        fix="check disk health/permissions in data_dir and retry",
                        details={"lease_id": self.lease_id},
                    ) from exc
                # Mutate in-memory refs only AFTER disk persistence succeeded.
                self._refs = new_list


def _normalize_conflict_ref(ref: str) -> str:
    clean = ref.strip()
    return clean.lower() if sys.platform == "win32" and ("\\" in clean or "/" in clean or ":" in clean) else clean


def active_conflicting_read_leases(
    refs: tuple[str, ...] | list[str],
    *,
    data_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Return active non-writer read leases protecting any ref in ``refs`` (fail-closed on unreadable state)."""
    target_refs = {_normalize_conflict_ref(r) for r in refs if isinstance(r, str) and r.strip()}
    if not target_refs:
        return []
    with storage_lock(timeout=10.0):
        leases, read_ok, errors = _read_active_leases_checked(data_dir, reap_stale=True)
    if not read_ok:
        return [{"lease_id": "__unreadable__", "purpose": "lease_dir_unreadable", "errors": errors}]
    conflicts: list[dict[str, Any]] = []
    for lease in leases:
        lease_id = str(lease.get("lease_id") or Path(str(lease.get("_path") or "")).stem)
        if not lease_id.startswith("read_"):
            continue
        if str(lease.get("lease_kind") or "read") == "write_pipeline":
            continue
        held = {
            _normalize_conflict_ref(r)
            for r in (lease.get("protected_refs") or [])
            if isinstance(r, str) and r.strip()
        }
        if target_refs & held:
            conflicts.append(lease)
    return conflicts


def require_consistent_reader_lease(video_id: str, *more_refs: str | None) -> None:
    """Guard readers against live frame/DB swaps and persist read-lease protection atomically.

    Takes the non-blocking ``try_video_mutation_lock`` first; if a writer currently
    holds the swap lock, fails closed with ``storage.busy``. While holding the lock,
    persists any open context read leases on disk so subsequent writers observe them.
    """
    with try_video_mutation_lock(video_id) as got_lock:
        if not got_lock:
            raise WatchSkillError(
                f"video {video_id} is currently committing a frame/index swap",
                code="storage.busy",
                fix="wait for the active watch/index operation to finish and retry",
                details={"video_id": video_id},
            )
        protect_active_read_leases(video_id, *more_refs, lease_kinds=("read",))


@contextmanager
def artifact_read_lease(
    protected_refs: tuple[str, ...] | list[str],
    *,
    purpose: str = "read",
    ttl_seconds: float = _DEFAULT_LEASE_TTL,
    lease_kind: str = "read",
) -> Iterator[ActiveReadLease | None]:
    """Hold a fail-closed active-PID protection lease while reading artifacts."""
    refs = [r for r in protected_refs if isinstance(r, str) and r.strip()]
    if not refs:
        yield None
        return
    settings = get_settings()
    ok_root, reason_root = validate_managed_path(settings.data_dir)
    if not ok_root:
        raise WatchSkillError(
            reason_root,
            code="storage.quota_exceeded",
            fix="configure WATCHSKILL_DATA_DIR to a non-symlink/non-junction directory",
        )
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    kind = lease_kind if lease_kind in {"read", "write_pipeline"} else "read"
    lease_id = f"read_{uuid.uuid4().hex[:12]}"
    lease_path = _leases_dir(settings.data_dir) / f"{lease_id}.json"
    stop_ev = threading.Event()
    ttl = max(1.0, float(ttl_seconds))
    now = time.time()
    handle = ActiveReadLease(lease_path, refs, ttl, lease_id=lease_id, lease_kind=kind)
    with storage_lock(timeout=10.0):
        try:
            _write_lease_atomic(
                lease_path,
                {
                    "lease_id": lease_id,
                    "lease_kind": kind,
                    "pid": os.getpid(),
                    "purpose": purpose,
                    "reserved_bytes": 0,
                    "protected_refs": handle._refs,
                    "heartbeat": True,
                    "heartbeat_at": now,
                    "created_at": now,
                    "expires_at": now + ttl,
                },
            )
        except OSError as exc:
            raise WatchSkillError(
                f"failed writing read lease {lease_path.name}: {exc}",
                code="storage.busy",
                fix="check disk health/permissions in data_dir and retry",
                details={"lease_id": lease_id},
            ) from exc

    def _keepalive() -> None:
        interval = max(0.1, min(30.0, ttl / 3.0))
        while not stop_ev.wait(interval):
            if not lease_path.is_file():
                return
            try:
                with storage_lock(timeout=2.0):
                    if not lease_path.is_file():
                        return
                    payload = json.loads(lease_path.read_text(encoding="utf-8"))
                    t_now = time.time()
                    payload["heartbeat"] = True
                    payload["heartbeat_at"] = t_now
                    payload["expires_at"] = t_now + ttl
                    _write_lease_atomic(lease_path, payload)
            except Exception:  # noqa: BLE001
                pass

    hb = threading.Thread(target=_keepalive, daemon=True, name=f"ws-rlease-{lease_id}")
    hb.start()
    stack_token = _ACTIVE_READ_LEASES.set((*_ACTIVE_READ_LEASES.get(), handle))
    try:
        yield handle
    finally:
        handle._released = True
        _ACTIVE_READ_LEASES.reset(stack_token)
        stop_ev.set()
        _unlink_lease_quietly(lease_path)

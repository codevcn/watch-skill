"""Hybrid FFmpeg frame extraction — single-pass clustered decode + bounded sparse seeks."""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from watch_skill.errors import PerceptionError, WatchSkillError
from watch_skill.health.binaries import require_binary

_ORIG_SUBPROCESS_RUN = subprocess.run

MAX_READ_DIMENSION = 1998  # Safe ceiling for wide/portrait frame reading tools

_SHOWINFO_RE = re.compile(r"\bn:\s*(\d+)\b.*?\bpts_time:([^\s]+)")
_DEFAULT_CLUSTER_GAP_SECONDS = 5.0
_DEFAULT_MIN_CLUSTER_SIZE = 3
_DEFAULT_MAX_CLUSTER_TARGETS = 100
_DEFAULT_MAX_CLUSTER_SPAN_SECONDS = 75.0
_DEFAULT_MAX_FALLBACK_SPARSE = 8
_SEEK_PRE_MARGIN_SECONDS = 3.0


@dataclass
class ExtractedFrame:
    """One extraction result tied to both requested and decoded stream timestamps."""

    requested_seconds: float
    actual_seconds: float
    path: Path | None
    ok: bool = True
    error: str | None = None


def scale_filter(width: int) -> str:
    """Downscale wide or tall sources without upscaling small clips."""
    return (
        f"scale=w='min({width},iw)':h='min({MAX_READ_DIMENSION},ih)':"
        "force_original_aspect_ratio=decrease:force_divisible_by=2"
    )


def _need_ffmpeg() -> str:
    # Prefer PATH (so test monkeypatching shutil.which or PATH overrides works),
    # then fall back to portable managed binaries via require_binary("ffmpeg").
    found = shutil.which("ffmpeg")
    if found is not None:
        return found
    return str(require_binary("ffmpeg"))


def _parse_showinfo_pts(stderr: str) -> list[tuple[int, float]]:
    """Extract ordered (0-based showinfo index, container pts_time) pairs."""
    out: list[tuple[int, float]] = []
    for match in _SHOWINFO_RE.finditer(stderr):
        idx_raw, pts_raw = match.group(1), match.group(2)
        if pts_raw.upper() in {"N/A", "NAN", "INF", "-INF"}:
            continue
        try:
            pts = float(pts_raw)
        except ValueError:
            continue
        if math.isfinite(pts):
            out.append((int(idx_raw), pts))
    return out


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _prepare_targets(
    timestamps: Sequence[float],
    duration_seconds: float | None,
) -> tuple[list[tuple[float, float]], list[float]]:
    """Validate finite timestamps and preserve requested->clamped mapping without collapsing keys."""
    max_t = (
        max(0.0, float(duration_seconds) - 0.02)
        if duration_seconds is not None and duration_seconds > 0.05
        else None
    )
    req_map: dict[float, float] = {}
    for raw in timestamps:
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise PerceptionError(
                f"invalid frame timestamp: {raw!r}",
                code="perceive.invalid_timestamp",
                fix="pass finite non-negative numbers in seconds",
            ) from exc
        if not math.isfinite(val) or val < 0.0:
            raise PerceptionError(
                f"invalid frame timestamp: {raw!r}",
                code="perceive.invalid_timestamp",
                fix="pass finite non-negative timestamps in seconds",
            )
        req_key = round(val, 6)
        clamped = val
        if max_t is not None:
            clamped = min(clamped, max_t)
        req_map[req_key] = round(max(0.0, clamped), 6)

    req_pairs = [(req, req_map[req]) for req in sorted(req_map)]
    unique_clamped = sorted({clamped for _, clamped in req_pairs})
    return req_pairs, unique_clamped


def _plan_clusters(
    targets: list[float],
    *,
    cluster_gap_seconds: float,
    max_cluster_span_seconds: float,
    max_cluster_targets: int,
) -> list[list[float]]:
    if not targets:
        return []
    clusters: list[list[float]] = [[targets[0]]]
    for t in targets[1:]:
        cur = clusters[-1]
        if (
            (t - cur[-1]) <= cluster_gap_seconds
            and (t - cur[0]) <= max_cluster_span_seconds
            and len(cur) < max_cluster_targets
        ):
            cur.append(t)
        else:
            clusters.append([t])
    return clusters


def _normalize_actual_ts(raw_pts: float, start_time_seconds: float) -> float:
    return round(max(0.0, raw_pts - start_time_seconds), 6)


def _is_cancelled(
    cancel_event: threading.Event | None,
    is_cancelled: Callable[[], bool] | None,
) -> bool:
    return bool(
        (cancel_event is not None and cancel_event.is_set())
        or (is_cancelled is not None and is_cancelled())
    )


def _terminate_process(proc: subprocess.Popen[str]) -> None:
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _resolve_active_quota_lease() -> Any | None:
    """Return active storage lease only when bounded quota/free-space rules apply."""
    from watch_skill.config import get_settings  # noqa: PLC0415
    from watch_skill.health.storage import active_storage_lease  # noqa: PLC0415

    settings = get_settings()
    if settings.data_max_bytes <= 0 and settings.min_free_bytes <= 0:
        return None
    return active_storage_lease()


def _enforce_perception_headroom(
    lease: Any | None,
    monitored_dir: Path | None,
    quota_tripped: threading.Event | None = None,
) -> None:
    """Fail fast on quota overrun during perception without touching uncapped runs."""
    if quota_tripped is not None and quota_tripped.is_set():
        raise WatchSkillError(
            "perception temporary writes aborted after storage quota overrun",
            code="storage.quota_exceeded",
            fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
        )
    if lease is None:
        return
    from watch_skill.health.storage import safe_dir_bytes  # noqa: PLC0415

    cur_bytes = (
        sum(safe_dir_bytes(p) for p in lease._tracked_paths)
        if getattr(lease, "_tracked_paths", None)
        else (safe_dir_bytes(monitored_dir) if monitored_dir is not None and monitored_dir.exists() else 0)
    )
    if cur_bytes > lease.tracked_ceiling:
        try:
            lease.reserve_ahead(max(1, cur_bytes - lease.tracked_ceiling))
        except WatchSkillError:
            if quota_tripped is not None:
                quota_tripped.set()
            raise


def _run_ffmpeg(
    cmd: list[str],
    *,
    timeout: float,
    cancel_event: threading.Event | None,
    is_cancelled: Callable[[], bool] | None = None,
    storage_lease: Any | None = None,
    monitored_dir: Path | None = None,
    quota_tripped: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    _enforce_perception_headroom(storage_lease, monitored_dir, quota_tripped)
    if _is_cancelled(cancel_event, is_cancelled):
        raise PerceptionError(
            "frame extraction cancelled before launch",
            code="perceive.cancelled",
            fix="retry watch_video if cancellation was unintentional",
        )
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"ffmpeg timed out after {timeout:.1f}s") from exc

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(pipe: Any, sink: list[str]) -> None:
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                sink.append(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(0.1, float(timeout))
    try:
        while proc.poll() is None:
            _enforce_perception_headroom(storage_lease, monitored_dir, quota_tripped)
            if _is_cancelled(cancel_event, is_cancelled):
                _terminate_process(proc)
                raise PerceptionError(
                    "frame extraction cancelled during FFmpeg decode",
                    code="perceive.cancelled",
                    fix="retry watch_video if cancellation was unintentional",
                )
            if time.monotonic() >= deadline:
                _terminate_process(proc)
                raise TimeoutError(f"ffmpeg timed out after {timeout:.1f}s")
            if cancel_event is not None and is_cancelled is None:
                cancel_event.wait(0.05)
            else:
                time.sleep(0.05)
        _enforce_perception_headroom(storage_lease, monitored_dir, quota_tripped)
        if _is_cancelled(cancel_event, is_cancelled):
            raise PerceptionError(
                "frame extraction cancelled during FFmpeg decode",
                code="perceive.cancelled",
                fix="retry watch_video if cancellation was unintentional",
            )
    finally:
        if proc.poll() is None:
            _terminate_process(proc)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

    return subprocess.CompletedProcess(
        args=cmd,
        returncode=int(proc.returncode or 0),
        stdout="".join(out_chunks),
        stderr="".join(err_chunks),
    )


def _extract_sparse_one(
    ffmpeg: str,
    video_path: Path,
    target_rel: float,
    dest: Path,
    *,
    width: int,
    start_time_seconds: float,
    timeout: float,
    cancel_event: threading.Event | None,
    is_cancelled: Callable[[], bool] | None = None,
    use_input_seek: bool = True,
    storage_lease: Any | None = None,
    quota_tripped: threading.Event | None = None,
) -> ExtractedFrame:
    dest.parent.mkdir(parents=True, exist_ok=True)
    _enforce_perception_headroom(storage_lease, dest.parent, quota_tripped)
    vf = f"{scale_filter(width)},showinfo"
    if use_input_seek and target_rel > 0.0:
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "info",
            "-copyts",
            "-protocol_whitelist",
            "file,pipe",
            "-ss",
            f"{target_rel:.6f}",
            "-i",
            str(video_path.resolve()),
            "-vf",
            vf,
            "-frames:v",
            "1",
            "-q:v",
            "4",
            str(dest),
        ]
    else:
        # Bounded non-seek fallback for streams (such as short .ts segments) where
        # fast input seek overshoots or skips packets before the first valid frame.
        target_abs = round(start_time_seconds + target_rel, 6)
        select_expr = f"if(isnan(prev_t),gte(t,{target_abs:.6f}),lt(prev_t,{target_abs:.6f})*gte(t,{target_abs:.6f}))"
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "info",
            "-copyts",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(video_path.resolve()),
            "-to",
            f"{target_abs + 1.5:.6f}",
            "-vf",
            f"select='{select_expr}',{vf}",
            "-frames:v",
            "1",
            "-fps_mode:v",
            "vfr",
            "-q:v",
            "4",
            str(dest),
        ]

    try:
        proc = _run_ffmpeg(
            cmd,
            timeout=timeout,
            cancel_event=cancel_event,
            is_cancelled=is_cancelled,
            storage_lease=storage_lease,
            monitored_dir=dest.parent,
            quota_tripped=quota_tripped,
        )
    except TimeoutError as exc:
        _safe_unlink(dest)
        return ExtractedFrame(
            requested_seconds=target_rel,
            actual_seconds=target_rel,
            path=None,
            ok=False,
            error=str(exc),
        )
    except PerceptionError as exc:
        _safe_unlink(dest)
        return ExtractedFrame(
            requested_seconds=target_rel,
            actual_seconds=target_rel,
            path=None,
            ok=False,
            error=str(exc),
        )

    pts_list = _parse_showinfo_pts(proc.stderr)
    if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0 and pts_list:
        actual = _normalize_actual_ts(pts_list[0][1], start_time_seconds)
        return ExtractedFrame(
            requested_seconds=target_rel,
            actual_seconds=actual,
            path=dest,
            ok=True,
        )

    _safe_unlink(dest)
    if (
        not _is_cancelled(cancel_event, is_cancelled)
        and use_input_seek
        and target_rel <= 30.0
    ):
        return _extract_sparse_one(
            ffmpeg,
            video_path,
            target_rel,
            dest,
            width=width,
            start_time_seconds=start_time_seconds,
            timeout=timeout,
            cancel_event=cancel_event,
            is_cancelled=is_cancelled,
            use_input_seek=False,
            storage_lease=storage_lease,
            quota_tripped=quota_tripped,
        )

    if not _is_cancelled(cancel_event, is_cancelled) and not use_input_seek and target_rel > 0.0:
        # Request landed after the final frame PTS (e.g., 3.98s on a 10fps 4.0s clip whose last frame is at 3.90s).
        tail_dir = dest.parent / f".tail_{os.getpid()}_{threading.get_ident()}"
        tail_dir.mkdir(parents=True, exist_ok=True)
        try:
            tail_start = max(0.0, target_rel - 0.5)
            tail_cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "info", "-copyts"]
            if tail_start > 0.0:
                tail_cmd += ["-ss", f"{tail_start:.6f}"]
            tail_cmd += [
                "-i",
                str(video_path.resolve()),
                "-to",
                f"{start_time_seconds + target_rel + 0.5:.6f}",
                "-vf",
                vf,
                "-fps_mode:v",
                "vfr",
                "-q:v",
                "4",
                str(tail_dir / "%06d.jpg"),
            ]
            tail_proc = _run_ffmpeg(
                tail_cmd,
                timeout=timeout,
                cancel_event=cancel_event,
                is_cancelled=is_cancelled,
                storage_lease=storage_lease,
                monitored_dir=dest.parent,
                quota_tripped=quota_tripped,
            )
            tail_pts = _parse_showinfo_pts(tail_proc.stderr)
            if tail_proc.returncode == 0 and tail_pts:
                target_abs = start_time_seconds + target_rel
                valid_tail = [
                    (idx0, pts)
                    for idx0, pts in tail_pts
                    if pts <= target_abs + 0.05
                ]
                chosen_idx, chosen_pts = (valid_tail[-1] if valid_tail else tail_pts[-1])
                cand_img = tail_dir / f"{chosen_idx + 1:06d}.jpg"
                if cand_img.is_file() and cand_img.stat().st_size > 0:
                    shutil.copy2(cand_img, dest)
                    return ExtractedFrame(
                        requested_seconds=target_rel,
                        actual_seconds=_normalize_actual_ts(chosen_pts, start_time_seconds),
                        path=dest,
                        ok=True,
                    )
        except (TimeoutError, PerceptionError):
            pass
        finally:
            shutil.rmtree(tail_dir, ignore_errors=True)

    detail = (proc.stderr or "").strip().splitlines()
    if proc.returncode == 0 and not pts_list:
        err_msg = "ffmpeg decoded frame without valid showinfo PTS"
    else:
        err_msg = detail[-1] if detail else f"ffmpeg exit {proc.returncode}"
    return ExtractedFrame(
        requested_seconds=target_rel,
        actual_seconds=target_rel,
        path=None,
        ok=False,
        error=err_msg,
    )


def _extract_cluster(
    ffmpeg: str,
    video_path: Path,
    cluster: list[float],
    out_dir: Path,
    cluster_id: int,
    *,
    width: int,
    start_time_seconds: float,
    timeout: float,
    cancel_event: threading.Event | None,
    is_cancelled: Callable[[], bool] | None = None,
    allow_noseek_retry: bool = True,
    storage_lease: Any | None = None,
    quota_tripped: threading.Event | None = None,
) -> tuple[dict[float, ExtractedFrame], list[float]]:
    """Decode one time window once and extract all requested targets in cluster."""
    _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)
    stage_dir = out_dir / f".hybrid_stage_{os.getpid()}_{cluster_id}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    results: dict[float, ExtractedFrame] = {}
    missing: list[float] = []

    try:
        c_start = cluster[0]
        c_end = cluster[-1]
        pre_seek = 0.0 if c_start <= _SEEK_PRE_MARGIN_SECONDS else max(0.0, c_start - _SEEK_PRE_MARGIN_SECONDS)
        if not allow_noseek_retry:
            pre_seek = 0.0
        stop_pts = round(start_time_seconds + c_end + 1.5, 6)

        terms = []
        for t_rel in cluster:
            t_abs = round(start_time_seconds + t_rel, 6)
            terms.append(f"if(isnan(prev_t),gte(t,{t_abs:.6f}),lt(prev_t,{t_abs:.6f})*gte(t,{t_abs:.6f}))")
        vf = f"select='{'+'.join(terms)}',{scale_filter(width)},showinfo"
        pattern = stage_dir / "%06d.jpg"

        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "info", "-copyts", "-protocol_whitelist", "file,pipe"]
        if pre_seek > 0.0:
            cmd += ["-ss", f"{pre_seek:.6f}"]
        cmd += [
            "-i",
            str(video_path.resolve()),
            "-to",
            f"{stop_pts:.6f}",
            "-vf",
            vf,
            "-fps_mode:v",
            "vfr",
            "-q:v",
            "4",
            str(pattern),
        ]

        try:
            proc = _run_ffmpeg(
                cmd,
                timeout=timeout,
                cancel_event=cancel_event,
                is_cancelled=is_cancelled,
                storage_lease=storage_lease,
                monitored_dir=out_dir,
                quota_tripped=quota_tripped,
            )
        except (TimeoutError, PerceptionError) as exc:
            err = str(exc)
            for t_rel in cluster:
                results[t_rel] = ExtractedFrame(t_rel, t_rel, None, ok=False, error=err)
            return results, []

        pts_pairs = _parse_showinfo_pts(proc.stderr)
        if proc.returncode != 0 or not pts_pairs:
            if (
                not _is_cancelled(cancel_event, is_cancelled)
                and allow_noseek_retry
                and pre_seek > 0.0
                and c_start <= 30.0
            ):
                shutil.rmtree(stage_dir, ignore_errors=True)
                return _extract_cluster(
                    ffmpeg,
                    video_path,
                    cluster,
                    out_dir,
                    cluster_id,
                    width=width,
                    start_time_seconds=start_time_seconds,
                    timeout=timeout,
                    cancel_event=cancel_event,
                    is_cancelled=is_cancelled,
                    allow_noseek_retry=False,
                    storage_lease=storage_lease,
                    quota_tripped=quota_tripped,
                )
            detail = (proc.stderr or "").strip().splitlines()
            err = detail[-1] if detail else f"ffmpeg cluster exit {proc.returncode}"
            for t_rel in cluster:
                results[t_rel] = ExtractedFrame(t_rel, t_rel, None, ok=False, error=err)
            return results, []

        emitted: list[tuple[Path, float]] = []
        for idx0, raw_pts in pts_pairs:
            img_path = stage_dir / f"{idx0 + 1:06d}.jpg"
            if img_path.is_file() and img_path.stat().st_size > 0:
                emitted.append((img_path, _normalize_actual_ts(raw_pts, start_time_seconds)))

        if not emitted:
            for t_rel in cluster:
                results[t_rel] = ExtractedFrame(
                    t_rel, t_rel, None, ok=False, error="ffmpeg produced no readable output frames"
                )
            return results, []

        emitted_idx = 0
        for seq_idx, t_rel in enumerate(cluster):
            while emitted_idx < len(emitted) and emitted[emitted_idx][1] < (t_rel - 1e-4):
                emitted_idx += 1
            if emitted_idx >= len(emitted):
                missing.append(t_rel)
                continue

            src_path, actual_ts = emitted[emitted_idx]
            dest_name = out_dir / f"hybrid_{cluster_id:03d}_{seq_idx:04d}.jpg"
            _safe_unlink(dest_name)
            shutil.copy2(src_path, dest_name)
            results[t_rel] = ExtractedFrame(
                requested_seconds=t_rel,
                actual_seconds=actual_ts,
                path=dest_name,
                ok=True,
            )
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    return results, missing


def extract_frames_at(
    video_path: Path,
    timestamps: Sequence[float],
    out_dir: Path,
    *,
    width: int = 512,
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
    max_concurrent: int = 4,
    timeout_per_job_seconds: float = 60.0,
    cancel_event: threading.Event | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cluster_gap_seconds: float = _DEFAULT_CLUSTER_GAP_SECONDS,
    min_cluster_size: int = _DEFAULT_MIN_CLUSTER_SIZE,
    max_cluster_span_seconds: float = _DEFAULT_MAX_CLUSTER_SPAN_SECONDS,
    max_cluster_targets: int = _DEFAULT_MAX_CLUSTER_TARGETS,
) -> list[ExtractedFrame]:
    """Extract requested timestamps via adaptive grouped decode + bounded sparse seeks.

    Returns one :class:`ExtractedFrame` per unique sorted requested timestamp with
    decoded ``actual_seconds`` parsed from FFmpeg ``showinfo`` container PTS.
    """
    req_pairs, targets = _prepare_targets(timestamps, duration_seconds)
    if not targets:
        return []

    ffmpeg = _need_ffmpeg()
    out_dir.mkdir(parents=True, exist_ok=True)
    workers = max(1, min(4, int(max_concurrent)))
    storage_lease = _resolve_active_quota_lease()
    quota_tripped = threading.Event() if storage_lease is not None else None
    before_entries = (
        {p.name for p in out_dir.iterdir()}
        if storage_lease is not None and out_dir.is_dir()
        else set()
    )

    try:
        return _extract_frames_at_body(
            req_pairs=req_pairs,
            targets=targets,
            ffmpeg=ffmpeg,
            video_path=video_path,
            out_dir=out_dir,
            width=width,
            start_time_seconds=start_time_seconds,
            workers=workers,
            timeout_per_job_seconds=timeout_per_job_seconds,
            cancel_event=cancel_event,
            is_cancelled=is_cancelled,
            cluster_gap_seconds=cluster_gap_seconds,
            min_cluster_size=min_cluster_size,
            max_cluster_span_seconds=max_cluster_span_seconds,
            max_cluster_targets=max_cluster_targets,
            storage_lease=storage_lease,
            quota_tripped=quota_tripped,
        )
    except WatchSkillError:
        if storage_lease is not None:
            from watch_skill.health.storage import rollback_new_children  # noqa: PLC0415

            rollback_new_children(out_dir, before_entries)
        raise


def _extract_frames_at_body(
    *,
    req_pairs: list[tuple[float, float]],
    targets: list[float],
    ffmpeg: str,
    video_path: Path,
    out_dir: Path,
    width: int,
    start_time_seconds: float,
    workers: int,
    timeout_per_job_seconds: float,
    cancel_event: threading.Event | None,
    is_cancelled: Callable[[], bool] | None,
    cluster_gap_seconds: float,
    min_cluster_size: int,
    max_cluster_span_seconds: float,
    max_cluster_targets: int,
    storage_lease: Any | None,
    quota_tripped: threading.Event | None,
) -> list[ExtractedFrame]:
    _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)

    clusters = _plan_clusters(
        targets,
        cluster_gap_seconds=cluster_gap_seconds,
        max_cluster_span_seconds=max_cluster_span_seconds,
        max_cluster_targets=max_cluster_targets,
    )

    grouped_clusters: list[tuple[int, list[float]]] = []
    sparse_targets: list[float] = []
    for cid, cluster in enumerate(clusters):
        if len(cluster) >= max(2, min_cluster_size):
            grouped_clusters.append((cid, cluster))
        else:
            sparse_targets.extend(cluster)

    by_clamped: dict[float, ExtractedFrame] = {}
    missing_targets: list[float] = []

    if grouped_clusters:
        if len(grouped_clusters) == 1 or workers == 1:
            for cid, cluster in grouped_clusters:
                _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)
                res_map, missing = _extract_cluster(
                    ffmpeg,
                    video_path,
                    cluster,
                    out_dir,
                    cid,
                    width=width,
                    start_time_seconds=start_time_seconds,
                    timeout=timeout_per_job_seconds,
                    cancel_event=cancel_event,
                    is_cancelled=is_cancelled,
                    storage_lease=storage_lease,
                    quota_tripped=quota_tripped,
                )
                _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)
                by_clamped.update(res_map)
                missing_targets.extend(missing)
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(grouped_clusters))) as pool:
                futs = {
                    pool.submit(
                        _extract_cluster,
                        ffmpeg,
                        video_path,
                        cluster,
                        out_dir,
                        cid,
                        width=width,
                        start_time_seconds=start_time_seconds,
                        timeout=timeout_per_job_seconds,
                        cancel_event=cancel_event,
                        is_cancelled=is_cancelled,
                        storage_lease=storage_lease,
                        quota_tripped=quota_tripped,
                    ): cid
                    for cid, cluster in grouped_clusters
                }
                for fut in as_completed(futs):
                    res_map, missing = fut.result()
                    _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)
                    by_clamped.update(res_map)
                    missing_targets.extend(missing)

    # Bounded fallback: retry at most a few isolated missing targets via sparse seeks;
    # never fan out silently into dozens of per-frame subprocesses.
    if missing_targets:
        if _is_cancelled(cancel_event, is_cancelled):
            for t_rel in missing_targets:
                by_clamped[t_rel] = ExtractedFrame(
                    requested_seconds=t_rel,
                    actual_seconds=t_rel,
                    path=None,
                    ok=False,
                    error="frame extraction cancelled",
                )
        elif len(missing_targets) <= _DEFAULT_MAX_FALLBACK_SPARSE:
            sparse_targets.extend(missing_targets)
        else:
            for t_rel in missing_targets:
                by_clamped[t_rel] = ExtractedFrame(
                    requested_seconds=t_rel,
                    actual_seconds=t_rel,
                    path=None,
                    ok=False,
                    error="frame missing after grouped decode (exceeded bounded sparse fallback limit)",
                )

    if sparse_targets:
        if _is_cancelled(cancel_event, is_cancelled):
            for t_rel in sparse_targets:
                by_clamped[t_rel] = ExtractedFrame(
                    requested_seconds=t_rel,
                    actual_seconds=t_rel,
                    path=None,
                    ok=False,
                    error="frame extraction cancelled",
                )
        elif len(sparse_targets) == 1 or workers == 1:
            for idx, t_rel in enumerate(sparse_targets):
                _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)
                dest = out_dir / f"sparse_{idx:04d}.jpg"
                by_clamped[t_rel] = _extract_sparse_one(
                    ffmpeg,
                    video_path,
                    t_rel,
                    dest,
                    width=width,
                    start_time_seconds=start_time_seconds,
                    timeout=timeout_per_job_seconds,
                    cancel_event=cancel_event,
                    is_cancelled=is_cancelled,
                    storage_lease=storage_lease,
                    quota_tripped=quota_tripped,
                )
                _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(sparse_targets))) as pool:
                futs = {
                    pool.submit(
                        _extract_sparse_one,
                        ffmpeg,
                        video_path,
                        t_rel,
                        out_dir / f"sparse_{idx:04d}.jpg",
                        width=width,
                        start_time_seconds=start_time_seconds,
                        timeout=timeout_per_job_seconds,
                        cancel_event=cancel_event,
                        is_cancelled=is_cancelled,
                        storage_lease=storage_lease,
                        quota_tripped=quota_tripped,
                    ): t_rel
                    for idx, t_rel in enumerate(sparse_targets)
                }
                for fut in as_completed(futs):
                    frame_res = fut.result()
                    _enforce_perception_headroom(storage_lease, out_dir, quota_tripped)
                    by_clamped[frame_res.requested_seconds] = frame_res

    out: list[ExtractedFrame] = []
    primary_claimed: set[float] = set()
    for idx, (req_ts, clamped_ts) in enumerate(req_pairs):
        base = by_clamped[clamped_ts]
        frame_path = base.path
        if base.ok and base.path is not None and base.path.is_file():
            if clamped_ts not in primary_claimed:
                primary_claimed.add(clamped_ts)
            else:
                alias_path = out_dir / f"alias_{idx:04d}.jpg"
                _safe_unlink(alias_path)
                shutil.copy2(base.path, alias_path)
                frame_path = alias_path
        out.append(
            ExtractedFrame(
                requested_seconds=req_ts,
                actual_seconds=base.actual_seconds,
                path=frame_path,
                ok=base.ok,
                error=base.error,
            )
        )
    return out

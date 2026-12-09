"""Hybrid FFmpeg frame extraction — single-pass clustered decode + bounded sparse seeks."""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from watch_skill.errors import PerceptionError
from watch_skill.health.binaries import require_binary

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


def _clamp_targets(
    timestamps: Sequence[float],
    duration_seconds: float | None,
) -> list[float]:
    max_t = (
        max(0.0, float(duration_seconds) - 0.02)
        if duration_seconds is not None and duration_seconds > 0.05
        else None
    )
    cleaned: set[float] = set()
    for raw in timestamps:
        val = max(0.0, float(raw))
        if max_t is not None:
            val = min(val, max_t)
        cleaned.add(round(val, 6))
    return sorted(cleaned)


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


def _run_ffmpeg(
    cmd: list[str],
    *,
    timeout: float,
    cancel_event: threading.Event | None,
) -> subprocess.CompletedProcess[str]:
    if cancel_event is not None and cancel_event.is_set():
        raise PerceptionError(
            "frame extraction cancelled before launch",
            code="perceive.cancelled",
            fix="retry watch_video if cancellation was unintentional",
        )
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
    use_input_seek: bool = True,
) -> ExtractedFrame:
    dest.parent.mkdir(parents=True, exist_ok=True)
    vf = f"{scale_filter(width)},showinfo"
    if use_input_seek and target_rel > 0.0:
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "info",
            "-copyts",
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
        proc = _run_ffmpeg(cmd, timeout=timeout, cancel_event=cancel_event)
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
    if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
        actual = _normalize_actual_ts(pts_list[0][1], start_time_seconds) if pts_list else target_rel
        return ExtractedFrame(
            requested_seconds=target_rel,
            actual_seconds=actual,
            path=dest,
            ok=True,
        )

    _safe_unlink(dest)
    if use_input_seek and target_rel <= 30.0:
        return _extract_sparse_one(
            ffmpeg,
            video_path,
            target_rel,
            dest,
            width=width,
            start_time_seconds=start_time_seconds,
            timeout=timeout,
            cancel_event=cancel_event,
            use_input_seek=False,
        )

    detail = (proc.stderr or "").strip().splitlines()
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
    allow_noseek_retry: bool = True,
) -> tuple[dict[float, ExtractedFrame], list[float]]:
    """Decode one time window once and extract all requested targets in cluster."""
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

        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "info", "-copyts"]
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
            proc = _run_ffmpeg(cmd, timeout=timeout, cancel_event=cancel_event)
        except (TimeoutError, PerceptionError) as exc:
            err = str(exc)
            for t_rel in cluster:
                results[t_rel] = ExtractedFrame(t_rel, t_rel, None, ok=False, error=err)
            return results, []

        pts_pairs = _parse_showinfo_pts(proc.stderr)
        if proc.returncode != 0 or not pts_pairs:
            if allow_noseek_retry and pre_seek > 0.0 and c_start <= 30.0:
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
                    allow_noseek_retry=False,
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

        used_sources: set[Path] = set()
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
            if src_path not in used_sources:
                shutil.copy2(src_path, dest_name)
                used_sources.add(src_path)
            else:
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
    cluster_gap_seconds: float = _DEFAULT_CLUSTER_GAP_SECONDS,
    min_cluster_size: int = _DEFAULT_MIN_CLUSTER_SIZE,
    max_cluster_span_seconds: float = _DEFAULT_MAX_CLUSTER_SPAN_SECONDS,
    max_cluster_targets: int = _DEFAULT_MAX_CLUSTER_TARGETS,
) -> list[ExtractedFrame]:
    """Extract requested timestamps via adaptive grouped decode + bounded sparse seeks.

    Returns one :class:`ExtractedFrame` per unique sorted normalized timestamp with
    decoded ``actual_seconds`` parsed from FFmpeg ``showinfo`` container PTS.
    """
    targets = _clamp_targets(timestamps, duration_seconds)
    if not targets:
        return []

    ffmpeg = _need_ffmpeg()
    out_dir.mkdir(parents=True, exist_ok=True)
    workers = max(1, min(4, int(max_concurrent)))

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

    by_target: dict[float, ExtractedFrame] = {}
    missing_targets: list[float] = []

    if grouped_clusters:
        if len(grouped_clusters) == 1 or workers == 1:
            for cid, cluster in grouped_clusters:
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
                )
                by_target.update(res_map)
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
                    ): cid
                    for cid, cluster in grouped_clusters
                }
                for fut in as_completed(futs):
                    res_map, missing = fut.result()
                    by_target.update(res_map)
                    missing_targets.extend(missing)

    # Bounded fallback: retry at most a few isolated missing targets via sparse seeks;
    # never fan out silently into dozens of per-frame subprocesses.
    if missing_targets:
        if len(missing_targets) <= _DEFAULT_MAX_FALLBACK_SPARSE:
            sparse_targets.extend(missing_targets)
        else:
            for t_rel in missing_targets:
                by_target[t_rel] = ExtractedFrame(
                    requested_seconds=t_rel,
                    actual_seconds=t_rel,
                    path=None,
                    ok=False,
                    error="frame missing after grouped decode (exceeded bounded sparse fallback limit)",
                )

    if sparse_targets:
        if len(sparse_targets) == 1 or workers == 1:
            for idx, t_rel in enumerate(sparse_targets):
                dest = out_dir / f"sparse_{idx:04d}.jpg"
                by_target[t_rel] = _extract_sparse_one(
                    ffmpeg,
                    video_path,
                    t_rel,
                    dest,
                    width=width,
                    start_time_seconds=start_time_seconds,
                    timeout=timeout_per_job_seconds,
                    cancel_event=cancel_event,
                )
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
                    ): t_rel
                    for idx, t_rel in enumerate(sparse_targets)
                }
                for fut in as_completed(futs):
                    frame_res = fut.result()
                    by_target[frame_res.requested_seconds] = frame_res

    return [by_target[t] for t in targets]

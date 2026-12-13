"""Audio extraction and overlap-aware chunk planning for STT.

Privacy invariant: this module produces the ONLY artifact that may ever be
sent to a cloud API — mono 16 kHz mp3 audio — and cloud.py refuses to send
even that unless cloud STT is explicitly enabled.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import uuid
from contextlib import nullcontext
from pathlib import Path

from watch_skill.errors import TranscriptionError, WatchSkillError
from watch_skill.health.binaries import require_binary

MAX_UPLOAD_BYTES = 24 * 1024 * 1024  # margin under both APIs' 25 MB cap
CHUNK_OVERLAP_SECONDS = 2.0  # fixes the reference's words-lost-at-boundary bug


def extract_audio(
    video_path: Path,
    out_path: Path,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
) -> Path:
    """Extract mono 16 kHz 64 kbps mp3 (~480 kB/min), optionally windowed.

    Focused watches pass start/end so whisper only ever sees the requested
    window — transcribing a 10-minute video to answer about its first minute
    is wasted compute (and on CPU, tens of minutes)."""
    ffmpeg = require_binary("ffmpeg")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = out_path.parent / f".audio_stage_{uuid.uuid4().hex[:8]}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged_out = stage_dir / out_path.name

    from watch_skill.config import get_settings  # noqa: PLC0415
    from watch_skill.health.storage import (  # noqa: PLC0415
        active_storage_lease,
        reserve_storage,
        run_subprocess_with_storage_budget,
        safe_dir_bytes,
    )

    lease = active_storage_lease()
    settings = get_settings()
    capped = settings.data_max_bytes > 0 or settings.min_free_bytes > 0
    own_ctx = (
        reserve_storage(
            estimated_bytes=65536,
            minimum_bytes=1,
            purpose="extract_audio",
            tracked_paths=[stage_dir],
        )
        if (lease is None and capped)
        else nullcontext(lease)
    )

    try:
        with own_ctx as active_lease:
            max_audio: int | None = None
            if active_lease is not None and capped:
                rem = active_lease.remaining_budget()
                cur_tracked = (
                    sum(safe_dir_bytes(p) for p in active_lease._tracked_paths)
                    if active_lease._tracked_paths
                    else 0
                )
                if rem is not None:
                    # Cap child ffmpeg write to actual reserved + remaining headroom without exceeding data_max_bytes.
                    avail = rem + active_lease.reserved_bytes
                    max_audio = max(0, avail - cur_tracked) if active_lease is lease else avail
                    if active_lease is not lease:
                        max_audio = active_lease.reserve_budget_up_to(max_audio, minimum_bytes=1)
                    elif max_audio <= 0:
                        active_lease.reserve_ahead(1, slab_bytes=1)

            window: list[str] = []
            if start_seconds is not None and start_seconds > 0:
                window += ["-ss", f"{start_seconds:.3f}"]
            if end_seconds is not None:
                window += ["-to", f"{end_seconds:.3f}"]
            if max_audio is not None and max_audio <= 0:
                raise WatchSkillError(
                    "remaining storage quota is exhausted before audio extraction",
                    code="storage.quota_exceeded",
                    fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                )
            fs_args = ["-fs", str(int(max_audio))] if max_audio is not None else []
            cmd = [
                str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
                "-protocol_whitelist", "file,pipe",
                *window,
                "-i", str(video_path.resolve()),
                "-vn", "-acodec", "libmp3lame", "-ar", "16000", "-ac", "1", "-b:a", "64k",
                *fs_args,
                str(staged_out.resolve()),
            ]
            # Wait: check total disk growth inside stage_dir when outer lease tracks work_dir vs isolated own_lease
            run_lease = None if active_lease is lease else active_lease
            try:
                result = run_subprocess_with_storage_budget(
                    cmd,
                    tracked_dir=stage_dir,
                    timeout=1800.0,
                    max_bytes=max_audio,
                    lease=run_lease,
                )
            except WatchSkillError:
                out_path.unlink(missing_ok=True)
                raise
            if result.returncode != 0 or not staged_out.is_file() or staged_out.stat().st_size == 0:
                raise TranscriptionError(
                    "audio extraction failed — the video may have no audio track",
                    code="transcribe.no_audio",
                    fix="a silent video is fine — OCR and vision still index it; if "
                    "audio should exist, re-download the source",
                    details={"stderr": result.stderr[-1000:]},
                )
            if max_audio is not None and staged_out.stat().st_size > max_audio:
                raise WatchSkillError(
                    f"extracted audio ({staged_out.stat().st_size} B) exceeded storage quota ({max_audio} B)",
                    code="storage.quota_exceeded",
                    fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                )
            os.replace(staged_out, out_path)
            if lease is not None and capped:
                lease.renew(
                    planned_total_bytes=sum(safe_dir_bytes(p) for p in lease._tracked_paths)
                    if lease._tracked_paths
                    else out_path.stat().st_size
                )
            return out_path
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def audio_duration(audio_path: Path) -> float:
    """Duration in seconds via ffprobe."""
    ffprobe = require_binary("ffprobe")
    result = subprocess.run(
        [
            str(ffprobe), "-v", "quiet", "-protocol_whitelist", "file,pipe",
            "-print_format", "json", "-show_format", str(audio_path.resolve()),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        raise TranscriptionError(
            f"ffprobe failed: {result.stderr[-500:]}",
            code="transcribe.probe_failed",
            fix="the audio stream may be corrupt — re-acquire the source; "
            "`watch-skill doctor` verifies ffmpeg/ffprobe",
        )
    fmt = json.loads(result.stdout or "{}").get("format", {})
    return float(fmt.get("duration") or 0.0)


def plan_chunks(
    total_seconds: float,
    total_bytes: int,
    max_bytes: int = MAX_UPLOAD_BYTES,
    overlap: float = CHUNK_OVERLAP_SECONDS,
) -> list[tuple[float, float]]:
    """Split into (offset, duration) chunks under ``max_bytes``, overlapping.

    Constant-bitrate audio scales linearly with time, so an even time split
    yields even sizes. Consecutive chunks share ``overlap`` seconds so words
    straddling a boundary appear in both; the merge step deduplicates them.
    """
    if total_bytes <= max_bytes or total_seconds <= 0:
        return [(0.0, total_seconds)]
    n = math.ceil(total_bytes / max_bytes)
    base = total_seconds / n
    plan: list[tuple[float, float]] = []
    for i in range(n):
        offset = max(0.0, i * base - (overlap if i > 0 else 0.0))
        end = total_seconds if i == n - 1 else (i + 1) * base
        plan.append((round(offset, 3), round(end - offset, 3)))
    return plan


def split_audio(
    full_audio: Path, work_dir: Path, plan: list[tuple[float, float]]
) -> list[tuple[Path, float]]:
    """Slice per-plan chunk files with stream copy; returns (path, offset) pairs."""
    ffmpeg = require_binary("ffmpeg")
    work_dir.mkdir(parents=True, exist_ok=True)
    from watch_skill.config import get_settings  # noqa: PLC0415
    from watch_skill.health.storage import (  # noqa: PLC0415
        active_storage_lease,
        rollback_new_children,
        run_subprocess_with_storage_budget,
        safe_dir_bytes,
    )

    lease = active_storage_lease()
    capped = get_settings().data_max_bytes > 0 or get_settings().min_free_bytes > 0
    before_names = {p.name for p in work_dir.iterdir()} if work_dir.is_dir() else set()
    chunks: list[tuple[Path, float]] = []
    for index, (offset, duration) in enumerate(plan):
        out_path = work_dir / f"chunk_{index:03d}.mp3"
        stage_dir = work_dir / f".chunk_stage_{uuid.uuid4().hex[:8]}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged = stage_dir / out_path.name
        try:
            max_chunk: int | None = None
            if lease is not None and capped:
                rem = lease.remaining_budget()
                if rem is not None:
                    cur_t = sum(safe_dir_bytes(p) for p in lease._tracked_paths) if lease._tracked_paths else 0
                    max_chunk = max(0, (rem + lease.reserved_bytes) - cur_t)
                    if max_chunk <= 0:
                        raise WatchSkillError(
                            "remaining storage quota is exhausted before audio chunk split",
                            code="storage.quota_exceeded",
                            fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                        )
            fs_args = ["-fs", str(int(max_chunk))] if max_chunk is not None else []
            cmd = [
                str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
                "-protocol_whitelist", "file,pipe",
                "-ss", f"{offset:.3f}", "-i", str(full_audio.resolve()),
                "-t", f"{duration:.3f}", "-c", "copy", *fs_args, str(staged.resolve()),
            ]
            result = run_subprocess_with_storage_budget(
                cmd,
                tracked_dir=stage_dir,
                timeout=600.0,
                max_bytes=max_chunk,
                lease=None,
            )
            if result.returncode != 0 or not staged.is_file() or staged.stat().st_size == 0:
                rollback_new_children(work_dir, before_names)
                raise TranscriptionError(
                    f"failed to split audio chunk {index + 1}",
                    code="transcribe.chunk_split_failed",
                    fix="usually disk space — `watch-skill doctor` checks it; "
                    "details.stderr has the ffmpeg log",
                    details={"stderr": result.stderr[-500:]},
                )
            os.replace(staged, out_path)
            if lease is not None and capped:
                lease.renew(
                    planned_total_bytes=sum(safe_dir_bytes(p) for p in lease._tracked_paths)
                    if lease._tracked_paths
                    else safe_dir_bytes(work_dir)
                )
            chunks.append((out_path, offset))
        except WatchSkillError:
            rollback_new_children(work_dir, before_names)
            raise
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
    return chunks

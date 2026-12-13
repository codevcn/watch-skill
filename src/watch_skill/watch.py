"""The core watch pipeline: acquire -> perceive -> transcribe.

This is the engine's front door for one-shot analysis. Indexing (Milestone 2)
builds on the same WatchResult.
"""
from __future__ import annotations

import math
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from watch_skill.acquire import AcquireResult, acquire, fetch_captions_only
from watch_skill.acquire.sources import classify_source, is_url_kind
from watch_skill.errors import PerceptionError
from watch_skill.perceive import PerceptionResult, perceive, probe
from watch_skill.perceive.cues import discover_cues
from watch_skill.perceive.types import VideoMetadata
from watch_skill.transcribe import Transcript, get_transcript


@dataclass
class WatchResult:
    """Everything one watch pass produced."""

    acquisition: AcquireResult
    metadata: VideoMetadata
    perception: PerceptionResult | None
    transcript: Transcript
    work_dir: Path
    start_seconds: float | None = None
    end_seconds: float | None = None
    video_id: str | None = None

    @property
    def focused(self) -> bool:
        return self.start_seconds is not None or self.end_seconds is not None


def _validate_budget(max_frames: int | None) -> None:
    """A frame budget below 1 is not a budget.

    Zero and negatives used to fall through to the sampler, which clamped
    them to a single frame and reported a normal-looking selection — so a
    typo produced a confident report built from one frame.
    """
    if max_frames is not None and max_frames < 1:
        raise PerceptionError(
            f"max_frames must be at least 1 (got {max_frames})",
            code="perceive.bad_budget",
            fix="drop max_frames to use the automatic budget, or pass a "
            "positive count; --detail transcript skips frames entirely",
        )


def _validate_window(
    start: float | None, end: float | None, duration: float
) -> None:
    if start is not None and start < 0:
        raise PerceptionError(
            "start must be non-negative", code="perceive.bad_window",
            fix="pass start as SS, MM:SS, or HH:MM:SS from the video's own timeline",
        )
    if start is not None and end is not None and end <= start:
        raise PerceptionError(
            "end must be greater than start", code="perceive.bad_window",
            fix="swap the values or drop end to sample from start to the video's end",
        )
    if duration > 0 and start is not None and start >= duration:
        raise PerceptionError(
            f"start {start:.1f}s is past the end of the video ({duration:.1f}s)",
            code="perceive.bad_window",
            fix=f"use a start below {duration:.0f}s, or drop the window to watch the whole video",
        )
    if duration > 0 and end is not None and end > duration + 0.05:
        raise PerceptionError(
            f"end {end:.1f}s exceeds the video duration ({duration:.1f}s)",
            code="perceive.bad_window",
            fix=f"use an end at most {duration:.1f}s, or drop end to watch to the end",
        )


def watch(
    source: str,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    max_frames: int | None = None,
    frame_width: int | None = None,
    cue_timestamps: list[float] | None = None,
    transcript_only: bool = False,
    run_ocr: bool | None = None,
    allow_local_whisper: bool | None = None,
    allow_cloud_stt: bool | None = None,
    whisper_model: str | None = None,
    word_timestamps: bool = False,
    diarize: bool | None = None,
    duration_cap: float | None = None,
    out_dir: Path | None = None,
    use_cache: bool = True,
    on_progress: Callable[[str, float], None] | None = None,
    cancel_event: threading.Event | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> WatchResult:
    """Analyze any video source; returns frames + transcript + metadata.

    ``transcript_only`` skips media download entirely when captions exist
    (reference-proven fast path). ``cue_timestamps`` pins frames at given
    absolute times. ``duration_cap`` bounds live-stream capture.
    """
    # Cheap argument checks first: a bad budget should not cost a download.
    _validate_budget(max_frames)
    for label, val in (("start", start_seconds), ("end", end_seconds)):
        if val is not None and not math.isfinite(float(val)):
            raise PerceptionError(
                f"invalid {label} timestamp {val!r}",
                code="perceive.invalid_timestamp",
                fix=f"pass a finite {label} timestamp in seconds",
            )
    if (cancel_event is not None and cancel_event.is_set()) or (
        is_cancelled is not None and is_cancelled()
    ):
        raise PerceptionError(
            "watch cancelled before acquisition",
            code="perceive.cancelled",
            fix="retry watch_video if cancellation was unintentional",
        )

    if out_dir:
        work_dir = Path(out_dir).resolve()
    else:
        from watch_skill.config import get_settings as _get_settings  # noqa: PLC0415
        from watch_skill.errors import WatchSkillError  # noqa: PLC0415
        from watch_skill.health.storage import validate_managed_path  # noqa: PLC0415

        _data_root = _get_settings().data_dir
        _tmp_root = _data_root / "tmp"
        _ok, _reason = validate_managed_path(_data_root, _tmp_root)
        if not _ok:
            raise WatchSkillError(
                _reason,
                code="storage.quota_exceeded",
                fix="configure WATCHSKILL_DATA_DIR to a non-symlink/non-junction directory",
            )
        _tmp_root.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="watch-skill-", dir=_tmp_root)).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    def progress(phase: str, fraction: float) -> None:
        if on_progress is not None:
            on_progress(phase, fraction)

    progress("acquiring source", 0.05)
    kind = classify_source(source)
    acq: AcquireResult
    if transcript_only and not cue_timestamps and is_url_kind(kind):
        acq = fetch_captions_only(source)
        if acq.subtitle_path is None:
            # no captions -> whisper needs audio after all
            acq = acquire(source, audio_only=True, duration_cap=duration_cap, use_cache=use_cache)
    else:
        acq = acquire(source, duration_cap=duration_cap, use_cache=use_cache)

    if acq.video_path is not None:
        metadata = probe(acq.video_path)
    else:
        metadata = VideoMetadata(
            duration_seconds=float(acq.info.get("duration") or 0),
            width=None, height=None, fps=None, codec=None, has_audio=False,
        )
    _validate_window(start_seconds, end_seconds, metadata.duration_seconds)

    # A recording made by `watch-skill capture --script` carries the moments
    # its interactions happened at, and those are the frames it exists to
    # show -- also the frames near-duplicate selection is likeliest to drop,
    # a page where three numbers change hashing within the threshold of the
    # page before it. Reading them here rather than in a surface is what gives
    # every ingestion path the same behaviour: the CLI, MCP, REST, the job
    # queue and the batch runner all arrive through this function. An explicit
    # `cue_timestamps` is the caller naming the moments that matter, and wins.
    explicit_cues = cue_timestamps is not None
    if cue_timestamps is None and acq.video_path is not None:
        cue_timestamps = discover_cues(acq.video_path, metadata.duration_seconds)

    progress("extracting frames (scenes, dedup, OCR)", 0.35)
    from watch_skill.config import get_settings  # noqa: PLC0415
    from watch_skill.health.storage import (  # noqa: PLC0415
        reserve_storage,
        safe_dir_bytes,
        storage_lease_scope,
    )

    settings = get_settings()
    data_root = settings.data_dir.resolve()
    work_inside_data = work_dir.is_relative_to(data_root)
    frame_est_cnt = max(1, min(int(max_frames or settings.frame_cap), int(settings.frame_cap)))
    frame_est_bytes = 0 if transcript_only else frame_est_cnt * 32768
    audio_est_bytes = int(min(max(0.0, metadata.duration_seconds), 3600.0) * 16000) if metadata.has_audio else 0
    est_watch_bytes = max(1024, frame_est_bytes + audio_est_bytes)

    def _reconcile_watch_quota(reserve_future_bytes: int = 0) -> None:
        used_work = safe_dir_bytes(work_dir)
        if work_inside_data:
            watch_lease.renew(planned_total_bytes=used_work + reserve_future_bytes)
        else:
            watch_lease.renew(
                estimated_bytes=used_work + reserve_future_bytes,
                tracked_override=False,
            )

    with (
        reserve_storage(
            estimated_bytes=est_watch_bytes,
            purpose="watch",
            protected_refs=[source, work_dir.name],
            tracked_paths=[work_dir],
        ) as watch_lease,
        storage_lease_scope(watch_lease),
    ):
        try:
            perception: PerceptionResult | None = None
            if not transcript_only and acq.video_path is not None:
                perception = perceive(
                    acq.video_path,
                    work_dir / "frames",
                    source_label=source,
                    start_seconds=start_seconds,
                    end_seconds=end_seconds,
                    max_frames=max_frames,
                    frame_width=frame_width,
                    cue_timestamps=cue_timestamps,
                    strict_cues=explicit_cues,
                    run_ocr=run_ocr,
                    ocr_lang=acq.info.get("language"),  # auto: Arabic video -> Arabic OCR
                    metadata=metadata,
                    cancel_event=cancel_event,
                    is_cancelled=is_cancelled,
                )

            if (cancel_event is not None and cancel_event.is_set()) or (
                is_cancelled is not None and is_cancelled()
            ):
                raise PerceptionError(
                    "watch cancelled before transcription",
                    code="perceive.cancelled",
                    fix="retry watch_video if cancellation was unintentional",
                )
            # Always reconcile actual perception writes (including silent videos with audio_est_bytes == 0).
            _reconcile_watch_quota(audio_est_bytes)
            progress("transcribing (captions -> local whisper)", 0.7)
            transcript = get_transcript(
                acq.video_path,
                work_dir,
                subtitle_path=acq.subtitle_path,
                has_audio=metadata.has_audio,
                allow_local=allow_local_whisper,
                allow_cloud=allow_cloud_stt,
                whisper_model=whisper_model,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                word_timestamps=word_timestamps,
            )
            if start_seconds is not None or end_seconds is not None:
                transcript = transcript.filter_range(start_seconds, end_seconds)

            _reconcile_watch_quota(0)
            do_diarize = settings.diarization_enabled if diarize is None else diarize
            if do_diarize and transcript and acq.video_path is not None:
                from watch_skill.transcribe.diarize import diarize_transcript

                transcript = diarize_transcript(transcript, acq.video_path, work_dir)
                _reconcile_watch_quota(0)
        except BaseException:
            if out_dir is None:
                import shutil  # noqa: PLC0415

                shutil.rmtree(work_dir, ignore_errors=True)
            raise

    return WatchResult(
        acquisition=acq,
        metadata=metadata,
        perception=perception,
        transcript=transcript,
        work_dir=work_dir,
        start_seconds=start_seconds,
        end_seconds=end_seconds,
    )


def watch_and_index(
    source: str,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    max_frames: int | None = None,
    frame_width: int | None = None,
    cue_timestamps: list[float] | None = None,
    transcript_only: bool = False,
    run_ocr: bool | None = None,
    allow_local_whisper: bool | None = None,
    allow_cloud_stt: bool | None = None,
    whisper_model: str | None = None,
    word_timestamps: bool = False,
    diarize: bool | None = None,
    duration_cap: float | None = None,
    out_dir: Path | None = None,
    use_cache: bool = True,
    on_progress: Callable[[str, float], None] | None = None,
    cancel_event: threading.Event | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    *,
    index: bool = True,
    describe_scenes: bool = True,
    before_index: Callable[[], None] | None = None,
) -> WatchResult:
    """Canonical four-surface entrypoint: acquire -> perceive -> transcribe -> index.

    Populates ``result.video_id`` when ``index=True`` while keeping :func:`watch`
    available as the low-level single-shot primitive.
    """
    from watch_skill.acquire import cache  # noqa: PLC0415
    from watch_skill.health.storage import artifact_read_lease  # noqa: PLC0415

    # Hold one continuous lifecycle protection lease across acquisition -> perception -> index_commit
    # so concurrent `clean` cannot evict cache/work_dir artifacts during the watch->index handoff.
    lifecycle_refs = [source, cache.cache_key(source)]
    if out_dir is not None:
        lifecycle_refs.append(Path(out_dir).resolve().name)

    with artifact_read_lease(lifecycle_refs, purpose="watch_and_index", lease_kind="write_pipeline"):
        result = watch(
            source,
            start_seconds=start_seconds,
            end_seconds=end_seconds,
            max_frames=max_frames,
            frame_width=frame_width,
            cue_timestamps=cue_timestamps,
            transcript_only=transcript_only,
            run_ocr=run_ocr,
            allow_local_whisper=allow_local_whisper,
            allow_cloud_stt=allow_cloud_stt,
            whisper_model=whisper_model,
            word_timestamps=word_timestamps,
            diarize=diarize,
            duration_cap=duration_cap,
            out_dir=out_dir,
            use_cache=use_cache,
            on_progress=on_progress,
            cancel_event=cancel_event,
            is_cancelled=is_cancelled,
        )
        if index:
            wd = getattr(result, "work_dir", None)
            work_ref = wd.name if wd else ""
            idx_refs = [r for r in (*lifecycle_refs, work_ref) if r]
            with artifact_read_lease(idx_refs, purpose="watch_and_index_commit", lease_kind="write_pipeline"):
                if before_index is not None:
                    before_index()
                elif on_progress is not None:
                    on_progress("indexing (search + embeddings + scene descriptions)", 0.9)
                import watch_skill.index as idx_mod
                import watch_skill.index.store as store_mod

                store_fn = store_mod.index_watch_result
                idx_fn = idx_mod.index_watch_result
                index_fn = (
                    store_fn
                    if getattr(store_fn, "__module__", "") != "watch_skill.index.store"
                    else idx_fn
                )
                vid = index_fn(result) if describe_scenes else index_fn(result, describe_scenes=False)
                result.video_id = vid
        return result

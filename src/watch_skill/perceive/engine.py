"""The perception engine: scene-aware, budgeted, deduped frame selection.

Uses adaptive hybrid extraction (clustered single-pass decode + bounded sparse
seeks), decoded-PTS frame alignment, temporal-windowed + tile-aware dedup so
returning scenes and small on-screen text edits survive, and pixel-reused OCR
with explicit partial/failed coverage tracking.
"""
from __future__ import annotations

import hashlib
import math
import shutil
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from watch_skill.config import get_settings
from watch_skill.errors import PerceptionError
from watch_skill.perceive import budget as budget_mod
from watch_skill.perceive import media, ocr, scenes
from watch_skill.perceive.types import Frame, OcrBlock, PerceptionResult, VideoMetadata

_MIN_GAP_SECONDS = 0.5  # minimum gap between automatic samples
_LONG_VIDEO_WARN_SECONDS = 600.0  # matches report.LONG_VIDEO_WARN_SECONDS (10 min)
_DEDUP_TEMPORAL_WINDOW_SECONDS = 10.0
_LONG_SCENE_MID_THRESHOLD_SECONDS = 2.5
_TILE_ROWS = 5
_TILE_COLS = 8
_TILE_MEAN_DIFF_THRESHOLD = 4.0
_TILE_PIXEL_DELTA_THRESHOLD = 18
_TILE_CHANGED_FRAC_THRESHOLD = 0.015


def _scene_candidates(
    scene_spans: list[tuple[float, float]], lo: float, hi: float
) -> list[tuple[float, int, str]]:
    """(timestamp, scene_id, reason) at each in-window scene start + midpoint."""
    out: list[tuple[float, int, str]] = []
    for scene_id, (start, end) in enumerate(scene_spans):
        if end < lo or start > hi:
            continue
        clamped_start = max(start, lo)
        clamped_end = min(end, hi)
        out.append((round(clamped_start, 3), scene_id, "scene-start"))
        midpoint = (clamped_start + clamped_end) / 2
        if (
            clamped_end - clamped_start >= _LONG_SCENE_MID_THRESHOLD_SECONDS
            and midpoint - clamped_start >= _MIN_GAP_SECONDS
        ):
            out.append((round(midpoint, 3), scene_id, "scene-mid"))
    return out


def _select_scene_candidates(
    scene_spans: list[tuple[float, float]],
    lo: float,
    hi: float,
    limit: int,
    min_gap: float,
) -> list[tuple[float, int, str]]:
    """Priority-ordered scene sampling: scene-start anchors first, then longest mids."""
    if limit <= 0:
        return []
    raw = _scene_candidates(scene_spans, lo, hi)
    starts = sorted((item for item in raw if item[2] == "scene-start"), key=lambda x: x[0])
    mids = [item for item in raw if item[2] == "scene-mid"]

    # Wait: keep dense scene coverage when budget allows all candidates, otherwise
    # keep all (or evenly sampled) scene starts first, then mids for longest scenes.
    if len(raw) <= limit:
        return sorted(raw, key=lambda x: x[0])

    if len(starts) >= limit:
        return _even_sample(starts, limit)

    # Order midpoints by descending scene span so long static segments get mid coverage first.
    def span_len(scene_id: int) -> float:
        s, e = scene_spans[scene_id]
        return min(e, hi) - max(s, lo)

    mids_ranked = sorted(mids, key=lambda item: (-span_len(item[1]), item[0]))
    chosen = list(starts)
    taken = [ts for ts, _, _ in chosen]
    for ts, sid, reason in mids_ranked:
        if len(chosen) >= limit:
            break
        if any(abs(ts - t) < min_gap for t in taken):
            continue
        chosen.append((ts, sid, reason))
        taken.append(ts)
    return sorted(chosen, key=lambda x: x[0])


def _uniform_fill(
    existing: list[tuple[float, int, str]],
    target: int,
    lo: float,
    hi: float,
    scene_spans: list[tuple[float, float]],
    *,
    min_gap: float = _MIN_GAP_SECONDS,
) -> list[tuple[float, int, str]]:
    """Top up to ``target`` with evenly spaced timestamps that avoid existing ones."""
    needed = target - len(existing)
    if needed <= 0 or hi <= lo:
        return existing
    taken = sorted(ts for ts, _, _ in existing)
    step = (hi - lo) / (needed + 1)
    added: list[tuple[float, int, str]] = []
    for i in range(1, needed + 1):
        ts = round(lo + i * step, 3)
        if any(abs(ts - t) < min_gap for t in taken):
            continue
        added.append((ts, _scene_for(ts, scene_spans), "uniform"))
        taken.append(ts)
    return sorted([*existing, *added], key=lambda x: x[0])


def _scene_for(timestamp: float, scene_spans: list[tuple[float, float]]) -> int:
    for scene_id, (start, end) in enumerate(scene_spans):
        if start <= timestamp < end:
            return scene_id
    return 0


def _even_sample(items: list, n: int) -> list:
    """n evenly spaced picks, first and last always kept."""
    if n >= len(items):
        return list(items)
    if n <= 1:
        return items[:1]
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


def _has_local_tile_change(cur_gray: np.ndarray, prev_gray: np.ndarray) -> bool:
    """Detect small localized UI/text changes on an 8x5 tile grid despite low global phash distance."""
    if cur_gray.shape != prev_gray.shape or cur_gray.size == 0:
        return True
    diff = np.abs(cur_gray - prev_gray)
    h, w = diff.shape
    row_step = max(1, h // _TILE_ROWS)
    col_step = max(1, w // _TILE_COLS)
    for r0 in range(0, h, row_step):
        r1 = min(h, r0 + row_step)
        for c0 in range(0, w, col_step):
            c1 = min(w, c0 + col_step)
            tile = diff[r0:r1, c0:c1]
            if tile.size == 0:
                continue
            if float(tile.mean()) >= _TILE_MEAN_DIFF_THRESHOLD:
                return True
            changed = float(np.count_nonzero(tile >= _TILE_PIXEL_DELTA_THRESHOLD)) / tile.size
            if changed >= _TILE_CHANGED_FRAC_THRESHOLD:
                return True
    return False


def _dedup_candidates(
    candidates: list[tuple[float, int, str, bool]],
) -> list[tuple[float, int, str, bool]]:
    """Collapse exact-same target timestamps, keeping highest-priority pinned metadata."""
    by_ts: dict[float, tuple[float, int, str, bool]] = {}
    for ts, sid, reason, pinned in sorted(candidates, key=lambda x: (x[0], not x[3])):
        key = round(ts, 6)
        existing = by_ts.get(key)
        if existing is None or (pinned and not existing[3]):
            by_ts[key] = (ts, sid, reason, pinned)
    return [by_ts[k] for k in sorted(by_ts)]


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _extract_and_dedup(
    video_path: Path,
    candidates: list[tuple[float, int, str, bool]],
    out_dir: Path,
    width: int,
    *,
    meta: VideoMetadata,
    cancel_event: threading.Event | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[list[Frame], int, int, int]:
    """Hybrid-extract candidates, verify decoded PTS, and apply temporal+scene+tile dedup.

    Returns ``(kept_frames, deduped_count, extracted_ok_count, failed_count)``.
    """
    unique = _dedup_candidates(candidates)
    if not unique:
        return [], 0, 0, 0

    threshold = get_settings().phash_distance
    extracted_list = media.extract_frames_at(
        video_path,
        [ts for ts, _, _, _ in unique],
        out_dir,
        width=width,
        start_time_seconds=meta.start_time_seconds,
        duration_seconds=meta.duration_seconds,
        cancel_event=cancel_event,
        is_cancelled=is_cancelled,
    )

    if (cancel_event is not None and cancel_event.is_set()) or (
        is_cancelled is not None and is_cancelled()
    ):
        raise PerceptionError(
            "frame extraction cancelled",
            code="perceive.cancelled",
            fix="retry watch_video if cancellation was unintentional",
        )
    if extracted_list and all(
        (not item.ok and "cancelled" in (item.error or "").lower())
        for item in extracted_list
    ):
        raise PerceptionError(
            "frame extraction cancelled",
            code="perceive.cancelled",
            fix="retry watch_video if cancellation was unintentional",
        )

    by_req = {round(item.requested_seconds, 6): item for item in extracted_list}
    kept: list[Frame] = []
    # Each entry: (Frame, luma array) retained only inside the 10s temporal window.
    recent_window: list[tuple[Frame, np.ndarray]] = []
    dropped = 0
    extracted_ok = 0
    failed = 0

    for req_ts, scene_id, reason, is_pinned in unique:
        res = by_req.get(round(req_ts, 6))
        if res is None or not res.ok or res.path is None or not res.path.is_file():
            failed += 1
            continue
        extracted_ok += 1

        actual_ts = round(res.actual_seconds, 6)
        phash = scenes.compute_phash(res.path)
        with Image.open(res.path) as im:
            gray = np.asarray(im.convert("L"), dtype=np.int16)

        recent_window = [
            pair for pair in recent_window
            if (actual_ts - pair[0].timestamp_seconds) <= _DEDUP_TEMPORAL_WINDOW_SECONDS
        ]

        is_scene_anchor = reason == "scene-start" and not any(
            prev.scene_id == scene_id for prev, _ in recent_window
        )

        duplicate = False
        if not is_pinned and not is_scene_anchor:
            for prev_frame, prev_gray in recent_window:
                if prev_frame.scene_id != scene_id:
                    continue
                if scenes.hamming_distance(phash, prev_frame.phash) <= threshold:
                    if not _has_local_tile_change(gray, prev_gray):
                        duplicate = True
                        break

        if duplicate:
            _safe_unlink(res.path)
            dropped += 1
            continue

        final_path = out_dir / f"frame_{len(kept):04d}.jpg"
        if res.path != final_path:
            _safe_unlink(final_path)
            shutil.move(str(res.path), str(final_path))

        frame = Frame(
            index=len(kept),
            timestamp_seconds=actual_ts,
            requested_seconds=round(req_ts, 6),
            path=final_path,
            scene_id=scene_id,
            phash=phash,
            reason=reason,
        )
        kept.append(frame)
        recent_window.append((frame, gray))

    return kept, dropped, extracted_ok, failed


def _pixel_digest(image_path: Path) -> bytes | None:
    try:
        with Image.open(image_path) as im:
            rgb = im.convert("RGB")
            return hashlib.blake2b(rgb.tobytes(), digest_size=16).digest() + f"{rgb.size}".encode("ascii")
    except OSError:
        return None


def _run_ocr(frames: list[Frame], lang: str | None = None) -> dict[str, Any]:
    """Run OCR sequentially with lossless pixel-digest reuse and honest error counts."""
    report: dict[str, Any] = {
        "status": "ok",
        "total_frames": len(frames),
        "processed_frames": 0,
        "reused_frames": 0,
        "failed_frames": 0,
        "skipped_frames": 0,
        "errors": [],
        "frame_outcomes": [],
    }
    if not frames:
        return report

    cache: dict[bytes, list[OcrBlock]] = {}
    engine_broken = False
    for i, frame in enumerate(frames):
        if engine_broken:
            report["skipped_frames"] += 1
            report["frame_outcomes"].append({
                "index": frame.index,
                "timestamp_seconds": frame.timestamp_seconds,
                "outcome": "skipped",
                "reason": "ocr engine unavailable",
            })
            continue
        sig = _pixel_digest(frame.path)
        if sig is not None and sig in cache:
            frame.ocr_blocks = [
                OcrBlock(text=b.text, bbox=b.bbox, confidence=b.confidence)
                for b in cache[sig]
            ]
            report["reused_frames"] += 1
            report["frame_outcomes"].append({
                "index": frame.index,
                "timestamp_seconds": frame.timestamp_seconds,
                "outcome": "reused",
            })
            continue
        try:
            blocks = ocr.ocr_frame(frame.path, lang=lang)
            frame.ocr_blocks = blocks
            report["processed_frames"] += 1
            report["frame_outcomes"].append({
                "index": frame.index,
                "timestamp_seconds": frame.timestamp_seconds,
                "outcome": "processed",
                "blocks": len(blocks),
            })
            if sig is not None:
                cache[sig] = blocks
        except PerceptionError as exc:
            print(f"[watch-skill] OCR unavailable ({exc.code})", file=sys.stderr)
            report["failed_frames"] += 1
            if len(report["errors"]) < 3:
                report["errors"].append(f"frame {i}: {exc.code}")
            report["frame_outcomes"].append({
                "index": frame.index,
                "timestamp_seconds": frame.timestamp_seconds,
                "outcome": "failed",
                "error": exc.code,
            })
            engine_broken = True
        except Exception as exc:  # noqa: BLE001 — one bad frame must not kill the pass
            print(f"[watch-skill] OCR failed on frame {i}: {exc}", file=sys.stderr)
            report["failed_frames"] += 1
            if len(report["errors"]) < 3:
                report["errors"].append(f"frame {i}: {exc}")
            report["frame_outcomes"].append({
                "index": frame.index,
                "timestamp_seconds": frame.timestamp_seconds,
                "outcome": "failed",
                "error": str(exc),
            })

    if (report["processed_frames"] + report["reused_frames"]) == 0:
        report["status"] = "failed"
    elif report["failed_frames"] > 0 or report["skipped_frames"] > 0:
        report["status"] = "partial"
    return report


def _build_coverage(
    *,
    lo: float,
    hi: float,
    meta: VideoMetadata,
    frames: list[Frame],
    candidate_timestamps: list[float],
    candidate_count: int,
    extracted_ok: int,
    dropped: int,
    failed_extract: int,
    cap: int,
    engine: str,
    focused: bool,
    ocr_report: dict[str, Any],
    full_decode_verified: bool = False,
) -> dict[str, Any]:
    win_span = max(0.0, hi - lo)
    clamped_ts = sorted(min(hi, max(lo, f.timestamp_seconds)) for f in frames)
    if clamped_ts and win_span > 0.0:
        points = [lo, *clamped_ts, hi]
        max_gap = max(points[i + 1] - points[i] for i in range(len(points) - 1))
    else:
        max_gap = win_span

    cand_clamped = sorted(min(hi, max(lo, t)) for t in candidate_timestamps)
    if cand_clamped and win_span > 0.0:
        cand_points = [lo, *cand_clamped, hi]
        candidate_max_gap = max(
            cand_points[i + 1] - cand_points[i] for i in range(len(cand_points) - 1)
        )
    else:
        candidate_max_gap = win_span

    effective_fps = round(len(frames) / win_span, 4) if win_span > 0 else 0.0
    candidate_fps = candidate_count / win_span if win_span > 0 else 0.0

    warnings: list[str] = []
    if failed_extract > 0:
        warnings.append(f"{failed_extract} candidate frame(s) failed extraction")
    if ocr_report["status"] in {"partial", "failed"}:
        msg = f"OCR {ocr_report['status']}: {ocr_report['failed_frames']} frame(s) failed"
        if ocr_report.get("skipped_frames", 0) > 0:
            msg += f", {ocr_report['skipped_frames']} skipped"
        warnings.append(msg)

    is_sparse = win_span > 0 and (
        len(frames) == 0
        or candidate_max_gap > 15.0
        or (focused and candidate_max_gap > 10.0)
        or (win_span >= 20.0 and candidate_fps < 0.08)
        or (dropped == 0 and max_gap > 15.0)
    )
    if is_sparse:
        gap_shown = max(max_gap, candidate_max_gap)
        warnings.append(
            f"sparse sampling (max gap {gap_shown:.1f}s across {win_span:.0f}s window)"
        )
    elif max_gap > 15.0 and len(frames) > 0:
        warnings.append(
            f"kept-frame boundary/interval gap reaches {max_gap:.1f}s after static deduplication"
        )

    if len(frames) == 0:
        status = "failed" if failed_extract > 0 else "sparse"
    elif failed_extract > 0 or ocr_report["status"] in {"partial", "failed"}:
        status = "partial"
    elif is_sparse:
        status = "sparse"
    else:
        status = "ok"

    # Sampling is only exhaustive when a full-decode enumeration proves every
    # decoded frame in the requested window was observed without cap truncation.
    is_exhaustive = bool(
        full_decode_verified
        and win_span > 0
        and len(frames) > 0
        and failed_extract == 0
    )

    return {
        "status": status,
        "window_start_seconds": round(lo, 3),
        "window_end_seconds": round(hi, 3),
        "duration_seconds": round(meta.duration_seconds, 3),
        "candidate_count": candidate_count,
        "extracted_count": extracted_ok,
        "kept_count": len(frames),
        "deduped_count": dropped,
        "failed_count": failed_extract,
        "effective_fps": effective_fps,
        "max_gap_seconds": round(max_gap, 3),
        "candidate_max_gap_seconds": round(candidate_max_gap, 3),
        "sampling_mode": engine,
        "exhaustive": is_exhaustive,
        "ocr": ocr_report,
        "warnings": warnings,
    }


def _validate_numeric_timestamps(
    raw_values: list[float] | None,
    *,
    lo: float,
    hi: float,
    enforce_window: bool,
    label: str,
) -> list[float]:
    if not raw_values:
        return []
    out: list[float] = []
    for raw in raw_values:
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise PerceptionError(
                f"invalid {label} timestamp {raw!r}",
                code="perceive.invalid_timestamp",
                fix=f"pass finite timestamps within [{lo:.3f}, {hi:.3f}] seconds",
            ) from exc
        if not math.isfinite(val) or val < 0.0:
            raise PerceptionError(
                f"invalid {label} timestamp {raw!r}",
                code="perceive.invalid_timestamp",
                fix=f"pass finite non-negative timestamps within [{lo:.3f}, {hi:.3f}] seconds",
            )
        if enforce_window:
            if val < (lo - 1e-6) or val > (hi + 1e-6):
                raise PerceptionError(
                    f"{label} timestamp {val:.3f}s is outside window [{lo:.3f}, {hi:.3f}]",
                    code="perceive.invalid_timestamp",
                    fix=f"pass timestamps within [{lo:.3f}, {hi:.3f}] seconds",
                )
            out.append(round(min(hi, max(lo, val)), 6))
        elif lo <= val <= hi:
            out.append(round(val, 6))
    return out


def perceive(
    video_path: Path,
    out_dir: Path,
    source_label: str | None = None,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    max_frames: int | None = None,
    frame_width: int | None = None,
    cue_timestamps: list[float] | None = None,
    run_ocr: bool | None = None,
    ocr_lang: str | None = None,
    metadata: VideoMetadata | None = None,
    *,
    strict_cues: bool = False,
    explicit_timestamps: list[float] | None = None,
    cancel_event: threading.Event | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> PerceptionResult:
    """Run the full perception pass over ``video_path``.

    Focused mode engages when ``start_seconds``/``end_seconds`` are given.
    Caller-supplied explicit timestamps (``explicit_timestamps`` or ``cue_timestamps``
    with ``strict_cues=True``) are never silently dropped: non-finite or out-of-window
    timestamps raise ``perceive.invalid_timestamp``, exceeding ``max_frames`` raises
    ``perceive.budget_exceeded``, and kept explicit frames bypass ``max_fps`` and dedup.
    """
    settings = get_settings()
    width = frame_width if frame_width is not None else settings.frame_width
    cap = max_frames if max_frames is not None else settings.frame_cap
    do_ocr = run_ocr if run_ocr is not None else settings.ocr_enabled

    if start_seconds is not None and not math.isfinite(float(start_seconds)):
        raise PerceptionError(
            f"invalid start timestamp {start_seconds!r}",
            code="perceive.invalid_timestamp",
            fix="pass a finite start timestamp in seconds",
        )
    if end_seconds is not None and not math.isfinite(float(end_seconds)):
        raise PerceptionError(
            f"invalid end timestamp {end_seconds!r}",
            code="perceive.invalid_timestamp",
            fix="pass a finite end timestamp in seconds",
        )

    meta = metadata if metadata is not None else media.probe(video_path)
    lo = float(start_seconds) if start_seconds is not None else 0.0
    hi_raw = float(end_seconds) if end_seconds is not None else meta.duration_seconds
    focused = start_seconds is not None or end_seconds is not None
    if lo < 0.0:
        raise PerceptionError(
            f"empty time window: start={lo} end={hi_raw}",
            code="perceive.bad_window",
            fix="start must be non-negative and less than end",
        )
    if meta.duration_seconds > 0.0:
        if start_seconds is not None and lo >= meta.duration_seconds + 1e-6:
            raise PerceptionError(
                f"start {lo:.3f}s exceeds video duration ({meta.duration_seconds:.3f}s)",
                code="perceive.bad_window",
                fix=f"pass start below {meta.duration_seconds:.3f}s",
            )
        if end_seconds is not None and hi_raw > meta.duration_seconds + 0.05:
            raise PerceptionError(
                f"end {hi_raw:.3f}s exceeds video duration ({meta.duration_seconds:.3f}s)",
                code="perceive.bad_window",
                fix=f"pass end at most {meta.duration_seconds:.3f}s",
            )
    hi = min(hi_raw, meta.duration_seconds) if meta.duration_seconds > 0.0 else hi_raw
    if hi <= lo:
        raise PerceptionError(
            f"empty time window: start={lo} end={hi}",
            code="perceive.bad_window",
            fix="end must be greater than start and within the video duration",
        )

    strict_raw = explicit_timestamps if explicit_timestamps is not None else (cue_timestamps if strict_cues else None)
    sidecar_raw = cue_timestamps if (explicit_timestamps is not None or not strict_cues) else None

    strict_validated = _validate_numeric_timestamps(
        strict_raw, lo=lo, hi=hi, enforce_window=True, label="explicit"
    )
    strict_list = sorted(set(strict_validated))
    if len(strict_list) > cap:
        raise PerceptionError(
            f"requested {len(strict_list)} explicit timestamps, exceeding max_frames={cap}",
            code="perceive.budget_exceeded",
            fix=f"raise budget/max_frames to at least {len(strict_list)} or narrow --start/--end",
        )

    pick = budget_mod.focused_budget if focused else budget_mod.full_budget
    _, auto_target = pick(hi - lo, max_frames=cap)
    target = max(auto_target, len(strict_list))

    # Optional sidecar cues share remaining headroom after strict explicit timestamps.
    sidecar_headroom = max(0, cap - len(strict_list))
    sidecar_validated = _validate_numeric_timestamps(
        sidecar_raw, lo=lo, hi=hi, enforce_window=False, label="cue"
    )
    strict_set = set(strict_list)
    sidecar_cues = sorted({t for t in sidecar_validated if t not in strict_set})
    sidecar_cues = _even_sample(sidecar_cues, sidecar_headroom)

    scene_spans = detect_or_empty(
        video_path,
        start_seconds if focused else None,
        end_seconds if focused else None,
    )
    min_gap = max(_MIN_GAP_SECONDS, 1.0 / max(0.2, float(settings.max_fps)))
    detail_target = max(0, target - len(strict_list) - len(sidecar_cues))
    candidates = _select_scene_candidates(scene_spans, lo, hi, detail_target, min_gap)
    engine = "scene" if len(scene_spans) >= 2 else "uniform"
    candidates = _uniform_fill(candidates, detail_target, lo, hi, scene_spans, min_gap=min_gap)
    if candidates and any(r == "uniform" for _, _, r in candidates) and engine == "scene":
        engine = "mixed"

    tagged: list[tuple[float, int, str, bool]] = [
        (ts, sid, reason, False) for ts, sid, reason in candidates
    ]
    for ts in strict_list:
        tagged.append((ts, _scene_for(ts, scene_spans), "cue", True))
    for ts in sidecar_cues:
        tagged.append((ts, _scene_for(ts, scene_spans), "cue", True))

    # Drop automatic samples landing almost directly on a pinned frame so we don't extract duplicates.
    pinned_ts = {ts for ts, _, _, pinned in tagged if pinned}
    filtered: list[tuple[float, int, str, bool]] = [
        item for item in tagged
        if item[3] or not any(abs(item[0] - p) < 0.15 for p in pinned_ts)
    ]

    deduped_cand_list = _dedup_candidates(filtered)
    out_dir.mkdir(parents=True, exist_ok=True)
    before_frames = {p.name for p in out_dir.iterdir()} if out_dir.is_dir() else set()
    frames, dropped, extracted_ok, failed_extract = _extract_and_dedup(
        video_path,
        deduped_cand_list,
        out_dir,
        width,
        meta=meta,
        cancel_event=cancel_event,
        is_cancelled=is_cancelled,
    )
    from watch_skill.errors import WatchSkillError  # noqa: PLC0415
    from watch_skill.health.storage import (  # noqa: PLC0415
        active_storage_lease,
        rollback_new_children,
        safe_dir_bytes,
    )

    if (cur_lease := active_storage_lease()) is not None:
        try:
            cur_lease.renew(
                planned_total_bytes=safe_dir_bytes(
                    out_dir.parent if out_dir.name == "frames" else out_dir
                )
            )
        except WatchSkillError:
            rollback_new_children(out_dir, before_frames)
            raise

    if do_ocr and frames:
        if (cancel_event is not None and cancel_event.is_set()) or (
            is_cancelled is not None and is_cancelled()
        ):
            raise PerceptionError(
                "perception cancelled before OCR",
                code="perceive.cancelled",
                fix="retry watch_video if cancellation was unintentional",
            )
        ocr_report = _run_ocr(frames, lang=ocr_lang)
    else:
        ocr_report = {
            "status": "disabled" if not do_ocr else "ok",
            "total_frames": len(frames),
            "processed_frames": 0,
            "reused_frames": 0,
            "failed_frames": 0,
            "skipped_frames": len(frames) if not do_ocr else 0,
            "errors": [],
            "frame_outcomes": [
                {
                    "index": f.index,
                    "timestamp_seconds": f.timestamp_seconds,
                    "outcome": "skipped",
                    "reason": "ocr disabled",
                }
                for f in frames
            ] if not do_ocr else [],
        }

    coverage = _build_coverage(
        lo=lo,
        hi=hi,
        meta=meta,
        frames=frames,
        candidate_timestamps=[ts for ts, _, _, _ in deduped_cand_list],
        candidate_count=len(deduped_cand_list),
        extracted_ok=extracted_ok,
        dropped=dropped,
        failed_extract=failed_extract,
        cap=cap,
        engine=engine,
        focused=focused,
        ocr_report=ocr_report,
    )

    return PerceptionResult(
        source=source_label or str(video_path),
        metadata=meta,
        frames=frames,
        scene_count=len(scene_spans),
        candidate_count=len(deduped_cand_list),
        deduped_count=dropped,
        engine=engine,
        focused=focused,
        start_seconds=start_seconds,
        end_seconds=end_seconds,
        coverage=coverage,
        ocr_report=ocr_report,
    )


def detect_or_empty(
    video_path: Path,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
) -> list[tuple[float, float]]:
    """Scene detection that degrades to uniform sampling instead of failing."""
    try:
        return scenes.detect_scenes(video_path, start_seconds, end_seconds)
    except PerceptionError as exc:
        print(f"[watch-skill] scene detection unavailable ({exc.code}) — uniform sampling", file=sys.stderr)
        return []

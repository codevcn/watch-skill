"""Tests for core indexed inspection, timeline pagination, summary, and comparison."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from watch_skill.acquire import AcquireResult
from watch_skill.acquire.sources import SourceKind
from watch_skill.config import get_settings
from watch_skill.errors import IndexError_, StaleContentError
from watch_skill.index import (
    compare_videos,
    get_timeline,
    get_video_info,
    index_watch_result,
    summarize_video,
)
from watch_skill.index.db import MIGRATIONS
from watch_skill.perceive.types import Frame, OcrBlock, PerceptionResult, VideoMetadata
from watch_skill.transcribe.types import Segment, Transcript
from watch_skill.watch import WatchResult


def _seed_video(
    tmp_path: Path,
    name: str,
    *,
    duration: float = 18.0,
    fps: float | None = 30.0,
    codec: str | None = "h264",
    segments: list[Segment] | None = None,
    ocr_by_idx: dict[int, list[OcrBlock]] | None = None,
    timestamps: list[float] | None = None,
) -> tuple[str, Path]:
    src = tmp_path / name
    src.write_bytes(f"media:{name}:{duration}".encode())
    stamps = timestamps if timestamps is not None else [1.0, 5.0, 12.0]
    frames: list[Frame] = []
    for idx, ts in enumerate(stamps):
        img = tmp_path / f"{name}_f{idx}.jpg"
        img.write_bytes(b"\xff\xd8\xff\xe0" + f"{name}-{idx}".encode())
        frames.append(
            Frame(
                index=idx,
                timestamp_seconds=ts,
                path=img,
                scene_id=idx,
                phash=f"{idx:016x}",
                reason="scene-start" if idx == 0 else "scene-mid",
                ocr_blocks=(ocr_by_idx or {}).get(idx, []),
            )
        )
    meta = VideoMetadata(
        duration_seconds=duration,
        width=1280,
        height=720,
        fps=fps,
        codec=codec,
        has_audio=bool(segments),
        size_bytes=src.stat().st_size,
    )
    perception = PerceptionResult(
        source=str(src),
        metadata=meta,
        frames=frames,
        scene_count=len(frames),
        candidate_count=len(frames) + 2,
        deduped_count=2,
        engine="scene",
    )
    transcript = Transcript(
        segments=segments or [],
        source="captions" if segments else "none",
    )
    from watch_skill.identity import digest_file, local_fingerprint, make_revision

    revision = make_revision(
        content_digest=digest_file(src),
        fingerprint=local_fingerprint(src),
    )
    res = WatchResult(
        acquisition=AcquireResult(
            source=str(src),
            kind=SourceKind.LOCAL_FILE,
            video_path=src,
            acquirer="local",
            info={"title": f"Title {name}", "uploader": "Tester"},
            revision=revision,
        ),
        metadata=meta,
        perception=perception,
        transcript=transcript,
        work_dir=tmp_path,
    )
    vid = index_watch_result(res, describe_scenes=False)
    return vid, src


def test_get_video_info_returns_full_metadata_without_reanalysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid, src = _seed_video(
        tmp_path,
        "alpha.mp4",
        duration=20.0,
        fps=29.97,
        codec="h264",
        segments=[Segment(1.0, 4.0, "Welcome to Watch Skill v2 engine")],
        ocr_by_idx={0: [OcrBlock("INSTALL FAST", (0, 0, 100, 30), 0.96)]},
    )

    def _boom(*_a, **_kw):
        raise AssertionError("get_video_info must never re-run watch or acquire")

    monkeypatch.setattr("watch_skill.watch.watch", _boom)

    info = get_video_info(vid)
    assert info["video_id"] == vid
    assert info["duration_seconds"] == 20.0
    assert info["resolution"] == {"width": 1280, "height": 720}
    assert info["fps"] == pytest.approx(29.97)
    assert info["codec"] == "h264"
    assert info["transcript"]["available"] is True
    assert info["transcript"]["segment_count"] == 1
    assert info["ocr"]["available"] is True
    assert info["ocr"]["block_count"] == 1
    assert info["frames"]["count"] == 3
    assert info["frames"]["files_present"] == 3
    assert info["freshness"]["state"] == "fresh"
    assert info["storage"]["frames_bytes"] > 0
    assert info["revision"]["content_digest"]

    # Stale detection via source path reports freshness honestly without crashing.
    src.write_bytes(b"replaced media bytes!")
    stale_info = get_video_info(str(src))
    assert stale_info["freshness"]["state"] == "stale"
    assert any("stale" in lim for lim in stale_info["limitations"])


def test_get_video_info_handles_legacy_v10_rows_gracefully(tmp_path: Path) -> None:
    db_path = get_settings().index_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    for version, mig in enumerate(MIGRATIONS[:10], start=1):
        with conn:
            if callable(mig):
                mig(conn)
            else:
                conn.executescript(mig)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
    with conn:
        conn.execute(
            "INSERT INTO videos (id, source, title, duration_seconds) "
            "VALUES ('legacy0000000001', 'legacy.mp4', 'Legacy Clip', 10.0)"
        )
    conn.close()

    info = get_video_info("legacy0000000001")
    assert info["fps"] is None
    assert info["codec"] is None
    assert info["coverage"]["status"] == "unknown"
    assert any("unknown" in lim or "fps/codec" in lim for lim in info["limitations"])


def test_get_timeline_filters_modalities_and_paginates_without_truncation(
    tmp_path: Path,
) -> None:
    vid, _ = _seed_video(
        tmp_path,
        "timeline.mp4",
        segments=[
            Segment(1.0, 3.0, "first line"),
            Segment(5.0, 8.0, "second line"),
        ],
        ocr_by_idx={
            0: [OcrBlock("Header A", (0, 0, 50, 20), 0.9)],
            1: [OcrBlock("Error 500", (0, 0, 50, 20), 0.92)],
        },
    )

    tr_only = get_timeline(vid, modalities=["transcript"])
    assert [it["modality"] for it in tr_only["items"]] == ["transcript", "transcript"]

    ocr_win = get_timeline(vid, start=4.0, end=7.0, modalities=["ocr"])
    assert len(ocr_win["items"]) == 1
    assert ocr_win["items"][0]["text"] == "Error 500"

    frame_only = get_timeline(vid, modalities=["frame"])
    assert len(frame_only["items"]) == 3
    for f in frame_only["items"]:
        assert "base64" not in f
        assert Path(f["frame_path"]).is_file()
        assert f["exists"] is True

    # Full unpaginated timeline vs 3-item cursor pagination
    full = get_timeline(vid, limit=200)
    assert full["has_more"] is False
    assert full["truncated"] is False

    collected = []
    cursor = None
    pages = 0
    while True:
        page = get_timeline(vid, limit=3, cursor=cursor)
        pages += 1
        collected.extend(page["items"])
        if not page["has_more"]:
            assert page["truncated"] is False
            assert page["next_cursor"] is None
            break
        assert page["truncated"] is True
        assert page["next_cursor"]
        assert page["notice"]
        cursor = page["next_cursor"]
    assert pages >= 3
    assert collected == full["items"]


def test_get_timeline_cursor_invalidates_when_index_changes_or_bad_inputs(
    tmp_path: Path,
) -> None:
    vid, src = _seed_video(
        tmp_path,
        "cursor_rev.mp4",
        segments=[Segment(0.5, 2.0, "line one")],
        ocr_by_idx={0: [OcrBlock("Box 1", (0, 0, 20, 20), 0.9)]},
    )
    page1 = get_timeline(vid, limit=2)
    assert page1["next_cursor"]

    # Mutate index via new OCR row (simulating re-index / augmentation).
    conn = sqlite3.connect(str(get_settings().index_path))
    with conn:
        conn.execute(
            "INSERT INTO ocr_blocks (video_id, scene_row_id, timestamp, text, x1, y1, x2, y2, confidence) "
            "VALUES (?, NULL, 9.0, 'Late OCR', 0, 0, 10, 10, 0.9)",
            (vid,),
        )
    conn.close()

    with pytest.raises(IndexError_) as raised:
        get_timeline(vid, limit=2, cursor=page1["next_cursor"])
    assert raised.value.code == "index.cursor_stale"

    with pytest.raises(IndexError_) as bad_mod:
        get_timeline(vid, modalities=["audio"])
    assert bad_mod.value.code == "index.invalid_modality"

    with pytest.raises(IndexError_) as bad_lim:
        get_timeline(vid, limit=201)
    assert bad_lim.value.code == "index.invalid_limit"

    with pytest.raises(IndexError_) as bad_rng:
        get_timeline(vid, start=10.0, end=5.0)
    assert bad_rng.value.code == "index.invalid_range"

    # Mutating local source on disk enforces require_current when querying by alias.
    src.write_bytes(b"changed bytes")
    with pytest.raises(StaleContentError):
        get_timeline(str(src))


def test_summarize_video_covers_span_offline_without_api_key(tmp_path: Path) -> None:
    vid, _ = _seed_video(
        tmp_path,
        "lecture.mp4",
        duration=36.0,
        segments=[
            Segment(1.0, 10.0, "Introduction to hybrid frame extraction using ffmpeg."),
            Segment(15.0, 24.0, "Middle section covering RapidOCR confidence scores."),
            Segment(26.0, 35.0, "Closing demo validating timestamp precision."),
        ],
        timestamps=[2.0, 16.0, 28.0],
    )
    brief = summarize_video(vid, detail="brief")
    detailed = summarize_video(vid, detail="detailed")
    ranged = summarize_video(vid, detail="standard", start=14.0, end=25.0)

    assert brief["analysis_mode"] == "offline_index"
    assert detailed["sections"]
    assert ranged["range"] == {"start": 14.0, "end": 25.0}
    assert any("RapidOCR" in sec["summary"] for sec in ranged["sections"])
    assert all("ffmpeg" not in sec["summary"] for sec in ranged["sections"])
    # Silent video discloses limitations honestly rather than guessing.
    silent_vid, _ = _seed_video(tmp_path, "silent.mp4", duration=40.0, segments=[], timestamps=[2.0])
    silent_summary = summarize_video(silent_vid)
    assert any("No indexed spoken transcript" in gap for gap in silent_summary["unestablished"])


def test_compare_videos_strict_set_and_grounded_evidence(tmp_path: Path) -> None:
    vid_a, _ = _seed_video(
        tmp_path,
        "a.mp4",
        duration=12.0,
        segments=[Segment(1.0, 5.0, "Benchmark shows ffmpeg batching speeds up frame extraction")],
        ocr_by_idx={0: [OcrBlock("FPS 60 BENCHMARK", (0, 0, 80, 20), 0.95)]},
    )
    vid_b, _ = _seed_video(
        tmp_path,
        "b.mp4",
        duration=25.0,
        segments=[Segment(2.0, 8.0, "Benchmark compares storage quota and sqlite caching")],
        ocr_by_idx={1: [OcrBlock("QUOTA 10GB", (0, 0, 80, 20), 0.91)]},
    )
    # Third video with a distinctive keyword that must NEVER leak into compare([a, b]).
    _vid_c, _ = _seed_video(
        tmp_path,
        "c_uninvited.mp4",
        duration=15.0,
        segments=[Segment(1.0, 6.0, "UNINVITED_ZEBRA_TOKEN should never appear")],
    )

    with pytest.raises(IndexError_) as too_few:
        compare_videos([vid_a])
    assert too_few.value.code == "index.invalid_compare_count"

    with pytest.raises(IndexError_) as dup:
        compare_videos([vid_a, vid_a])
    assert dup.value.code == "index.invalid_compare_count"

    with pytest.raises(IndexError_) as too_many:
        compare_videos([vid_a, vid_b, _vid_c, "v4", "v5", "v6"])
    assert too_many.value.code == "index.invalid_compare_count"

    comp = compare_videos([vid_a, vid_b], criteria="benchmark performance")
    assert comp["video_ids"] == [vid_a, vid_b]
    assert "UNINVITED_ZEBRA_TOKEN" not in json.dumps(comp)
    assert any(sim["topic"] == "benchmark" for sim in comp["similarities"])
    assert comp["unique_per_video"][vid_a]
    assert comp["unique_per_video"][vid_b]
    assert any(d["aspect"] == "duration" for d in comp["differences"])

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
    assert any("sampled indexed evidence" in d["summary"] for d in comp["differences"])


def test_v12_index_generation_inplace_update_and_payload_byte_caps(tmp_path: Path) -> None:
    from watch_skill.index.db import connect as db_connect
    from watch_skill.index.store import set_scene_description

    vid, _ = _seed_video(
        tmp_path,
        "gen_v12.mp4",
        duration=60.0,
        segments=[
            Segment(1.0, 5.0, "A" * 12000),
            Segment(11.0, 15.0, "B" * 12000),
            Segment(21.0, 25.0, "C" * 12000),
            Segment(31.0, 35.0, "D" * 12000),
            Segment(41.0, 45.0, "E" * 100),
            Segment(51.0, 55.0, "Final conclusion at fifty seconds"),
        ],
        timestamps=[2.0, 12.0, 22.0, 32.0, 42.0, 52.0],
    )

    # Byte-bounded pagination splits huge payloads while keeping all rows reachable.
    p1 = get_timeline(vid, modalities=["transcript"], limit=10)
    assert p1["index_generation"] == 1
    assert p1["total"] == 6
    assert p1["returned"] < 6
    assert p1["has_more"] is True
    collected = list(p1["items"])
    cur = p1["next_cursor"]
    while cur:
        nxt = get_timeline(vid, modalities=["transcript"], limit=10, cursor=cur)
        collected.extend(nxt["items"])
        cur = nxt["next_cursor"]
    assert len(collected) == 6

    # Brief summary spreads across 6+ sections so trailing end section is never dropped.
    brief = summarize_video(vid, detail="brief")
    assert brief["sections"][0]["start"] < 15.0
    assert brief["sections"][-1]["end"] >= 50.0

    # Invalid ranges (NaN, Inf, past duration) rejected cleanly.
    for kw in (
        {"start": float("nan")},
        {"end": float("inf")},
        {"start": 70.0},
        {"end": 75.0},
    ):
        with pytest.raises(IndexError_) as bad_rng:
            get_timeline(vid, **kw)
        assert bad_rng.value.code == "index.invalid_range"

    # In-place update (scene description -> bumps index_generation) invalidates open cursors.
    conn = db_connect()
    try:
        scn_row_id = conn.execute(
            "SELECT id FROM scenes WHERE video_id = ? ORDER BY timestamp LIMIT 1", (vid,)
        ).fetchone()["id"]
        with conn:
            set_scene_description(conn, scn_row_id, "Updated slide description")
    finally:
        conn.close()

    with pytest.raises(IndexError_) as stale_cur:
        get_timeline(vid, modalities=["transcript"], limit=10, cursor=p1["next_cursor"])
    assert stale_cur.value.code == "index.cursor_stale"
    assert get_timeline(vid, modalities=["transcript"], limit=10)["index_generation"] > p1["index_generation"]


def test_compare_videos_five_max_and_no_implicit_reanalysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vids = [
        _seed_video(
            tmp_path,
            f"clip_{i}.mp4",
            duration=10.0 + i,
            segments=[Segment(1.0, 4.0, f"shared_token unique_{i}")],
        )[0]
        for i in range(5)
    ]

    def _boom(*_a, **_kw):
        raise AssertionError("compare_videos must never trigger watch or download")

    monkeypatch.setattr("watch_skill.watch.watch", _boom)
    comp5 = compare_videos(vids, criteria="shared_token")
    assert len(comp5["video_ids"]) == 5
    assert any(sim["topic"] == "shared_token" for sim in comp5["similarities"])


def test_r2_timeline_hard_32k_byte_limit_multibyte_and_scene_continuation(
    tmp_path: Path,
) -> None:
    from watch_skill.index.db import connect as db_connect
    from watch_skill.index.store import set_scene_description

    huge_unicode_seg = ("Tiếng Việt kiểm thử 🎬 data payload! " * 1200).strip()
    assert len(huge_unicode_seg.encode("utf-8")) > 45000

    vid, _ = _seed_video(
        tmp_path,
        "huge_mb.mp4",
        duration=40.0,
        segments=[
            Segment(1.0, 10.0, huge_unicode_seg),
            Segment(12.0, 20.0, "Trailing short segment after giant chunk"),
        ],
        timestamps=[2.0, 15.0],
    )

    huge_scene_desc = ("Scene detail 🖼️ phân cảnh chi tiết " * 1100).strip()
    assert len(huge_scene_desc.encode("utf-8")) > 40000
    conn = db_connect()
    try:
        scn_id = conn.execute(
            "SELECT id FROM scenes WHERE video_id = ? ORDER BY timestamp LIMIT 1", (vid,)
        ).fetchone()["id"]
        with conn:
            set_scene_description(conn, scn_id, huge_scene_desc)
    finally:
        conn.close()

    # Check transcript continuation pages reconstruct 100% of huge multibyte Unicode
    collected_tr: list[str] = []
    cur = None
    pages = 0
    while True:
        page = get_timeline(vid, modalities=["transcript"], limit=200, cursor=cur)
        pages += 1
        raw_bytes = len(json.dumps(page, ensure_ascii=False).encode("utf-8"))
        assert raw_bytes <= 32768, f"page exceeded 32 KiB limit: {raw_bytes}"
        for it in page["items"]:
            if it["ref_id"] == page["items"][0]["ref_id"] and it["timestamp"] == 1.0:
                collected_tr.append(it["text"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        assert page["next_cursor"]
        cur = page["next_cursor"]
    assert pages >= 2
    assert "".join(collected_tr) == huge_unicode_seg

    # Check oversized scene description obeys 32 KiB bound and reconstructs completely
    collected_scn: list[str] = []
    cur = None
    while True:
        sp = get_timeline(vid, modalities=["scene"], limit=50, cursor=cur)
        raw_bytes = len(json.dumps(sp, ensure_ascii=False).encode("utf-8"))
        assert raw_bytes <= 32768
        for it in sp["items"]:
            if it["description"] is not None:
                collected_scn.append(it["description"])
        if not sp["has_more"]:
            break
        cur = sp["next_cursor"]
    assert "".join(collected_scn) == huge_scene_desc


def test_r2_triggers_invalidate_cursor_on_all_mutations_and_forget(
    tmp_path: Path,
) -> None:
    from watch_skill.index.db import connect as db_connect
    from watch_skill.index.store import forget_video, get_video

    vid, _ = _seed_video(
        tmp_path,
        "trigger_cur.mp4",
        duration=20.0,
        segments=[Segment(1.0, 4.0, "alpha_001"), Segment(5.0, 9.0, "beta_0002")],
        ocr_by_idx={0: [OcrBlock("BOX_A", (0, 0, 10, 10), 0.9)]},
        timestamps=[1.0, 5.0],
    )

    p1 = get_timeline(vid, limit=1)
    assert p1["index_generation"] == 1
    assert p1["next_cursor"]

    conn = db_connect()
    try:
        # 1. Exact same-length text update -> trigger bumps generation -> cursor stale
        with conn:
            conn.execute(
                "UPDATE segments SET text = 'omega_999' WHERE video_id = ? AND text = 'alpha_001'",
                (vid,),
            )
    finally:
        conn.close()

    with pytest.raises(IndexError_) as e1:
        get_timeline(vid, limit=1, cursor=p1["next_cursor"])
    assert e1.value.code == "index.cursor_stale"

    p2 = get_timeline(vid, limit=1)
    assert p2["index_generation"] == 2
    assert p2["next_cursor"]

    conn = db_connect()
    try:
        # 2. Timestamp-only update on ocr_blocks
        with conn:
            conn.execute(
                "UPDATE ocr_blocks SET timestamp = 2.25 WHERE video_id = ?", (vid,)
            )
    finally:
        conn.close()

    with pytest.raises(IndexError_) as e2:
        get_timeline(vid, limit=1, cursor=p2["next_cursor"])
    assert e2.value.code == "index.cursor_stale"

    p3 = get_timeline(vid, limit=1)
    assert p3["index_generation"] == 3

    conn = db_connect()
    try:
        # 3. Direct DELETE on segments
        with conn:
            conn.execute(
                "DELETE FROM segments WHERE video_id = ? AND text = 'beta_0002'", (vid,)
            )
    finally:
        conn.close()

    with pytest.raises(IndexError_) as e3:
        get_timeline(vid, limit=1, cursor=p3["next_cursor"])
    assert e3.value.code == "index.cursor_stale"
    assert get_timeline(vid, limit=1)["index_generation"] == 4

    # 4. Cascade delete via forget_video must succeed cleanly with v13 triggers
    res = forget_video(vid)
    assert res["id"] == vid
    assert get_video(vid) is None

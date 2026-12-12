"""M3 verification tests: hybrid extraction, PTS truth, dedup, OCR reuse, and coverage."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageChops, ImageDraw

from watch_skill import config
from watch_skill.errors import PerceptionError
from watch_skill.perceive import engine as perceive_engine
from watch_skill.perceive import hybrid, media
from watch_skill.perceive.types import OcrBlock


def _ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    from watch_skill.health.binaries import require_binary

    return str(require_binary("ffmpeg"))


def _make_static_clip(path: Path, *, duration: float = 6.0, fps: int = 10) -> None:
    subprocess.run(
        [
            _ffmpeg(), "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=0x1e2430:s=320x180:r={fps}:d={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )


def _make_aba_clip(path: Path) -> None:
    """Create a 9-second clip switching Colorbars/Blue/Colorbars across 3 scenes."""
    ff = _ffmpeg()
    d = path.parent
    a1 = d / "_a1.mp4"
    b1 = d / "_b1.mp4"
    a2 = d / "_a2.mp4"
    lst = d / "_concat.txt"
    subprocess.run(
        [ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10:d=3", "-c:v", "libx264", str(a1)],
        check=True,
    )
    subprocess.run(
        [ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x0044aa:s=320x180:r=10:d=3", "-c:v", "libx264", str(b1)],
        check=True,
    )
    subprocess.run(
        [ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10:d=3", "-c:v", "libx264", str(a2)],
        check=True,
    )
    lst.write_text(
        f"file '{a1.as_posix()}'\nfile '{b1.as_posix()}'\nfile '{a2.as_posix()}'\n",
        encoding="utf-8",
    )
    subprocess.run(
        [ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(path)],
        check=True,
    )


def _make_small_text_diff_clip(path: Path) -> None:
    """95% identical frame with a small localized text overlay change that retains similar phash."""
    base = Image.new("RGB", (512, 288), (28, 32, 42))
    draw_base = ImageDraw.Draw(base)
    for y in range(20, 260, 28):
        draw_base.rectangle([20, y, 420, y + 12], fill=(55, 62, 78))

    f1 = base.copy()
    ImageDraw.Draw(f1).rectangle([428, 240, 500, 272], fill=(240, 240, 240))
    ImageDraw.Draw(f1).text((434, 248), "OK 1", fill=(10, 10, 10))

    f2 = base.copy()
    ImageDraw.Draw(f2).rectangle([428, 240, 500, 272], fill=(20, 20, 20))
    ImageDraw.Draw(f2).text((434, 248), "ERR!", fill=(255, 255, 255))

    d = path.parent
    img1 = d / "_txt1.png"
    img2 = d / "_txt2.png"
    f1.save(img1)
    f2.save(img2)
    lst = d / "_txt_concat.txt"
    lst.write_text(
        f"file '{img1.as_posix()}'\nduration 2.0\nfile '{img2.as_posix()}'\nduration 2.0\nfile '{img2.as_posix()}'\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            _ffmpeg(), "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(lst),
            "-vf", "fps=10,format=yuv420p", "-c:v", "libx264", "-t", "4.0", str(path),
        ],
        check=True,
    )


def test_hybrid_dense_schedule_minimizes_subprocesses(tmp_path: Path, monkeypatch) -> None:
    clip = tmp_path / "dense20.mp4"
    _make_static_clip(clip, duration=15.0, fps=10)
    calls: list[list[str]] = []
    real_run = hybrid.subprocess.run

    def spy_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(hybrid.subprocess, "run", spy_run)
    targets = [i * 0.5 for i in range(28)]  # 0.0 .. 13.5
    out = media.extract_frames_at(clip, targets, tmp_path / "out", duration_seconds=15.0)

    assert len(calls) <= 2
    assert len(out) == len(targets)
    assert all(item.ok and item.path and item.path.is_file() for item in out)


@pytest.mark.parametrize("container", ["mp4", "ts"])
def test_nonzero_start_time_and_vfr_decoded_pts(tmp_path: Path, container: str) -> None:
    clip = tmp_path / f"nz.{container}"
    cmd = [
        _ffmpeg(), "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=6",
        "-output_ts_offset", "12.0",
    ]
    if container == "ts":
        cmd += ["-f", "mpegts", str(clip)]
    else:
        cmd += ["-c:v", "libx264", str(clip)]
    subprocess.run(cmd, check=True)

    meta = media.probe(clip)
    assert meta.start_time_seconds >= 10.0

    # Exercise both grouped and sparse extraction paths on shifted PTS containers.
    out_grouped = media.extract_frames_at(
        clip,
        [0.5, 2.0, 4.5],
        tmp_path / f"g_{container}",
        start_time_seconds=meta.start_time_seconds,
        duration_seconds=meta.duration_seconds,
    )
    assert [round(f.actual_seconds, 1) for f in out_grouped] == [0.5, 2.0, 4.5]

    out_sparse = media.extract_frames_at(
        clip,
        [0.5, 5.2],
        tmp_path / f"s_{container}",
        start_time_seconds=meta.start_time_seconds,
        duration_seconds=meta.duration_seconds,
    )
    assert all(f.ok and f.path and f.path.is_file() for f in out_sparse)
    for item in out_sparse:
        assert 0.0 <= item.actual_seconds <= meta.duration_seconds + 0.5


def test_vfr_reports_true_decoded_pts(tmp_path: Path) -> None:
    vfr = tmp_path / "vfr.mp4"
    subprocess.run(
        [
            _ffmpeg(), "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=6",
            "-vf", "setpts='if(lt(N,15),PTS,PTS*2)'",
            "-fps_mode:v", "vfr", "-c:v", "libx264", str(vfr),
        ],
        check=True,
    )
    res = media.extract_frames_at(vfr, [0.5, 2.0, 6.0], tmp_path / "vfr_out")
    by_req = {r.requested_seconds: r for r in res}
    assert by_req[0.5].ok
    # Frame index 15 jumps from 1.4s to 3.0s, so requesting 2.0 decodes >= 2.8s.
    assert by_req[2.0].actual_seconds >= 2.8
    assert by_req[6.0].ok


def test_explicit_timestamps_protected_and_budget_enforced(tmp_path: Path) -> None:
    clip = tmp_path / "static.mp4"
    _make_static_clip(clip, duration=6.0, fps=10)

    with pytest.raises(PerceptionError) as excinfo:
        perceive_engine.perceive(
            clip,
            tmp_path / "f1",
            max_frames=3,
            explicit_timestamps=[0.5, 1.5, 2.5, 3.5],
            run_ocr=False,
        )
    assert excinfo.value.code == "perceive.budget_exceeded"
    assert excinfo.value.fix

    # Close timestamps bypass max_fps & static dedup when explicitly requested.
    result = perceive_engine.perceive(
        clip,
        tmp_path / "f2",
        max_frames=5,
        explicit_timestamps=[1.0, 1.15, 1.3],
        run_ocr=False,
    )
    kept_reasons = [f.reason for f in result.frames]
    assert kept_reasons.count("cue") == 3
    assert len(result.frames) <= 5


def test_aba_scene_return_and_small_tile_diff_preserved(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    config.reset_settings()

    aba = tmp_path / "aba.mp4"
    _make_aba_clip(aba)
    res_aba = perceive_engine.perceive(
        aba, tmp_path / "aba_frames", max_frames=24, run_ocr=False
    )
    assert len({f.scene_id for f in res_aba.frames}) >= 3

    small = tmp_path / "small.mp4"
    _make_small_text_diff_clip(small)
    # Explicit sparse test across both states when threshold is loose enough to simulate
    # low global phash distance, proving tile-delta rescues small localized edits.
    a1 = np.full((288, 512), 30, dtype=np.int16)
    a2 = a1.copy()
    a2[240:272, 428:500] = 230  # ~1.5% of entire frame, >70% inside bottom-right tile
    assert perceive_engine._has_local_tile_change(a2, a1)
    assert not perceive_engine._has_local_tile_change(a1, a1.copy())

    res_small = perceive_engine.perceive(
        small, tmp_path / "small_frames", max_frames=12, run_ocr=False
    )
    timestamps = [f.timestamp_seconds for f in res_small.frames]
    assert any(t < 1.8 for t in timestamps)
    assert any(t >= 2.0 for t in timestamps)


def test_ocr_pixel_reuse_and_partial_error_coverage(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    config.reset_settings()

    clip = tmp_path / "static_ocr.mp4"
    _make_static_clip(clip, duration=4.0, fps=10)

    calls = 0

    def spy_ocr(path: Path, min_confidence: float = 0.5, lang: str | None = None):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated frame decode corruption")
        return [OcrBlock(text="HELLO ENGINE", confidence=0.95, bbox=(0.0, 0.0, 10.0, 10.0))]

    monkeypatch.setattr(perceive_engine.ocr, "ocr_frame", spy_ocr)
    # Static frames share identical pixels unless uncompressed slightly differently; test both reuse
    # and failure via direct _run_ocr on controlled identical + unique frames.
    img_a = tmp_path / "a.jpg"
    img_b = tmp_path / "b.jpg"
    img_c = tmp_path / "c.jpg"
    Image.new("RGB", (64, 64), (10, 20, 30)).save(img_a, quality=100, subsampling=0)
    shutil.copy2(img_a, img_b)  # exact same RGB pixels
    Image.new("RGB", (64, 64), (200, 10, 10)).save(img_c, quality=100, subsampling=0)

    frames = [
        perceive_engine.Frame(index=0, timestamp_seconds=0.0, path=img_a, scene_id=0, phash="0", reason="cue"),
        perceive_engine.Frame(index=1, timestamp_seconds=1.0, path=img_b, scene_id=0, phash="0", reason="cue"),
        perceive_engine.Frame(index=2, timestamp_seconds=2.0, path=img_c, scene_id=0, phash="f", reason="cue"),
    ]
    report = perceive_engine._run_ocr(frames)
    assert calls == 2  # frame 0 and frame 2 processed; frame 1 reused pixel digest
    assert report["reused_frames"] == 1
    assert report["processed_frames"] == 1
    assert report["failed_frames"] == 1
    assert report["status"] == "partial"
    assert frames[0].ocr_text == "HELLO ENGINE"
    assert frames[1].ocr_text == "HELLO ENGINE"
    assert frames[2].ocr_text == ""


def test_coverage_persists_to_inspect_and_honest_floor(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WATCHSKILL_OFFLINE", "1")
    config.reset_settings()

    from watch_skill.answer.engine import answer_question
    from watch_skill.index.inspect import get_video_info
    from watch_skill.index.store import index_watch_result
    from watch_skill.watch import watch

    clip = tmp_path / "partial_cov.mp4"
    _make_static_clip(clip, duration=4.0, fps=10)

    def broken_ocr(path: Path, min_confidence: float = 0.5, lang: str | None = None):
        raise RuntimeError("ocr worker crashed")

    monkeypatch.setattr(perceive_engine.ocr, "ocr_frame", broken_ocr)
    from watch_skill.report import render_report

    res = watch(str(clip), out_dir=tmp_path / "work", allow_local_whisper=False, allow_cloud_stt=False)
    assert res.perception is not None
    assert res.perception.coverage is not None
    assert res.perception.coverage["status"] == "partial"
    assert "Coverage (partial)" in render_report(res)

    vid = index_watch_result(res)
    info = get_video_info(vid)
    assert info["coverage"]["status"] == "partial"

    ans = answer_question(vid, "what error popped up?", verify=False)
    assert ans.honest_floor is True
    assert "partial" in ans.text.lower()


def test_cancel_timeout_and_bounded_fallback_cleanup(tmp_path: Path, monkeypatch) -> None:
    clip = tmp_path / "cancel.mp4"
    _make_static_clip(clip, duration=10.0, fps=10)

    ev = threading.Event()
    ev.set()
    out_dir = tmp_path / "cancel_out"
    res = media.extract_frames_at(clip, [0.5, 1.0, 2.0, 3.0], out_dir, cancel_event=ev)
    assert res and all(not f.ok and "cancelled" in (f.error or "") for f in res)
    assert list(out_dir.glob(".hybrid_stage_*")) == []

    # Simulate timeout in grouped subprocess -> must NOT fan out into 20 per-frame calls.
    calls = 0

    def timeout_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=0.1)

    monkeypatch.setattr(hybrid.subprocess, "run", timeout_run)
    targets = [i * 0.4 for i in range(20)]
    out_to = tmp_path / "timeout_out"
    res_to = media.extract_frames_at(clip, targets, out_to)
    assert calls <= 2
    assert len(res_to) == 20
    assert all(not f.ok for f in res_to)
    assert list(out_to.glob(".hybrid_stage_*")) == []


def test_sparse_never_fabricates_target_pts_without_showinfo(tmp_path: Path, monkeypatch) -> None:
    clip = tmp_path / "no_pts.mp4"
    _make_static_clip(clip, duration=3.0, fps=10)

    def fake_run(cmd, *args, **kwargs):
        dest = Path(cmd[-1])
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), (10, 20, 30)).save(dest)
        return subprocess.CompletedProcess(cmd, 0, "", "frame=1\n")

    monkeypatch.setattr(hybrid.subprocess, "run", fake_run)
    res = media.extract_frames_at(clip, [1.25], tmp_path / "no_pts_out", duration_seconds=3.0)
    assert len(res) == 1
    assert res[0].ok is False
    assert "showinfo" in (res[0].error or "").lower()


def test_end_clamping_preserves_distinct_requested_timestamps_and_independent_files(tmp_path: Path) -> None:
    clip = tmp_path / "clamp.mp4"
    _make_static_clip(clip, duration=4.0, fps=10)

    out = media.extract_frames_at(clip, [3.98, 3.99, 4.0], tmp_path / "clamp_out", duration_seconds=4.0)
    assert [f.requested_seconds for f in out] == [3.98, 3.99, 4.0]
    assert all(f.ok and f.path is not None and f.path.is_file() for f in out)
    # Every returned ExtractedFrame owns its own file on disk.
    paths = [f.path for f in out if f.path is not None]
    assert len(set(paths)) == 3
    for f in out:
        assert f.actual_seconds <= 4.0


def test_bframe_reordered_stream_pts_and_invalid_explicit_timestamps(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    config.reset_settings()

    bframe = tmp_path / "bframes.mp4"
    subprocess.run(
        [
            _ffmpeg(), "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15:duration=4",
            "-c:v", "libx264", "-bf", "3", "-b_strategy", "1", "-pix_fmt", "yuv420p", str(bframe),
        ],
        check=True,
    )
    res = media.extract_frames_at(bframe, [0.4, 1.8, 3.2], tmp_path / "bf_out")
    assert len(res) == 3
    assert all(f.ok and f.path and f.path.is_file() for f in res)
    assert res[0].actual_seconds < res[1].actual_seconds < res[2].actual_seconds

    for bad in ([float("nan")], [float("inf")], [-0.5], [12.0]):
        with pytest.raises(PerceptionError) as excinfo:
            perceive_engine.perceive(
                bframe, tmp_path / "bad_ts", explicit_timestamps=bad, run_ocr=False
            )
        assert excinfo.value.code == "perceive.invalid_timestamp"
        assert excinfo.value.fix


def test_boundary_gaps_focused_sparse_and_exhaustive_flag(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    config.reset_settings()

    clip = tmp_path / "sub25.mp4"
    _make_static_clip(clip, duration=25.0, fps=5)

    # Focused window [0, 22] with only 2 explicit frames clustered near the beginning:
    # interior gap is small, but trailing boundary gap (1.5 -> 22.0 = 20.5s) must be counted!
    res = perceive_engine.perceive(
        clip,
        tmp_path / "cov_out",
        start_seconds=0.0,
        end_seconds=22.0,
        max_frames=2,
        explicit_timestamps=[0.5, 1.5],
        run_ocr=False,
    )
    cov = res.coverage
    assert cov is not None
    assert cov["max_gap_seconds"] >= 19.0
    assert cov["exhaustive"] is False
    assert cov["status"] == "sparse"
    assert any("sparse" in w.lower() for w in cov["warnings"])


def test_mid_ffmpeg_popen_cancellation_kills_process_and_fails_cleanly(tmp_path: Path, monkeypatch) -> None:
    clip = tmp_path / "cancel_pop.mp4"
    _make_static_clip(clip, duration=5.0, fps=10)
    meta = media.probe(clip)
    ev = threading.Event()
    spawned = threading.Event()
    terminated = False
    real_popen = hybrid.subprocess.Popen

    class SlowProc:
        returncode = None

        def __init__(self, *args, **kwargs):
            import io

            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")
            self._killed = False
            spawned.set()

        def poll(self):
            return -1 if self._killed else None

        def terminate(self):
            nonlocal terminated
            terminated = True
            self._killed = True

        def kill(self):
            self._killed = True

        def wait(self, timeout=None):
            self._killed = True
            return -1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._killed = True
            return False

    def selective_popen(cmd, *args, **kwargs):
        if "ffmpeg" in Path(str(cmd[0])).stem.lower() and "-vf" in cmd:
            return SlowProc(cmd, *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(hybrid.subprocess, "Popen", selective_popen)

    def _trigger_after_spawn() -> None:
        if spawned.wait(timeout=15.0):
            threading.Event().wait(0.05)
            ev.set()

    trigger = threading.Thread(target=_trigger_after_spawn, daemon=True)
    trigger.start()
    try:
        with pytest.raises(PerceptionError) as excinfo:
            perceive_engine.perceive(
                clip,
                tmp_path / "popen_cancel",
                metadata=meta,
                max_frames=4,
                explicit_timestamps=[0.5, 1.5],
                run_ocr=False,
                cancel_event=ev,
            )
    finally:
        trigger.join(timeout=2.0)

    assert spawned.is_set()
    assert terminated is True
    assert excinfo.value.code == "perceive.cancelled"


def test_ocr_reuse_preserves_fields_and_tracks_skipped_vs_failed_outcomes(tmp_path: Path, monkeypatch) -> None:
    call_idx = 0

    def stub_ocr(path: Path, min_confidence: float = 0.5, lang: str | None = None):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return [OcrBlock(text="HUD OK", bbox=(1.0, 2.0, 30.0, 40.0), confidence=0.88)]
        raise PerceptionError("ocr backend missing", code="perceive.ocr_unavailable", fix="install onnxruntime")

    monkeypatch.setattr(perceive_engine.ocr, "ocr_frame", stub_ocr)
    f0 = tmp_path / "f0.jpg"
    f1 = tmp_path / "f1.jpg"
    f2 = tmp_path / "f2.jpg"
    f3 = tmp_path / "f3.jpg"
    Image.new("RGB", (48, 48), (15, 25, 35)).save(f0, quality=100, subsampling=0)
    shutil.copy2(f0, f1)  # identical pixel digest -> reused
    Image.new("RGB", (48, 48), (120, 40, 20)).save(f2, quality=100, subsampling=0)
    Image.new("RGB", (48, 48), (20, 120, 40)).save(f3, quality=100, subsampling=0)

    frames = [
        perceive_engine.Frame(index=i, timestamp_seconds=float(i), path=p, scene_id=0, phash="0", reason="cue")
        for i, p in enumerate((f0, f1, f2, f3))
    ]
    report = perceive_engine._run_ocr(frames)
    assert frames[1].ocr_blocks[0].bbox == (1.0, 2.0, 30.0, 40.0)
    assert frames[1].ocr_blocks[0].confidence == pytest.approx(0.88)
    assert report["processed_frames"] == 1
    assert report["reused_frames"] == 1
    assert report["failed_frames"] == 1
    assert report["skipped_frames"] == 1
    assert report["status"] == "partial"
    assert [o["outcome"] for o in report["frame_outcomes"]] == ["processed", "reused", "failed", "skipped"]

    # If frame 0 fails fatally with PerceptionError, remaining frames are skipped and status is 'failed'.
    def fatal_ocr(path: Path, min_confidence: float = 0.5, lang: str | None = None):
        raise PerceptionError("ocr backend missing", code="perceive.ocr_unavailable", fix="install onnxruntime")

    monkeypatch.setattr(perceive_engine.ocr, "ocr_frame", fatal_ocr)
    report_fail = perceive_engine._run_ocr(frames[:3])
    assert report_fail["failed_frames"] == 1
    assert report_fail["skipped_frames"] == 2
    assert report_fail["status"] == "failed"


def test_r2_exhaustive_false_on_9_of_10_cfr_and_vfr_and_subms_precision(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "data"))
    config.reset_settings()

    # 1. 10 FPS 1.0s CFR clip with 9/10 frames sampled (misses 1 frame) -> must NOT be exhaustive!
    cfr = tmp_path / "cfr10_1s.mp4"
    _make_static_clip(cfr, duration=1.0, fps=10)
    nine_of_ten = [i * 0.1 for i in range(9)]
    res_cfr = perceive_engine.perceive(
        cfr,
        tmp_path / "cfr9_out",
        max_frames=10,
        explicit_timestamps=nine_of_ten,
        run_ocr=False,
    )
    assert res_cfr.coverage is not None
    assert res_cfr.coverage["exhaustive"] is False

    # 2. VFR clip (variable timestamps merged into mp4) -> must NOT be exhaustive!
    seg1 = tmp_path / "vfr_seg1.mp4"
    seg2 = tmp_path / "vfr_seg2.mp4"
    vfr = tmp_path / "vfr.mp4"
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=2:duration=1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(seg1)],
        check=True,
    )
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=20:duration=1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(seg2)],
        check=True,
    )
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-i", str(seg1), "-i", str(seg2),
         "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
         "-fps_mode", "vfr", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vfr)],
        check=True,
    )
    res_vfr = perceive_engine.perceive(
        vfr, tmp_path / "vfr_out", max_frames=20, explicit_timestamps=[0.0, 0.5, 1.0, 1.5, 1.9], run_ocr=False
    )
    assert res_vfr.coverage is not None
    assert res_vfr.coverage["exhaustive"] is False

    # 3. Sub-millisecond explicit timestamps (1.00011 vs 1.00014) preserved 1-to-1 without round(..., 4) collapse!
    cands = perceive_engine._dedup_candidates([(1.00011, 0, "cue", True), (1.00014, 0, "cue", True)])
    assert [c[0] for c in cands] == [1.00011, 1.00014]

    # 4. Window end exceeding actual video duration rejected cleanly (including end-only).
    with pytest.raises(PerceptionError) as bad_end:
        perceive_engine.perceive(cfr, tmp_path / "bad_end", end_seconds=5.0, run_ocr=False)
    assert bad_end.value.code == "perceive.bad_window"


def test_r2_ffprobe_ground_truth_pts_cfr_vfr_bframe_and_nonzero_ts(tmp_path: Path) -> None:
    ffprobe_exe = str(Path(_ffmpeg()).with_name("ffprobe.exe" if Path(_ffmpeg()).suffix == ".exe" else "ffprobe"))

    def _probe_pts(media_path: Path) -> tuple[float, list[float]]:
        fmt_out = subprocess.check_output(
            [ffprobe_exe, "-v", "error", "-show_entries", "format=start_time", "-of", "json", str(media_path)],
            text=True,
        )
        start_time = float(json.loads(fmt_out).get("format", {}).get("start_time") or 0.0)
        fr_out = subprocess.check_output(
            [ffprobe_exe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "frame=best_effort_timestamp_time,pkt_pts_time", "-of", "json", str(media_path)],
            text=True,
        )
        pts = [
            float(f.get("best_effort_timestamp_time") or f.get("pkt_pts_time"))
            for f in json.loads(fr_out).get("frames", [])
            if (f.get("best_effort_timestamp_time") or f.get("pkt_pts_time")) is not None
        ]
        return start_time, pts

    cfr = tmp_path / "gt_cfr.mp4"
    vfr_a = tmp_path / "gt_vfr_a.mp4"
    vfr_b = tmp_path / "gt_vfr_b.mp4"
    vfr = tmp_path / "gt_vfr.mp4"
    bframe = tmp_path / "gt_bframe.mp4"
    nz_ts = tmp_path / "gt_nonzero.ts"
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(cfr)], check=True
    )
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=2:duration=1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vfr_a)], check=True
    )
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=20:duration=1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vfr_b)], check=True
    )
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-i", str(vfr_a), "-i", str(vfr_b),
         "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
         "-fps_mode", "vfr", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vfr)], check=True
    )
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15:duration=3",
         "-c:v", "libx264", "-bf", "3", "-b_strategy", "1", "-pix_fmt", "yuv420p", str(bframe)], check=True
    )
    subprocess.run(
        [_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=2",
         "-output_ts_offset", "12.5", "-c:v", "mpeg2video", str(nz_ts)], check=True
    )

    for label, clip, reqs in (
        ("cfr", cfr, [0.2, 1.0, 1.8]),
        ("vfr", vfr, [0.0, 0.5, 1.15, 1.75]),
        ("bframe", bframe, [0.4, 1.4, 2.6]),
        ("nz_ts", nz_ts, [0.3, 1.0, 1.7]),
    ):
        meta = media.probe(clip)
        start_t, gt_pts = _probe_pts(clip)
        rel_gt = [round(p - start_t, 6) for p in gt_pts]
        res = media.extract_frames_at(
            clip, reqs, tmp_path / f"gt_{label}",
            start_time_seconds=meta.start_time_seconds, duration_seconds=meta.duration_seconds,
        )
        assert len(res) == len(reqs)
        assert all(f.ok and f.path and f.path.is_file() for f in res)
        for idx_f, f in enumerate(res):
            gt_idx, nearest_gt = min(enumerate(rel_gt), key=lambda pair: abs(pair[1] - f.actual_seconds))
            assert abs(nearest_gt - f.actual_seconds) <= 0.002, (label, f.requested_seconds, f.actual_seconds, nearest_gt)

            # Extract reference frame directly by decoded frame index `gt_idx` and compare pixels & pHash identity
            ref_img = tmp_path / f"ref_{label}_{idx_f}.jpg"
            subprocess.run(
                [_ffmpeg(), "-y", "-loglevel", "error", "-i", str(clip),
                 "-vf", f"select=eq(n\\,{gt_idx}),scale=512:-2", "-frames:v", "1", "-fps_mode", "vfr", str(ref_img)],
                check=True,
            )
            with Image.open(f.path) as got_im, Image.open(ref_img) as exp_im:
                exp_resized = exp_im.convert("RGB").resize(got_im.size)
                diff = ImageChops.difference(got_im.convert("RGB"), exp_resized)
                mae = float(np.asarray(diff, dtype=np.float64).mean())
                assert mae <= 12.0, f"{label} frame identity mismatch at gt_idx={gt_idx}: mae={mae:.2f}"


def test_r2_real_ffmpeg_popen_cancellation_terminates_os_pid(tmp_path: Path, monkeypatch) -> None:
    import ctypes
    import sys

    # Build a synthetic input with slow CPU filter expression so a real ffmpeg OS process runs long enough to cancel.
    clip = tmp_path / "real_cancel.mp4"
    _make_static_clip(clip, duration=4.0, fps=30)
    ev = threading.Event()
    spawned_procs: list[subprocess.Popen] = []
    real_popen = hybrid.subprocess.Popen

    def spy_popen(cmd, *args, **kwargs):
        proc = real_popen(cmd, *args, **kwargs)
        spawned_procs.append(proc)
        return proc

    monkeypatch.setattr(hybrid.subprocess, "Popen", spy_popen)

    def _trigger() -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not spawned_procs:
            threading.Event().wait(0.02)
        if spawned_procs:
            threading.Event().wait(0.05)
            ev.set()

    t = threading.Thread(target=_trigger, daemon=True)
    t.start()
    try:
        # Request dense points to keep real ffmpeg busy briefly while cancellation fires.
        targets = [round(0.05 + i * 0.03, 2) for i in range(90)]
        out = media.extract_frames_at(
            clip, targets, tmp_path / "real_cancel_out",
            duration_seconds=4.0, cancel_event=ev, max_concurrent=1,
        )
    finally:
        t.join(timeout=5.0)

    assert spawned_procs, "expected real ffmpeg child process to spawn"
    assert any((not item.ok) and ("cancel" in (item.error or "").lower()) for item in out)
    # Verify every spawned child process handle actually exited and OS PID is dead
    for proc in spawned_procs:
        rc = proc.poll()
        assert rc is not None, f"ffmpeg child PID {proc.pid} still running after cancellation!"
        if sys.platform == "win32":
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.OpenProcess(0x1000, False, int(proc.pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                try:
                    code = ctypes.c_ulong()
                    if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                        assert code.value != 259, f"OS PID {proc.pid} still STILL_ACTIVE (259)"
                finally:
                    k32.CloseHandle(handle)
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(proc.pid, 0)
    # Verify no stage_* directory left behind after termination
    stage_leftovers = list((tmp_path / "real_cancel_out").glob("stage_*"))
    assert stage_leftovers == []

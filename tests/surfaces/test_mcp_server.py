"""MCP server end-to-end via the in-process FastMCP client (stdio semantics)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("fastmcp", reason="mcp extra not installed")
pytest.importorskip("scenedetect", reason="perceive extra not installed")

from fastmcp import Client  # noqa: E402

from watch_skill.surfaces.mcp.server import mcp  # noqa: E402


def _call(tool: str, **kwargs):
    async def _run():
        async with Client(mcp) as client:
            return await client.call_tool(tool, kwargs)

    return asyncio.run(_run())


def test_tools_are_registered() -> None:
    async def _list():
        async with Client(mcp) as client:
            tools = await client.list_tools()
            resources = await client.list_resources()
            prompts = await client.list_prompts()
            return {t.name for t in tools}, resources, prompts

    names, resources, prompts = asyncio.run(_list())
    expected_23 = {
        "watch_video",
        "ask_video",
        "get_moment",
        "get_video_info",
        "get_timeline",
        "summarize_video",
        "compare_videos",
        "search_videos",
        "list_videos",
        "watch_batch",
        "generate_viewer",
        "extract_chapters",
        "extract_bug_report",
        "analyze_hook",
        "library_synthesize",
        "library_overview",
        "report_mistake",
        "stats",
        "check_source",
        "execution_plan",
        "get_status",
        "cancel_job",
        "doctor",
    }
    assert len(names) == 23
    assert names == expected_23
    assert resources == []
    assert prompts == []


def test_docs_state_the_real_tool_count() -> None:
    """Docs quoted "13 MCP tools" for three releases after the count changed.

    Nothing failed when a tool was added, so the number silently rotted in
    several pages at once. Pin the documented figure to the registry instead
    of to someone's memory.

    The pattern allows adjectives between the count and "tools". Matching only
    "N tools" and "N MCP tools" let "23 public tools" and "the other 25 tools"
    stay stale while this test passed. Files are enumerated rather than
    globbed, because a changelog entry describing an older release is correct
    at its own number.
    """
    import re
    from pathlib import Path

    async def _list():
        async with Client(mcp) as client:
            return [t.name for t in await client.list_tools()]

    count = len(asyncio.run(_list()))
    root = Path(__file__).resolve().parents[2]
    pattern = re.compile(r"(\d+)(?:\s+[A-Za-z]+){0,2}\s+tools\b")

    stale: list[str] = []
    for rel in ("README.md", "docs/getting-started.md", "docs/architecture.md",
                "docs/README.md", "docs/tools/README.md", "SECURITY.md",
                "docs/agents/windsurf.md", "templates/agent-integration/AGENTS.example.md",
                "examples/06-agent-integration/README.md", "llms.txt"):
        path = root / rel
        if not path.is_file():
            continue
        for found in pattern.findall(path.read_text(encoding="utf-8")):
            if int(found) != count:
                stale.append(f"{rel} says {found}")

    assert not stale, f"registry has {count} tools; {'; '.join(stale)}"


def test_list_videos_empty() -> None:
    result = _call("list_videos")
    assert "empty" in result.content[0].text


def test_watch_then_ask_roundtrip(sample_video: Path) -> None:
    result = _call(
        "watch_video", source=str(sample_video), question="what colors appear?", budget=8
    )
    text = result.content[0].text
    assert "video_id:" in text
    assert "# watch-skill: video report" in text
    images = [c for c in result.content if c.type == "image"]
    assert images, "watch_video returned no image blocks"

    listing = _call("list_videos")
    assert "sample clip.mp4" in listing.content[0].text or "Indexed videos" in listing.content[0].text

    asked = _call("ask_video", video=str(sample_video), question="what happens first?")
    asked_text = asked.content[0].text
    assert "confidence:" in asked_text
    assert "tokens saved" in asked_text


def test_get_moment_after_watch(sample_video: Path) -> None:
    _call("watch_video", source=str(sample_video), budget=8)
    result = _call("get_moment", video=str(sample_video), timestamp="0:06", window=4.0)
    text = result.content[0].text
    assert "Moment 00:06" in text
    images = [c for c in result.content if c.type == "image"]
    assert images


def test_ask_unknown_video_returns_structured_error() -> None:
    result = _call("ask_video", video="never-indexed", question="anything")
    assert "index.video_not_found" in result.content[0].text


def test_server_source_has_no_mojibake() -> None:
    """Regression: the rebrand rewrite mangled '—'/'±' into mojibake
    ('â€”', 'آ±') inside the server instructions and tool output strings."""
    from watch_skill.surfaces.mcp import server as server_mod

    source = Path(server_mod.__file__).read_text(encoding="utf-8")
    for bad in ("â€", "آ±", "Â±"):
        assert bad not in source, f"mojibake {bad!r} in server.py"


def test_frame_cap_respected(sample_video: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHSKILL_RESPONSE_FRAME_CAP", "3")
    from watch_skill.config import reset_settings

    reset_settings()
    result = _call("watch_video", source=str(sample_video), budget=10)
    images = [c for c in result.content if c.type == "image"]
    assert len(images) <= 3


def test_the_tool_reference_documents_every_tool() -> None:
    """The reference opened with "All 37 tools" and documented 35.

    The count guard above only compares numbers, so a page can state the right
    total and still omit the tools it promises. This checks the headings
    against the registry instead.
    """
    import re
    from pathlib import Path

    async def _list():
        async with Client(mcp) as client:
            return {t.name for t in await client.list_tools()}

    registered = asyncio.run(_list())
    doc = (Path(__file__).resolve().parents[2] / "docs" / "tools" / "README.md")
    headings = set(re.findall(r"^#{2,4}\s+`?([a-z_]+)`?", doc.read_text(encoding="utf-8"), re.M))
    assert not registered - headings, (
        f"tools with no section in docs/tools/README.md: {sorted(registered - headings)}")


def test_the_handshake_reports_watch_skills_version_not_the_frameworks() -> None:
    """A client asking what it is connected to must be told about this server.

    FastMCP defaults `version` to its own, so the initialize handshake reported
    the framework's version — an MCP client, and anyone reading a bug report
    from one, saw 3.4.7 for a 1.3.0rc2 server. The registry entry declares the
    package version too, and the two disagreeing sends support conversations
    to the wrong place.
    """
    from watch_skill import __version__

    assert mcp.version == __version__


def _unwrap_error(res) -> dict[str, object]:
    import json

    parsed = json.loads(res.content[0].text)
    if isinstance(parsed, list):
        return json.loads(parsed[0])
    return parsed


def test_watch_video_forwards_quality_options_and_validates_times(
    monkeypatch,
) -> None:
    """watch_video passes resolution/timestamps/transcript_only/cloud_stt and validates times."""
    from types import SimpleNamespace

    captured: dict[str, object] = {}

    def _fake_watch(source: str, **kwargs):
        captured["source"] = source
        captured.update(kwargs)
        return SimpleNamespace(perception=SimpleNamespace(frames=[]))

    monkeypatch.setattr("watch_skill.watch.watch", _fake_watch)
    monkeypatch.setattr("watch_skill.index.index_watch_result", lambda _r: "vid-quality")
    monkeypatch.setattr("watch_skill.report.render_report", lambda _r: "report ok")

    ok_res = _call(
        "watch_video",
        source="demo.mp4",
        start="00:05",
        end="00:20",
        resolution=1024,
        timestamps="00:08, 00:12",
        transcript_only=True,
        cloud_stt=True,
    )
    ok_text = ok_res.content[0].text
    assert "video_id: vid-quality" in ok_text
    assert "report ok" in ok_text
    assert captured["source"] == "demo.mp4"
    assert captured["start_seconds"] == 5.0
    assert captured["end_seconds"] == 20.0
    assert captured["frame_width"] == 1024
    assert captured["cue_timestamps"] == [8.0, 12.0]
    assert captured["transcript_only"] is True
    assert captured["allow_cloud_stt"] is True

    bad_payload = _unwrap_error(
        _call("watch_video", source="demo.mp4", timestamps="not-a-timestamp")
    )
    assert bad_payload["error"] == "perceive.bad_window"
    assert bad_payload["fix"]


def test_get_moment_forwards_max_frames_and_returns_structured_errors(
    monkeypatch,
) -> None:
    """get_moment forwards max_frames and maps bad inputs to structured error JSON."""
    from types import SimpleNamespace

    seen: dict[str, object] = {}

    def _fake_moment(
        video: str,
        timestamp: float,
        window: float = 10.0,
        *,
        max_frames: int = 6,
    ):
        seen["video"] = video
        seen["timestamp"] = timestamp
        seen["window"] = window
        seen["max_frames"] = max_frames
        return SimpleNamespace(
            video_id=video,
            timestamp=timestamp,
            window=window,
            segments=[],
            ocr=[],
            frames=[],
        )

    monkeypatch.setattr("watch_skill.index.get_moment", _fake_moment)

    ok_res = _call("get_moment", video="vid-1", timestamp="01:10", window=8.0, max_frames=9)
    assert "Moment 01:10" in ok_res.content[0].text
    assert seen == {
        "video": "vid-1",
        "timestamp": 70.0,
        "window": 8.0,
        "max_frames": 9,
    }

    bad_ts = _unwrap_error(_call("get_moment", video="vid-1", timestamp="bad-time"))
    assert bad_ts["error"] == "index.invalid_timestamp"
    assert bad_ts["fix"]

    bad_mf = _unwrap_error(
        _call("get_moment", video="vid-1", timestamp="10", max_frames=99)
    )
    assert bad_mf["error"] == "index.invalid_max_frames"
    assert bad_mf["fix"]


def test_doctor_defaults_to_diagnostic_only(monkeypatch) -> None:
    from watch_skill.health.doctor import CheckResult, DoctorReport

    seen: dict[str, object] = {}

    def fake_run_doctor(*, fix: bool = False):
        seen["fix"] = fix
        return DoctorReport(checks=[CheckResult("ffmpeg", "ok", "present")])

    monkeypatch.setattr("watch_skill.health.doctor.run_doctor", fake_run_doctor)
    import json as _json

    out = _json.loads(_call("doctor").content[0].text)
    assert seen["fix"] is False
    assert out["ok"] is True


def test_new_v2_video_tools_end_to_end(sample_video: Path, tmp_path: Path, monkeypatch) -> None:
    import json as _json
    import shutil

    monkeypatch.setenv("WATCHSKILL_OCR_ENABLED", "false")
    monkeypatch.setenv("WATCHSKILL_LOCAL_WHISPER_ENABLED", "false")
    from watch_skill.config import reset_settings

    reset_settings()
    second = tmp_path / "second clip.mp4"
    shutil.copy2(sample_video, second)

    res1 = _call("watch_video", source=str(sample_video), budget=6)
    vid1 = res1.content[0].text.split("video_id: ", 1)[1].splitlines()[0].strip()

    # Copy with slight trailing byte difference so it becomes a distinct content revision.
    with second.open("ab") as fh:
        fh.write(b"\x00")
    res2 = _call("watch_video", source=str(second), budget=6)
    vid2 = res2.content[0].text.split("video_id: ", 1)[1].splitlines()[0].strip()

    info = _json.loads(_call("get_video_info", video_id=vid1).content[0].text)
    assert info["video_id"] == vid1
    assert info["resolution"]["width"] == 320
    assert info["freshness"]["state"] == "fresh"

    tl_page1 = _json.loads(_call("get_timeline", video_id=vid1, modalities=["frame"], limit=2).content[0].text)
    assert tl_page1["returned"] == 2
    assert tl_page1["has_more"] is True
    tl_page2 = _json.loads(
        _call("get_timeline", video_id=vid1, modalities=["frame"], limit=2, cursor=tl_page1["next_cursor"]).content[0].text
    )
    assert tl_page2["items"]

    summary = _json.loads(_call("summarize_video", video_id=vid1, detail="brief").content[0].text)
    assert summary["analysis_mode"] == "offline_index"
    assert summary["sections"]

    comparison = _json.loads(_call("compare_videos", video_ids=[vid1, vid2], criteria="resolution").content[0].text)
    assert comparison["video_ids"] == [vid1, vid2]
    assert comparison["report"]


def test_frame_images_limit_one_max_frames_parity_and_direct_idle_unload(
    tmp_path: Path, monkeypatch
) -> None:
    from PIL import Image as PILImage

    from watch_skill.surfaces.mcp import server as mcp_server

    imgs: list[str] = []
    for i in range(3):
        p = tmp_path / f"img_{i}.jpg"
        PILImage.new("RGB", (32, 32), (i * 40, 10, 10)).save(p)
        imgs.append(str(p))

    single = mcp_server._frame_images(imgs, cap=1)
    assert len(single) == 1
    assert Path(single[0].path) == Path(imgs[0])
    assert mcp_server._frame_images(imgs, cap=0) == []

    bad_ask_low = _unwrap_error(_call("ask_video", video="vid-1", question="q", max_frames=0))
    assert bad_ask_low["error"] == "index.invalid_max_frames"
    bad_ask_high = _unwrap_error(_call("ask_video", video="vid-1", question="q", max_frames=13))
    assert bad_ask_high["error"] == "index.invalid_max_frames"

    from types import SimpleNamespace

    monkeypatch.setattr(
        "watch_skill.index.get_moment",
        lambda video, ts, window=10.0, max_frames=6: SimpleNamespace(
            video_id=video,
            timestamp=ts,
            window=window,
            segments=[],
            ocr=[],
            frames=[{"frame_path": p, "timestamp": float(i)} for i, p in enumerate(imgs)],
        ),
    )
    moment_one = _call("get_moment", video="vid-1", timestamp="1.0", max_frames=1)
    assert len([c for c in moment_one.content if getattr(c, "type", "") == "image"]) == 1

    # Direct server idle reaper sweep releases cached models without live.db.
    from watch_skill.index import embeddings
    from watch_skill.perceive import ocr

    emb_released = False
    ocr_released = False

    def _fake_emb_release(idle: float) -> int:
        nonlocal emb_released
        emb_released = True
        return 1
    def _fake_ocr_release(idle: float) -> int:
        nonlocal ocr_released
        ocr_released = True
        return 1
    monkeypatch.setattr(embeddings, "release_models_if_idle", _fake_emb_release)
    monkeypatch.setattr(ocr, "release_engines_if_idle", _fake_ocr_release)
    assert mcp_server._sweep_idle_caches(0.0) >= 2
    assert emb_released and ocr_released


def test_r2_real_model_idle_unload_and_reload_lifecycle(tmp_path: Path) -> None:
    """Load real RapidOCR + FastEmbed in an isolated child process, sweep idle caches, and reload cleanly."""
    import json
    import os
    import subprocess
    import sys

    from PIL import Image, ImageDraw

    data_dir = tmp_path / "idle_data"
    # Reuse locally cached ONNX models when available so offline runs still exercise real weights.
    host_models = Path.home() / ".watch-skill" / "models"
    if host_models.is_dir():
        import shutil  # noqa: PLC0415

        shutil.copytree(host_models, data_dir / "models", dirs_exist_ok=True)

    img_path = tmp_path / "idle_sample.png"
    im = Image.new("RGB", (320, 120), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    draw.text((20, 40), "IDLE TEST 2026", fill=(0, 0, 0))
    im.save(img_path)

    script = f"""
import ctypes, gc, json, pathlib, sys
from ctypes import wintypes
from watch_skill import config
from watch_skill.index import embeddings
from watch_skill.perceive import ocr
from watch_skill.surfaces.mcp import server as mcp_server

def _rss_mb() -> float:
    if sys.platform == "win32":
        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return round(pmc.WorkingSetSize / (1024 * 1024), 2)
    import resource
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2)

config.reset_settings()
rss_before = _rss_mb()
emb_avail = embeddings.embed_texts(["hello watch skill"])
blocks1 = ocr.ocr_frame(pathlib.Path({str(img_path)!r}))
loaded_ocr = len(ocr._engines)
loaded_emb = len(embeddings._models)
rss_loaded = _rss_mb()

swept = mcp_server._sweep_idle_caches(0.0)
gc.collect()
after_ocr = len(ocr._engines)
after_emb = len(embeddings._models)
rss_after_sweep = _rss_mb()

# Reload cleanly for next query after idle unload
emb_reload = embeddings.embed_texts(["second query after sweep"])
blocks2 = ocr.ocr_frame(pathlib.Path({str(img_path)!r}))

print(json.dumps({{
    "rss_before_mb": rss_before,
    "rss_loaded_mb": rss_loaded,
    "rss_after_sweep_mb": rss_after_sweep,
    "emb_loaded": loaded_emb,
    "ocr_loaded": loaded_ocr,
    "swept": swept,
    "after_ocr": after_ocr,
    "after_emb": after_emb,
    "reloaded_ocr": len(ocr._engines),
    "reloaded_emb": len(embeddings._models),
    "ocr_text_1": [b.text for b in blocks1],
    "ocr_text_2": [b.text for b in blocks2],
    "emb_dim_1": len(emb_avail[0]) if emb_avail else 0,
    "emb_dim_2": len(emb_reload[0]) if emb_reload else 0,
}}))
"""
    env = os.environ.copy()
    env["WATCHSKILL_DATA_DIR"] = str(data_dir)
    if host_models.is_dir():
        env["WATCHSKILL_OFFLINE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, f"child exited {proc.returncode}: {proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ocr_loaded"] >= 1
    assert payload["swept"] >= 1
    assert payload["after_ocr"] == 0
    assert payload["after_emb"] == 0
    assert payload["reloaded_ocr"] >= 1
    assert payload["rss_loaded_mb"] >= payload["rss_before_mb"]
    assert any("IDLE" in t or "2026" in t for t in payload["ocr_text_2"])
    if payload["emb_loaded"] >= 1:
        assert payload["emb_dim_1"] == 384
        assert payload["emb_dim_2"] == 384
        assert payload["reloaded_emb"] >= 1


def test_r3_mcp_cli_rest_timeline_wire_payloads_stay_within_32k_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-A05: Actual MCP, CLI --json, and REST timeline wire payloads never exceed 32768 UTF-8 bytes."""
    import json

    from fastapi.testclient import TestClient
    from PIL import Image
    from typer.testing import CliRunner

    from watch_skill import config
    from watch_skill.acquire import AcquireResult
    from watch_skill.acquire.sources import SourceKind
    from watch_skill.index.db import connect
    from watch_skill.index.store import index_watch_result, set_scene_description
    from watch_skill.perceive.types import Frame, PerceptionResult, VideoMetadata
    from watch_skill.surfaces.api.app import create_app
    from watch_skill.surfaces.cli.main import app as cli_app
    from watch_skill.surfaces.mcp import server as mcp_server
    from watch_skill.transcribe.types import Segment, Transcript
    from watch_skill.watch import WatchResult

    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "tl_wire_data"))
    monkeypatch.setenv("WATCHSKILL_OFFLINE", "1")
    config.reset_settings()

    vid_file = tmp_path / "wire.mp4"
    vid_file.write_bytes(b"wire_cap_video")
    frame_img = tmp_path / "wire_f0.jpg"
    Image.new("RGB", (32, 32), (10, 20, 30)).save(frame_img)

    # Fill near-boundary multi-item records + oversized Unicode transcript & scene description
    segs = [
        Segment(float(i), float(i) + 0.8, f"seg_{i:02d}_" + ("éあ中" * 350))
        for i in range(6)
    ]
    segs.append(Segment(10.0, 15.0, "TAIL_UNI_" + ("🚀日本語TiếngViệt" * 2800)))
    res = WatchResult(
        acquisition=AcquireResult(source=str(vid_file), kind=SourceKind.LOCAL_FILE, video_path=vid_file, acquirer="local"),
        metadata=VideoMetadata(duration_seconds=20.0, width=320, height=180, fps=10.0, codec="h264", has_audio=True, size_bytes=14),
        perception=PerceptionResult(
            source=str(vid_file),
            metadata=VideoMetadata(duration_seconds=20.0, width=320, height=180, fps=10.0, codec="h264", has_audio=True, size_bytes=14),
            frames=[Frame(index=0, timestamp_seconds=0.5, path=frame_img, scene_id=0, phash="0", reason="scene-start")],
            scene_count=1, candidate_count=1, deduped_count=0, engine="uniform",
        ),
        transcript=Transcript(segments=segs, source="captions"),
        work_dir=tmp_path,
    )
    vid = index_watch_result(res, describe_scenes=False)
    scene_big = "SCENE_DESC_" + ("こんにちは🌟" * 3200)
    conn = connect()
    try:
        scene_row = conn.execute("SELECT id FROM scenes WHERE video_id = ? LIMIT 1", (vid,)).fetchone()
        assert scene_row is not None
        set_scene_description(conn, int(scene_row["id"]), scene_big)
        conn.commit()
    finally:
        conn.close()

    # 1. MCP wire tool loop (reconstruct full transcript & scene without losing content)
    cursor: str | None = None
    reconstructed_seg = ""
    reconstructed_scene = ""
    pages = 0
    while True:
        raw_mcp = mcp_server.get_timeline(vid, modalities=["transcript", "scene"], limit=200, cursor=cursor)
        assert isinstance(raw_mcp, str)
        assert len(raw_mcp.encode("utf-8")) <= 32768, (
            f"MCP page {pages} exceeded 32768 UTF-8 bytes: {len(raw_mcp.encode('utf-8'))}"
        )
        obj = json.loads(raw_mcp)
        pages += 1
        assert pages <= 40, "infinite pagination loop"
        for it in obj["items"]:
            if it["modality"] == "transcript" and str(it["text"]).startswith("TAIL_UNI_") or (
                it["modality"] == "transcript" and it["timestamp"] == 10.0
            ):
                reconstructed_seg += it["text"]
            if it["modality"] == "scene":
                reconstructed_scene += it.get("description") or ""
        if not obj["has_more"]:
            break
        cursor = obj["next_cursor"]
        assert cursor
    assert reconstructed_seg == segs[-1].text
    assert reconstructed_scene == scene_big

    # 2. CLI `--json` wire output stays <= 32768 bytes on every page
    runner = CliRunner()
    cli_cursor: str | None = None
    cli_pages = 0
    while True:
        args = ["timeline", vid, "--modality", "transcript", "--modality", "scene", "--limit", "200", "--json"]
        if cli_cursor:
            args.extend(["--cursor", cli_cursor])
        r_cli = runner.invoke(cli_app, args)
        assert r_cli.exit_code == 0, r_cli.output
        assert len(r_cli.stdout.encode("utf-8")) <= 32768, (
            f"CLI page {cli_pages} exceeded 32768 UTF-8 bytes: {len(r_cli.stdout.encode('utf-8'))}"
        )
        cli_obj = json.loads(r_cli.stdout)
        cli_pages += 1
        assert cli_pages <= 40
        if not cli_obj["data"]["has_more"]:
            break
        cli_cursor = cli_obj["data"]["next_cursor"]

    # 3. REST wire output stays <= 32768 bytes on every page
    api_client = TestClient(create_app())
    rest_cursor: str | None = None
    rest_pages = 0
    while True:
        params: dict[str, object] = {"modalities": ["transcript", "scene"], "limit": 200}
        if rest_cursor:
            params["cursor"] = rest_cursor
        r_rest = api_client.get(f"/v1/videos/{vid}/timeline", params=params)
        assert r_rest.status_code == 200
        assert len(r_rest.content) <= 32768, f"REST page {rest_pages} exceeded 32768 bytes: {len(r_rest.content)}"
        rest_obj = r_rest.json()
        rest_pages += 1
        assert rest_pages <= 40
        if not rest_obj["has_more"]:
            break
        rest_cursor = rest_obj["next_cursor"]



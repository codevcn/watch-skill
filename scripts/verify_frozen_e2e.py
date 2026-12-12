"""Unified frozen executable verification runner for both CI and local release gates.

Exercises the exact model-enabled offline pipeline on ``watch-skill.exe``:
  1. CLI metadata commands & exact 23-tool FastMCP stdio handshake
  2. Spoken audio (Windows SAPI / platform TTS) + crisp on-screen text fixture
  3. Offline ``watch`` (OCR ON + CPU Whisper + FastEmbed), ``info``, ``timeline``,
     ``summarize``, ``ask``, and ``moment`` CLI flows
  4. Frozen MCP ``ask_video`` + ``get_moment`` (verifying real ``ImageContent``)
  5. Frozen REST API ``/health``, ``/openapi.json``, ``/v1/ask``, ``/v1/videos/{id}/moment``,
     plus non-loopback bind refusal without bearer token
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

EXPECTED_23_TOOLS = {
    "watch_video", "ask_video", "get_moment", "get_video_info", "get_timeline",
    "summarize_video", "compare_videos", "search_videos", "list_videos",
    "watch_batch", "generate_viewer", "extract_chapters", "extract_bug_report",
    "analyze_hook", "library_synthesize", "library_overview", "report_mistake",
    "stats", "check_source", "execution_plan", "get_status", "cancel_job", "doctor",
}


def provision_models(models_data_dir: Path, hf_home: Path) -> dict[str, Any]:
    """Explicit online preparation step: cache tiny Whisper, default RapidOCR, and FastEmbed."""
    from watch_skill.config import reset_settings
    from watch_skill.index import embeddings
    from watch_skill.perceive import ocr

    models_data_dir.mkdir(parents=True, exist_ok=True)
    hf_home.mkdir(parents=True, exist_ok=True)
    os.environ["WATCHSKILL_DATA_DIR"] = str(models_data_dir)
    os.environ["HF_HOME"] = str(hf_home)
    os.environ["HF_HUB_CACHE"] = str(hf_home / "hub")
    os.environ["WATCHSKILL_OFFLINE"] = "0"
    os.environ["WATCHSKILL_WHISPER_MODEL"] = "tiny"
    os.environ["WATCHSKILL_WHISPER_DEVICE"] = "cpu"
    reset_settings()

    from faster_whisper import WhisperModel

    WhisperModel("tiny", device="cpu", compute_type="int8")
    ocr._build_engine("default")
    emb_model = embeddings._get_model(embeddings.MODEL_NAME)
    assert emb_model is not None, "FastEmbed model provisioning failed"
    return {
        "hf_hub_cache": str(hf_home / "hub"),
        "ocr_models": sorted(p.name for p in (models_data_dir / "models" / "ocr").glob("*.onnx")),
        "fastembed_present": (models_data_dir / "models" / "fastembed").is_dir(),
    }


def build_speech_text_fixture(out_dir: Path) -> Path:
    """Synthesize a rights-cleared speech + legible high-contrast text video clip."""
    from make_speech_fixture import build as build_speech
    from PIL import Image, ImageDraw, ImageFont

    from watch_skill.health.binaries import require_binary

    ffmpeg = str(require_binary("ffmpeg"))
    manifest = build_speech(out_dir, name="e2e_speech")
    wav_path = out_dir / str(manifest["audio"])

    frame_seq = out_dir / "frames_src"
    frame_seq.mkdir(parents=True, exist_ok=True)
    head = ImageFont.load_default(size=60)
    sub = ImageFont.load_default(size=42)
    slides = [
        (4, "CHECKOUT ERROR 502", "Total: $125.00"),
        (4, "SERVER TIMEOUT 502", "Retry checkout page"),
        (4, "PAGE LOADED OK", "Order confirmed now"),
    ]
    fps = 4
    idx = 0
    for dur, headline, subline in slides:
        for _ in range(dur * fps):
            idx += 1
            img = Image.new("RGB", (960, 540), "#FFFFFF")
            draw = ImageDraw.Draw(img)
            draw.text((70, 140), headline, fill="#111111", font=head)
            draw.text((70, 260), subline, fill="#111111", font=sub)
            img.save(frame_seq / f"f_{idx:04d}.png")

    clip = out_dir / "speech_text_e2e.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            "-framerate", str(fps), "-i", str(frame_seq / "f_%04d.png"),
            "-i", str(wav_path),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(clip),
        ],
        check=True,
        capture_output=True,
        timeout=180,
    )
    return clip


def _stage_models_into_isolated_data(src_models_dir: Path, dst_data_dir: Path) -> None:
    """Copy pre-cached OCR & FastEmbed assets into isolated E2E data dir for strict offline runs."""
    src_models = src_models_dir / "models"
    if not src_models.is_dir():
        raise FileNotFoundError(
            f"Pre-cached OCR/FastEmbed models missing under {src_models}; run with --provision-models first"
        )
    shutil.copytree(src_models, dst_data_dir / "models", dirs_exist_ok=True)


async def _verify_mcp_stdio(exe: Path, env: dict[str, str], vid: str) -> dict[str, Any]:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    async with Client(StdioTransport(command=str(exe), args=["serve"], env=env)) as client:
        tools = await client.list_tools()
        by_name = {t.name: t for t in tools}
        assert len(tools) == 23, f"expected 23 MCP tools, got {len(tools)}"
        assert set(by_name) == EXPECTED_23_TOOLS, f"tool mismatch: {set(by_name) ^ EXPECTED_23_TOOLS}"
        wv = set(by_name["watch_video"].inputSchema.get("properties", {}).keys())
        for k in ("resolution", "timestamps", "transcript_only", "cloud_stt"):
            assert k in wv, f"missing {k} in watch_video schema"
        gm = set(by_name["get_moment"].inputSchema.get("properties", {}).keys())
        assert "max_frames" in gm, "missing max_frames in get_moment schema"

        tl_res = await client.call_tool("get_timeline", {"video_id": vid})
        tl_texts = [c.text for c in tl_res.content if getattr(c, "type", None) == "text"]
        assert tl_texts, "MCP get_timeline returned no text"
        tl_wire_bytes = len(tl_texts[0].encode("utf-8"))
        assert tl_wire_bytes <= 32768, f"MCP get_timeline exceeded 32 KiB limit: {tl_wire_bytes}"

        ask_res = await client.call_tool("ask_video", {"video": vid, "question": "What happened with checkout or error?"})
        ask_texts = [c.text for c in ask_res.content if getattr(c, "type", None) == "text"]
        assert ask_texts and ask_texts[0].strip(), "MCP ask_video returned empty text"

        mom_res = await client.call_tool("get_moment", {"video": vid, "timestamp": "4", "max_frames": 2})
        img_items = [c for c in mom_res.content if getattr(c, "type", None) == "image"]
        assert img_items, "MCP get_moment returned zero ImageContent items"

        return {
            "tools_count": len(tools),
            "tools_sorted": sorted(by_name),
            "timeline_wire_bytes": tl_wire_bytes,
            "mcp_moment_images": len(img_items),
        }


def run_frozen_e2e(
    exe: Path,
    *,
    models_cache_dir: Path,
    hf_home: Path,
    do_provision: bool,
) -> dict[str, Any]:
    exe = exe.resolve()
    if not exe.is_file():
        raise FileNotFoundError(f"watch-skill executable not found: {exe}")

    provision_info: dict[str, Any] = {}
    if do_provision:
        provision_info = provision_models(models_cache_dir, hf_home)

    expected_ver = ""
    try:
        import tomllib

        expected_ver = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    except Exception:
        pass

    ver = subprocess.check_output([str(exe), "--version"], text=True, timeout=30).strip()
    if expected_ver and ver != expected_ver:
        raise AssertionError(f"version mismatch: expected {expected_ver!r}, got {ver!r}")
    for args in (["--help"], ["doctor", "--json"], ["config", "list", "--json"], ["update", "--help"], ["serve", "--help"]):
        cp = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=60)
        assert cp.returncode == 0, f"{args} failed: {cp.stderr[-400:]}"

    with tempfile.TemporaryDirectory(prefix="ws-frozen-e2e-") as td:
        tp = Path(td)
        data_dir = tp / "data"
        data_dir.mkdir(parents=True)
        _stage_models_into_isolated_data(models_cache_dir, data_dir)

        empty_env = tp / "empty.env"
        empty_env.write_text("", encoding="utf-8")
        clip = build_speech_text_fixture(tp / "fixture")

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["WATCHSKILL_DATA_DIR"] = str(data_dir)
        env["WATCHSKILL_GLOBAL_ENV_FILE"] = str(empty_env)
        env["WATCHSKILL_OFFLINE"] = "1"
        env["WATCHSKILL_WHISPER_MODEL"] = "tiny"
        env["WATCHSKILL_WHISPER_DEVICE"] = "cpu"
        env["HF_HOME"] = str(hf_home)
        env["HF_HUB_CACHE"] = str(hf_home / "hub")
        for k in list(env):
            if k.endswith("_API_KEY"):
                env.pop(k, None)

        # Fail closed when binding non-loopback host without bearer token.
        bad_bind = subprocess.run(
            [str(exe), "api", "--host", "0.0.0.0", "--port", "18748"],
            cwd=td,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert bad_bind.returncode != 0, "non-loopback API bind without bearer token unexpectedly succeeded"

        # Watch with OCR + CPU Whisper + FastEmbed enabled strictly offline.
        watch_raw = subprocess.check_output(
            [str(exe), "watch", str(clip), "--max-frames", "6", "--resolution", "640", "--json"],
            cwd=td,
            env=env,
            text=True,
            timeout=300,
        )
        assert len(watch_raw.encode("utf-8")) <= 32768
        watch_json = json.loads(watch_raw)
        assert watch_json["ok"] is True
        vid = watch_json["video_id"]
        ev_list = watch_json.get("evidence") or []
        tr_texts = [e.get("text", "") for e in ev_list if e.get("type") == "transcript"]
        ocr_texts = [e.get("text", "") for e in ev_list if e.get("type") == "ocr"]
        assert tr_texts and any(
            w in " ".join(tr_texts).lower() for w in ("checkout", "total", "server", "error", "five", "page")
        ), f"CPU Whisper failed to transcribe speech fixture offline: {tr_texts}"
        assert ocr_texts and any(
            w in " ".join(ocr_texts).upper() for w in ("CHECKOUT", "ERROR", "502", "125", "PAGE")
        ), f"RapidOCR failed to recognize text fixture offline: {ocr_texts}"

        cli_results: dict[str, Any] = {}
        for name, cmd_args in (
            ("info", ["info", vid, "--json"]),
            ("timeline", ["timeline", vid, "--json"]),
            ("summarize", ["summarize", vid, "--json"]),
            ("ask", ["ask", vid, "What error code or checkout total appears?", "--json"]),
            ("moment", ["moment", vid, "4", "--max-frames", "2", "--json"]),
        ):
            raw = subprocess.check_output([str(exe), *cmd_args], cwd=td, env=env, text=True, timeout=180)
            payload = json.loads(raw)
            assert payload["ok"] is True, f"frozen CLI {name} failed: {payload}"
            cli_results[name] = {"wire_bytes": len(raw.encode("utf-8"))}

        mcp_res = asyncio.run(_verify_mcp_stdio(exe, env, vid))

        # Verify frozen REST API offline on loopback.
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        api_proc = subprocess.Popen(
            [str(exe), "api", "--host", "127.0.0.1", "--port", str(port)],
            cwd=td,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        rest_res: dict[str, Any] = {}
        try:
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                        assert r.status == 200
                        health_body = json.loads(r.read().decode("utf-8"))
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/openapi.json", timeout=2) as r2:
                        assert r2.status == 200
                        openapi_body = json.loads(r2.read().decode("utf-8"))
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/v1/videos/{vid}/moment?timestamp=4&max_frames=2&inline_frames=1",
                        timeout=10,
                    ) as r3:
                        assert r3.status == 200
                        mom_body = json.loads(r3.read().decode("utf-8"))
                    assert mom_body["frames"] and mom_body["frames"][0].get("base64")
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/v1/ask",
                        data=json.dumps({"video": vid, "question": "checkout error 502"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=20) as r4:
                        assert r4.status == 200
                        ask_body = json.loads(r4.read().decode("utf-8"))
                    rest_res = {
                        "health": health_body,
                        "openapi_paths_count": len(openapi_body.get("paths", {})),
                        "moment_inline_b64_len": len(mom_body["frames"][0]["base64"]),
                        "ask_hits_count": len(ask_body.get("hits", [])),
                    }
                    break
                except Exception:
                    time.sleep(0.3)
            else:
                raise AssertionError("Frozen REST API did not answer within timeout")
        finally:
            api_proc.terminate()
            api_proc.wait(timeout=10)

        return {
            "exe": str(exe),
            "version": ver,
            "video_id": vid,
            "provision_info": provision_info,
            "transcript_lines": len(tr_texts),
            "ocr_lines": len(ocr_texts),
            "cli_results": cli_results,
            "mcp": mcp_res,
            "rest": rest_res,
            "non_loopback_no_token_rc": bad_bind.returncode,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True, help="Path to watch-skill.exe")
    parser.add_argument(
        "--models-cache-dir",
        type=Path,
        default=Path.home() / ".watch-skill",
        help="Directory holding cached OCR & FastEmbed models",
    )
    parser.add_argument(
        "--hf-home",
        type=Path,
        default=Path(os.environ.get("HF_HOME", str(Path.home() / ".cache" / "huggingface"))),
        help="HuggingFace cache root holding faster-whisper-tiny",
    )
    parser.add_argument(
        "--provision-models",
        action="store_true",
        help="Explicitly prepare/download Whisper, RapidOCR, and FastEmbed caches before offline run",
    )
    parser.add_argument(
        "--skip-provision",
        action="store_true",
        help="Require models already cached without network access",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON report path")
    args = parser.parse_args(argv)

    report = run_frozen_e2e(
        args.exe,
        models_cache_dir=args.models_cache_dir,
        hf_home=args.hf_home,
        do_provision=bool(args.provision_models and not args.skip_provision),
    )
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered, encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

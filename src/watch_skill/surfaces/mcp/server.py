"""Watch Skill MCP server (FastMCP): stdio by default, streamable HTTP with --http.

Tools return text + image content blocks, capped at ``response_frame_cap``
images per response — retrieval is designed to make more unnecessary.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Literal

import anyio
from fastmcp import Context, FastMCP
from fastmcp.utilities.types import Image

from watch_skill import __version__
from watch_skill.config import get_settings
from watch_skill.errors import WatchSkillError
from watch_skill.health.binaries import prepend_bin_dir_to_path
from watch_skill.perceive.budget import (
    format_time,
    parse_moment_args,
    parse_watch_times,
)

mcp = FastMCP(
    name="watch-skill",
    # Without this the handshake reports FastMCP's version, so a client asking
    # what it is connected to is told about the framework rather than the
    # server. The MCP Registry entry declares this same version, and the two
    # disagreeing is what makes a support conversation start from the wrong
    # place.
    version=__version__,
    instructions=(
        "AI Video Analysis Engine. Use watch_video to analyze + index any video "
        "source (URL, stream, or local file); get_video_info inspects metadata and "
        "coverage; get_timeline reads paginated transcript/ocr/scene/frame history; "
        "summarize_video builds a structured chronological summary; compare_videos "
        "compares 2-5 indexed videos; ask_video answers targeted follow-ups; "
        "get_moment inspects dense frames around one timestamp. Errors carry "
        "{error, message, fix} — act on `fix`."
    ),
)


def _error_payload(exc: WatchSkillError) -> str:
    return json.dumps(exc.to_dict(), ensure_ascii=False, indent=2)


class _BufferedImage(Image):
    """FastMCP Image with bytes read under ``artifact_read_lease`` while keeping ``.path``."""

    def __init__(self, p: Path, raw_bytes: bytes, fmt: str) -> None:
        super().__init__(data=raw_bytes, format=fmt)
        self.path = self._get_expanded_path(p)

    def _get_data(self) -> str:
        if self.data is not None:
            return base64.b64encode(self.data).decode()
        return super()._get_data()


def _frame_images(frame_paths: list[str], cap: int | None = None) -> list[Image]:
    from watch_skill.health.storage import artifact_read_lease

    limit = cap if cap is not None else get_settings().response_frame_cap
    if limit <= 0:
        return []
    candidate_paths = [Path(p) for p in frame_paths]
    refs = list(dict.fromkeys([p.parent.name for p in candidate_paths if p.parent.name]))
    with artifact_read_lease(refs, purpose="mcp_frame_read"):
        paths = [p for p in candidate_paths if p.is_file()]
        if len(paths) > limit:  # even-sample, first + last kept
            if limit == 1:
                paths = [paths[0]]
            else:
                idx = [round(i * (len(paths) - 1) / (limit - 1)) for i in range(limit)]
                paths = [paths[i] for i in dict.fromkeys(idx)]
        buffered: list[Image] = []
        for p in paths:
            ext = p.suffix.lstrip(".").lower() or "jpeg"
            fmt = "jpeg" if ext == "jpg" else ext
            buffered.append(_BufferedImage(p, p.read_bytes(), fmt))
        return buffered


def _run_watch(
    source: str,
    start_seconds: float | None,
    end_seconds: float | None,
    budget: int | None,
    progress_cb,
    *,
    resolution: int | None = None,
    cues: list[float] | None = None,
    transcript_only: bool = False,
    cloud_stt: bool | None = None,
    outer_lease: Any = None,
) -> tuple[str, Any]:
    """The synchronous watch+index pipeline shared by all four surfaces."""
    from watch_skill.watch import watch_and_index

    result = watch_and_index(
        source,
        start_seconds=start_seconds,
        end_seconds=end_seconds,
        max_frames=budget,
        frame_width=resolution,
        cue_timestamps=cues,
        transcript_only=transcript_only,
        allow_cloud_stt=cloud_stt,
        on_progress=progress_cb,
    )
    assert result.video_id is not None
    if outer_lease is not None:
        outer_lease.protect(result.video_id, source)
    return result.video_id, result


def _maybe_ui(video_id: str) -> list[Any]:
    """The inline viewer page, when the operator has it switched on.

    Off by default: it is a sizeable block, only some clients render it, and
    the ones that don't would otherwise be handed a page they cannot use.
    """
    if not get_settings().mcp_inline_ui:
        return []
    from watch_skill.surfaces.mcp.ui import video_ui

    block = video_ui(video_id)
    return [block] if block else []


def _watch_response(video_id: str, result: Any, question: str | None) -> list[Any]:
    from watch_skill.health.storage import artifact_read_lease, require_consistent_reader_lease
    from watch_skill.report import render_report

    header = f"video_id: {video_id}\n"
    if question:
        header += f"question (answer it from the frames + transcript below): {question}\n"
    frames = [str(f.path) for f in (result.perception.frames if result.perception else [])]
    read_refs = [video_id]
    if getattr(result, "work_dir", None):
        read_refs.append(Path(result.work_dir).name)
    # Text first, always: it is the answer. The UI block is an enhancement a
    # client may ignore, never the thing the answer lives in.
    with artifact_read_lease(read_refs, purpose="mcp_watch_response"):
        require_consistent_reader_lease(video_id, *read_refs)
        return [
            header + render_report(result),
            *_frame_images(frames),
            *_maybe_ui(video_id),
        ]


@mcp.tool(output_schema=None)
async def watch_video(
    source: str,
    question: str | None = None,
    start: str | None = None,
    end: str | None = None,
    budget: int | None = None,
    background: bool = False,
    resolution: int | None = None,
    timestamps: str | None = None,
    transcript_only: bool = False,
    cloud_stt: bool | None = None,
    ctx: Context | None = None,
) -> list[Any]:
    """FIRST LOOK at any video — use when given a video you have NOT analyzed
    yet. Accepts any URL yt-dlp supports (1800+ sites), direct media URLs,
    HLS/DASH manifests, and local file paths. Downloads, extracts scene-aware
    deduplicated frames, OCRs them, transcribes (captions first, then local
    whisper), and INDEXES everything. Returns a report + key frames as
    images. For follow-ups about the same video call ask_video — never
    re-watch. start/end (SS, MM:SS, HH:MM:SS) zoom into a section with denser
    sampling; budget caps frame count; resolution (e.g. 1024) increases
    frame clarity for dense UI/code; timestamps pins frames at comma-separated
    moments; transcript_only skips frame extraction; cloud_stt explicitly opts
    in/out of cloud STT. Long video or strict client timeout? Pass
    background=true for an instant job_id, then poll get_status."""
    from watch_skill import jobs

    try:
        start_seconds, end_seconds, cues = parse_watch_times(start, end, timestamps)
    except WatchSkillError as exc:
        return [_error_payload(exc)]

    if background:
        # Durable: the id outlives this process, so a client that reconnects
        # after a restart can still collect the result.
        durable = jobs.submit_and_run(
            "watch",
            {
                "source": source,
                "start": start,
                "end": end,
                "budget": budget,
                "resolution": resolution,
                "timestamps": timestamps,
                "transcript_only": transcript_only,
                "cloud_stt": cloud_stt,
            },
            idempotency_key=(
                f"watch:{source}:{start}:{end}:{budget}:{resolution}:"
                f"{timestamps}:{transcript_only}:{cloud_stt}"
            ),
        )
        return [
            f"started background watch: job_id `{durable.job_id}`\n"
            f"Poll get_status('{durable.job_id}') every few seconds; when done "
            "it returns the video_id for ask_video. The job survives a server "
            "restart, and cancel_job stops it."
        ]

    from watch_skill.health.storage import artifact_read_lease

    with artifact_read_lease(
        [source], purpose="mcp_watch_pipeline", lease_kind="write_pipeline"
    ) as outer_watch_lease:
        job = jobs.start_job(
            "watch",
            lambda progress: _run_watch(
                source,
                start_seconds,
                end_seconds,
                budget,
                progress,
                resolution=resolution,
                cues=cues,
                transcript_only=transcript_only,
                cloud_stt=cloud_stt,
                outer_lease=outer_watch_lease,
            ),
        )
        while job.status == "running":
            if ctx is not None:
                try:
                    await ctx.report_progress(job.progress, total=1.0, message=job.phase)
                except Exception:
                    pass  # client may not support progress notifications
            await anyio.sleep(1.5)
        if job.status == "failed":
            return [json.dumps(job.error, ensure_ascii=False, indent=2)]
        video_id, result = job.result
        return _watch_response(video_id, result, question)


@mcp.tool
def get_status(job_id: str) -> str:
    """Check a background job started with watch_video(background=true).
    Returns state/stage/progress; when it succeeds it includes the video_id to
    use with ask_video. Poll every few seconds, not in a tight loop.

    Durable job ids survive a server restart. In-process ids (from an older
    session) do not, and say so."""
    from watch_skill import jobs

    try:
        job = jobs.get(job_id)
    except WatchSkillError:
        # Fall back to the in-process table so ids handed out by an older
        # build keep resolving for the life of this process.
        try:
            legacy = jobs.get_job(job_id)
        except WatchSkillError as exc:
            return _error_payload(exc)
        payload = legacy.to_dict()
        if legacy.status == "done" and legacy.result:
            video_id, result = legacy.result
            payload["video_id"] = video_id
            payload["next"] = f"ask_video('{video_id}', <your question>)"
            payload["transcript_source"] = result.transcript.source
        return json.dumps(payload, ensure_ascii=False, indent=2)

    payload = job.to_dict()
    payload["durable"] = True
    if job.state.value == "succeeded" and job.result_kind == "video_id":
        payload["video_id"] = job.result_ref
        payload["next"] = f"ask_video('{job.result_ref}', <your question>)"
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool
def cancel_job(job_id: str) -> str:
    """Stop a durable background job.

    A queued job stops immediately. A running one is asked to stop and
    acknowledges at its next stage checkpoint, so cancellation is real rather
    than a flag nobody reads — partial work is discarded, not half-committed."""
    from watch_skill import jobs

    try:
        job = jobs.cancel(job_id)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return json.dumps(job.to_dict(), ensure_ascii=False, indent=2)


@mcp.tool(output_schema=None)
def ask_video(
    video: str,
    question: str,
    max_frames: int = 6,
    include_frames: bool | None = None,
    verify: bool | None = None,
) -> list[Any]:
    """ANY follow-up question about a video you (or anyone) already watched —
    ALWAYS prefer this over re-running watch_video: the self-healing answer
    engine retrieves from the persistent index, scores its own confidence,
    escalates (dense re-sampling, zoom-crop re-OCR, stronger model) when
    unsure, and states plainly when the video does not clearly show the
    answer — it never guesses. Responses are TEXT-FIRST with timestamps
    (near-zero image tokens); frames attach only when include_frames=true or
    the engine could not verify and you should look yourself. Accepts a
    video_id or the original source URL/path. Works across sessions."""
    from watch_skill.answer import answer_question
    from watch_skill.health.storage import artifact_read_lease
    from watch_skill.perceive.budget import validate_max_frames

    try:
        valid_cap = validate_max_frames(max_frames)
        with artifact_read_lease([video], purpose="mcp_ask_video"):
            answer = answer_question(
                video, question, include_frames=include_frames, verify=verify
            )
            meta = [f"confidence: {answer.confidence:.2f}", f"verified: {str(answer.verified).lower()}"]
            if answer.cached:
                meta.append("cached: true")
            if answer.escalations_used:
                meta.append(f"escalations_used: {', '.join(answer.escalations_used)}")
            if answer.budget_stopped:
                meta.append("stopped at the per-question token budget")
            if answer.deadline_stopped:
                meta.append(
                    "stopped at the per-question time budget — rerun with a larger "
                    "WATCHSKILL_ANSWER_DEADLINE_SECONDS if you want the full ladder"
                )
            lines = [
                answer.text,
                "",
                f"({' | '.join(meta)})",
                f"~{answer.tokens_saved_estimate} tokens saved vs raw-frame injection",
            ]
            if answer.frames:
                lines.insert(-1, "Evidence frames attached (look for yourself).")
                return ["\n".join(lines), *_frame_images(answer.frames, cap=valid_cap)]
            return ["\n".join(lines)]
    except WatchSkillError as exc:
        return [_error_payload(exc)]


@mcp.tool
def report_mistake(
    video: str,
    question: str,
    wrong_answer: str,
    correction: str,
    session_id: str | None = None,
) -> str:
    """The answer to a video question turned out WRONG? Report it here with
    the correction — Watch Skill learns from it locally (nothing uploaded):
    the mistake is classified, stored as a lesson, injected into future
    similar questions, and where possible the original question is re-asked
    immediately to confirm the lesson works. Do this whenever the user
    corrects a video answer; it makes every later answer better."""
    from watch_skill.lessons import report_mistake as report

    try:
        outcome = report(
            video, question, wrong_answer, correction,
            agent="mcp", session_id=session_id,
        )
    except WatchSkillError as exc:
        return _error_payload(exc)
    return json.dumps(outcome, ensure_ascii=False, indent=2)


@mcp.tool
def stats(disk: bool = False, top: int = 10) -> str:
    """Lifetime token-savings meter and optional full data-dir disk inventory."""
    from watch_skill.answer.cache import lifetime_stats

    data = lifetime_stats()
    lines = [
        f"answers served: {data['answers_count']}",
        f"tokens saved: ~{data['tokens_saved_total']:,} vs raw-frame injection",
    ]
    if data.get("library_answers_count"):
        lines += [
            f"library syntheses: {data['library_answers_count']}",
            f"library tokens saved: ~{data['library_tokens_saved']:,}",
        ]
    if disk:
        from watch_skill.index.usage import full_storage_usage, index_usage, render_usage

        usage = index_usage(top=top if top > 0 else None)
        storage = full_storage_usage()
        lines += ["", render_usage(usage, storage=storage)]
    return "\n".join(lines)


@mcp.tool(output_schema=None)
def get_moment(
    video: str,
    timestamp: str,
    window: float = 10.0,
    max_frames: int = 6,
) -> list[Any]:
    """Zoom into ONE SPECIFIC MOMENT of an indexed video — use when the user
    names a timestamp ("what happens at 2:30?") or when an ask_video hit
    needs more surrounding detail. Returns dense frames + transcript + OCR
    within `window` seconds (0.5-120.0) around `timestamp` (SS, MM:SS, or
    HH:MM:SS), capped at `max_frames` (1-12). For a broad question about the
    whole video, use ask_video instead."""
    from watch_skill.health.storage import artifact_read_lease
    from watch_skill.index import get_moment as moment
    from watch_skill.perceive.budget import validate_max_frames

    try:
        valid_cap = validate_max_frames(max_frames)
        ts, valid_window = parse_moment_args(timestamp, window)
        with artifact_read_lease([video], purpose="mcp_moment_frames"):
            ctx = moment(video, ts, window=valid_window, max_frames=valid_cap)
            lines = [f"# Moment {format_time(ctx.timestamp)} ±{ctx.window / 2:.0f}s of {ctx.video_id}", ""]
            if ctx.segments:
                lines.append("Transcript:")
                lines += [f"- [{format_time(s['start'])}] {s['text']}" for s in ctx.segments]
            if ctx.ocr:
                lines.append("On-screen text (OCR):")
                lines += [f"- [{format_time(o['timestamp'])}] {o['text']}" for o in ctx.ocr]
            lines.append("Frames:")
            lines += [f"- t={format_time(f['timestamp'])}: `{f['frame_path']}`" for f in ctx.frames]
            return [
                "\n".join(lines),
                *_frame_images([f["frame_path"] for f in ctx.frames], cap=valid_cap),
            ]
    except WatchSkillError as exc:
        return [_error_payload(exc)]


@mcp.tool
def search_videos(query: str) -> str:
    """Find something across EVERY video ever watched, when you don't know
    which video contains it ("which video mentioned X?"). Hybrid keyword +
    semantic search; Arabic and other scripts are matched with proper
    normalization. Returns videos with timestamped evidence — follow up with
    ask_video or get_moment on a hit. For a question about one known video,
    use ask_video directly."""
    from watch_skill.index import search_videos as search

    groups = search(query)
    if not groups:
        return f"No indexed content matches {query!r}. Use list_videos to see what is indexed."
    lines = [f"# Matches for {query!r}", ""]
    for group in groups:
        video = group["video"] or {}
        lines.append(f"## {video.get('title') or video.get('source')} (id {video.get('id')})")
        for hit in group["hits"]:
            stamp = format_time(hit["timestamp"]) if hit["timestamp"] is not None else "--:--"
            lines.append(f"- [{stamp}] ({hit['kind']}, {hit['score']:.2f}) {hit['text']}")
        lines.append("")
    return "\n".join(lines)


@mcp.tool
def list_videos() -> str:
    """See what is already in the index (id, title, duration, source) — check
    here BEFORE watch_video when the video might have been analyzed in an
    earlier session; if it's listed, go straight to ask_video."""
    from watch_skill.index import list_videos as videos

    rows = videos()
    if not rows:
        return "The index is empty — watch_video something first."
    lines = ["# Indexed videos", ""]
    for row in rows:
        lines.append(
            f"- `{row['id']}` — {row['title'] or row['source']} "
            f"({format_time(row['duration_seconds'])}, transcript: {row['transcript_source']}, "
            f"analyzed {row['last_analyzed_at']})"
        )
    return "\n".join(lines)


@mcp.tool
def generate_viewer(video: str, out_path: str | None = None) -> str:
    """Render a SHAREABLE, self-contained HTML page for an analyzed video:
    timeline + key frames (inlined — works offline, zero external requests),
    the transcript, on-screen text, and every cached answer with the exact
    evidence the engine cited. Give the user the returned path; the file can
    be opened directly in any browser or sent to anyone as-is."""
    from watch_skill.viewer import generate_viewer as run

    try:
        path = run(video, out_path=out_path)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return f"viewer written: {path}"


@mcp.tool
def watch_batch(sources: list[str], limit: int = 20) -> str:
    """Watch + index a WHOLE SET of videos in one call: a playlist/channel
    URL (auto-expanded), a folder of video files, or an explicit list of
    URLs/paths. Every video lands in the same persistent index, so one
    search_videos/ask_video afterwards spans the entire batch — cross-video
    questions become possible. One failing video never stops the rest."""
    from watch_skill.batch import watch_batch as run

    try:
        result = run(sources, limit=limit)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return result.report()


@mcp.tool
def extract_chapters(video: str) -> str:
    """Segment an already-watched video into titled chapters with start/end
    timestamps (from scene changes + transcript topic shifts). Use for
    navigation, summaries per section, or building a table of contents.
    Deterministic — no extra model calls, answers straight from the index."""
    import json as _json

    from watch_skill.extract import extract_chapters as run

    try:
        chapters = run(video)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return _json.dumps([c.to_dict() for c in chapters], ensure_ascii=False, indent=2)


@mcp.tool
def extract_bug_report(video: str) -> str:
    """QA mode: pinpoint WHERE an error appears in a watched screen recording —
    the timestamp, the frame, the exact on-screen error text (OCR), and the
    steps/narration that led up to it. Returns found=false when no error
    signal exists rather than guessing."""
    import json as _json

    from watch_skill.extract import extract_bug_report as run

    try:
        report = run(video)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return _json.dumps(report.to_dict(), ensure_ascii=False, indent=2)


@mcp.tool
def analyze_hook(video: str, seconds: float = 15.0) -> str:
    """Creator mode: score the first N seconds of a watched video as a hook —
    attention trigger in the opening line, speech pacing, visual change rate,
    on-screen text — each with an actionable critique plus a combined 0-100
    score and verdict (strong/promising/weak)."""
    import json as _json

    from watch_skill.extract import analyze_hook as run

    try:
        analysis = run(video, window_seconds=seconds)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return _json.dumps(analysis.to_dict(), ensure_ascii=False, indent=2)


@mcp.tool
def library_synthesize(question: str, k_videos: int = 5) -> str:
    """Answer a question from the WHOLE video library at once — use when no
    single video answers it ("what did the meetings decide about X?",
    "which tutorials cover Y and do they agree?"). Retrieves distilled notes
    across every indexed video, drills into real indexed evidence, and
    returns a synthesis where every finding carries a per-video timestamp
    citation. Says plainly when the library does not clearly know. For a
    question about ONE known video, use ask_video instead."""
    from watch_skill.library import library_synthesize as run

    try:
        answer = run(question, k_videos=k_videos)
    except WatchSkillError as exc:
        return _error_payload(exc)
    meta = (
        f"\n---\nconfidence: {answer.confidence} | videos consulted: "
        f"{answer.videos_consulted} | corroborated: {answer.corroborated} | "
        f"cached: {answer.cached} | ~{answer.tokens_saved_estimate:,} tokens saved"
    )
    return answer.text + meta


@mcp.tool
def library_overview() -> str:
    """What the video library knows: how many videos and hours are indexed,
    the note counts (entities/claims/chapters), the entities that recur
    across multiple videos, and the most recent additions. Use it to orient
    before library_synthesize, or when the user asks what has been watched."""
    from watch_skill.library import library_overview as run

    return json.dumps(run(), ensure_ascii=False, indent=2)


@mcp.tool
def check_source(video: str) -> str:
    """Whether an indexed video still matches what its source holds NOW, plus
    every revision recorded for it.

    Call this before treating an older analysis as current — especially for a
    local path, which can be overwritten between sessions. States: `fresh`,
    `stale`, `refresh_required`, `freshness_unknown`. Anything but `fresh`
    means re-watch before answering, or answer about a specific `video_id`
    and say which revision you are describing."""
    from watch_skill.index.store import check_freshness, source_revisions

    try:
        payload = check_freshness(video)
        payload["revisions"] = source_revisions(video)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool
def execution_plan(frames: int = 0, tier: str = "strong") -> str:
    """What a run would send and what it could cost, BEFORE it sends anything.

    Returns the provider, model, payload counts, the exact network actions,
    the estimated maximum spend, and the full effective policy (offline mode,
    egress channels, provider allowlist, ceilings). Use it to answer "will
    this upload my video?" without running anything."""
    from watch_skill.policy import execution_plan as plan

    settings = get_settings()
    provider = (settings.vision_cheap_provider if tier == "cheap"
                else settings.vision_strong_provider)
    model = (settings.vision_cheap_model if tier == "cheap"
             else settings.vision_strong_model)
    return json.dumps(
        plan(phase=f"vision.{tier}", provider=provider, model=model, frames=frames),
        ensure_ascii=False, indent=2,
    )


@mcp.tool
def get_video_info(video_id: str) -> str:
    """Inspect an indexed video's stored metadata, resolution, FPS, codec,
    transcript/OCR counts, revision, freshness, sampling coverage, storage size,
    and limitations — without re-downloading or re-analyzing the video."""
    from watch_skill.index import get_video_info as _get_info

    try:
        payload = _get_info(video_id)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool
def get_timeline(
    video_id: str,
    start: float | None = None,
    end: float | None = None,
    modalities: list[str] | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> str:
    """Read chronologically ordered timeline records (`transcript`, `ocr`,
    `scene`, `frame` path metadata — never inline images or LLM calls) with
    optional time bounds and revision-bound cursor pagination (max 200 items)."""
    from watch_skill.index import get_timeline as _get_timeline
    from watch_skill.index.inspect import serialize_timeline_payload

    try:
        payload = _get_timeline(
            video_id,
            start=start,
            end=end,
            modalities=modalities,
            limit=limit,
            cursor=cursor,
        )
    except WatchSkillError as exc:
        return _error_payload(exc)
    return serialize_timeline_payload(payload)


@mcp.tool
def summarize_video(
    video_id: str,
    detail: Literal["brief", "standard", "detailed"] = "standard",
    start: float | None = None,
    end: float | None = None,
) -> str:
    """Systematically summarize an indexed video (or `[start, end]` span) in
    chronological sections with timestamps, grounded evidence, analysis mode,
    and explicit unestablished gaps — works offline from the index alone."""
    from watch_skill.index import summarize_video as _summarize

    try:
        payload = _summarize(video_id, detail=detail, start=start, end=end)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool
def compare_videos(
    video_ids: list[str],
    criteria: str | None = None,
) -> str:
    """Compare 2 to 5 explicitly named indexed videos without pulling in extra
    library videos or re-downloading media. Returns similarities, differences,
    unique highlights per video, timestamped citations, and insufficient-evidence gaps."""
    from watch_skill.index import compare_videos as _compare

    try:
        payload = _compare(video_ids, criteria=criteria)
    except WatchSkillError as exc:
        return _error_payload(exc)
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool
def doctor(fix: bool = False) -> str:
    """Check runtime dependencies (ffmpeg, ffprobe, yt-dlp, OCR, GPU, disk,
    API keys). Read-only diagnostic by default; pass fix=true only when you
    explicitly want Watch Skill to install or update missing binaries."""
    from watch_skill.health.doctor import run_doctor

    return json.dumps(run_doctor(fix=fix).to_dict(), indent=2)


def _warm_native_imports() -> None:
    """Import the native-extension stack on the main thread, before serving.

    Delegates to the shared implementation. When ``mcp_preload_embeddings`` is
    False (the default), only C extensions are imported to prevent worker-thread
    deadlocks; ONNX weights load on demand instead of pinning ~525 MB while idle.
    """
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    from watch_skill.index.embeddings import warm_native_imports

    warm_native_imports(preload_weights=get_settings().mcp_preload_embeddings)


def _sweep_idle_caches(idle_seconds: float) -> int:
    """Release idle embedding models, OCR engines, and registry instances."""
    released = 0
    # Release ModelRegistry wrappers first so they drop any shared instance
    # references before the underlying dict caches sweep and collect garbage.
    lifecycle_mod = sys.modules.get("watch_skill.models.lifecycle")
    if lifecycle_mod is not None:
        released += len(lifecycle_mod.get_registry().sweep_idle())
    emb_mod = sys.modules.get("watch_skill.index.embeddings")
    if emb_mod is not None:
        released += emb_mod.release_models_if_idle(idle_seconds)
    ocr_mod = sys.modules.get("watch_skill.perceive.ocr")
    if ocr_mod is not None:
        released += ocr_mod.release_engines_if_idle(idle_seconds)
    return released


def _start_idle_reaper(idle_seconds: float | None = None):
    """Run a lightweight periodic reaper that reclaims model RAM when idle."""
    timeout = (
        get_settings().model_idle_unload_seconds
        if idle_seconds is None
        else idle_seconds
    )
    if timeout <= 0:
        return lambda: None
    interval = max(0.05, min(30.0, timeout / 4.0))
    stop_event = threading.Event()

    def _reap_loop() -> None:
        while not stop_event.wait(interval):
            try:
                _sweep_idle_caches(timeout)
            except Exception:  # noqa: BLE001 - reaper must never bring down the server
                pass

    thread = threading.Thread(
        target=_reap_loop,
        name="ws-mcp-idle-reaper",
        daemon=True,
    )
    thread.start()

    def _stop() -> None:
        stop_event.set()
        thread.join(timeout=2.0)

    return _stop


def main(http: bool = False, host: str = "127.0.0.1", port: int = 8747) -> None:
    """Entry point used by `watch-skill serve`."""
    prepend_bin_dir_to_path()
    _warm_native_imports()
    stop_reaper = _start_idle_reaper()
    try:
        if http:
            mcp.run(transport="http", host=host, port=port)
        else:
            mcp.run()
    finally:
        stop_reaper()


if __name__ == "__main__":
    main()

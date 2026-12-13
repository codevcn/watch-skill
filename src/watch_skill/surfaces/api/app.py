"""Watch Skill REST API (FastAPI): the universal adapter for non-MCP agents.

Every MCP tool has a REST twin; the OpenAPI spec at ``/openapi.json`` lets any
agent framework generate a client with zero custom code. Responses are JSON —
frames come back as filesystem paths plus optional base64 payloads (bounded by
``response_frame_cap``) so callers on the same machine can read files directly
and remote callers can opt into inline images.

Auth: when ``WATCHSKILL_API_BEARER_TOKEN`` is set, every request must send
``Authorization: Bearer <token>``. Without it the API refuses to bind to
non-loopback hosts (see :func:`watch_skill.surfaces.api.serve`).
"""
from __future__ import annotations

import base64
import secrets
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from watch_skill import __version__
from watch_skill.config import get_settings
from watch_skill.errors import WatchSkillError
from watch_skill.perceive.budget import parse_moment_args, parse_watch_times

_HTTP_STATUS_BY_PREFIX = {
    "acquire": 502,
    "vision": 502,
    "transcribe": 502,
    "config": 400,
    "perceive": 422,
    "index": 404,
}


def _http_error(exc: WatchSkillError) -> HTTPException:
    """Map a structured engine error onto an HTTP status, body preserved."""
    prefix = exc.code.split(".", 1)[0]
    status = _HTTP_STATUS_BY_PREFIX.get(prefix, 500)
    if exc.code in {"storage.busy", "storage.in_use", "storage.lock_timeout", "storage.lease_released"}:
        status = 409
    elif exc.code == "storage.quota_exceeded":
        status = 507
    elif exc.code.endswith((".not_found", ".unknown_video", ".video_not_found")):
        status = 404
    elif ".invalid_" in exc.code or exc.code.endswith(".cursor_stale"):
        status = 422
    return HTTPException(status_code=status, detail=exc.to_dict())


def _require_auth(request: Request) -> None:
    """Constant-time bearer check when a token is configured."""
    token = get_settings().api_bearer_token
    if token is None:
        return
    header = request.headers.get("authorization", "")
    expected = f"Bearer {token.get_secret_value()}"
    if not secrets.compare_digest(header.encode(), expected.encode()):
        raise HTTPException(
            status_code=401,
            detail={"error": "auth.invalid_token", "message": "missing or wrong bearer token",
                    "fix": "send Authorization: Bearer <WATCHSKILL_API_BEARER_TOKEN>"},
        )


def _frame_payload(
    frame_paths: list[str],
    inline: int,
    *,
    read_refs: tuple[str, ...] | list[str] = (),
) -> list[dict[str, Any]]:
    """Frame descriptors: always paths, base64 inline for the first ``inline``."""
    from watch_skill.health.storage import artifact_read_lease

    cap = get_settings().response_frame_cap
    sliced = [Path(raw) for raw in frame_paths[:cap]]
    inferred = [p.parent.name for p in sliced if p.parent.name]
    refs = list(dict.fromkeys([*(r for r in read_refs if r), *inferred]))
    out: list[dict[str, Any]] = []
    with artifact_read_lease(refs, purpose="rest_frame_read"):
        for i, path in enumerate(sliced):
            entry: dict[str, Any] = {"path": str(path)}
            if i < inline and path.is_file():
                entry["base64"] = base64.b64encode(path.read_bytes()).decode("ascii")
                entry["media_type"] = "image/jpeg"
            out.append(entry)
    return out


class WatchRequest(BaseModel):
    """POST /v1/watch body."""

    source: str = Field(description="URL, direct media URL, HLS/DASH manifest, or local path.")
    question: str | None = None
    start: str | None = Field(default=None, description="SS, MM:SS, or HH:MM:SS.")
    end: str | None = None
    budget: int | None = Field(default=None, description="Frame-cap override.")
    resolution: int | None = Field(default=None, ge=144, le=1920, description="Frame width in px.")
    timestamps: str | None = Field(default=None, description="Comma-separated timestamps to pin.")
    transcript_only: bool = Field(default=False, description="Skip frame extraction.")
    cloud_stt: bool | None = Field(default=None, description="Explicit opt-in/out for cloud STT.")
    inline_frames: int = Field(default=0, ge=0, le=12, description="How many frames to inline as base64.")


class AskRequest(BaseModel):
    """POST /v1/ask body."""

    video: str = Field(description="video_id or original source URL/path.")
    question: str
    max_frames: int = Field(default=6, ge=1, le=12)
    inline_frames: int = Field(default=0, ge=0, le=12)


class LibraryAskRequest(BaseModel):
    """POST /v1/library/synthesize body."""

    question: str = Field(description="A question no single video answers.")
    k_videos: int = Field(default=5, ge=1, le=20, description="How many videos to consult.")


class SummarizeRequest(BaseModel):
    """POST /v1/videos/{video}/summarize body."""

    detail: Literal["brief", "standard", "detailed"] = "standard"
    start: float | None = None
    end: float | None = None


class CompareRequest(BaseModel):
    """POST /v1/videos/compare body."""

    video_ids: list[str] = Field(description="2 to 5 indexed video IDs to compare.")
    criteria: str | None = None


class BatchRequest(BaseModel):
    """POST /v1/batch body."""

    sources: list[str]
    limit: int = Field(default=20, ge=1, le=50)


class ViewerRequest(BaseModel):
    """POST /v1/videos/{video}/viewer body."""

    out_path: str | None = None


class HookRequest(BaseModel):
    """POST /v1/videos/{video}/hook body."""

    seconds: float = Field(default=15.0, gt=0, le=300)


class LessonRequest(BaseModel):
    """POST /v1/videos/{video}/lessons body."""

    question: str
    wrong_answer: str
    correction: str
    session_id: str | None = None


def create_app() -> FastAPI:
    """Build the FastAPI app (separate factory so tests get fresh instances)."""
    app = FastAPI(
        title="Watch Skill API",
        version=__version__,
        description="Give any agent a video input: watch, index, and ask.",
        dependencies=[Depends(_require_auth)],
    )

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        """Liveness probe (no dependency checks — see /v1/doctor)."""
        return {"status": "ok", "version": __version__}

    @app.post("/v1/doctor", tags=["system"])
    def doctor(fix: bool = Query(default=False)) -> dict[str, Any]:
        """Full dependency check; read-only by default unless fix=true."""
        from watch_skill.health.doctor import run_doctor

        return run_doctor(fix=fix).to_dict()

    @app.post("/v1/watch", tags=["video"])
    def watch_video(req: WatchRequest) -> dict[str, Any]:
        """Analyze + index any video source; the REST twin of MCP watch_video."""
        from watch_skill.health.storage import artifact_read_lease
        from watch_skill.report import render_report
        from watch_skill.watch import watch_and_index

        try:
            start_seconds, end_seconds, cues = parse_watch_times(
                req.start, req.end, req.timestamps
            )
            with artifact_read_lease([req.source], purpose="rest_watch_response", lease_kind="write_pipeline"):
                result = watch_and_index(
                    req.source,
                    start_seconds=start_seconds,
                    end_seconds=end_seconds,
                    max_frames=req.budget,
                    frame_width=req.resolution,
                    cue_timestamps=cues,
                    transcript_only=req.transcript_only,
                    allow_cloud_stt=req.cloud_stt,
                )
                video_id = result.video_id
                frames = [str(f.path) for f in (result.perception.frames if result.perception else [])]
                return {
                    "video_id": video_id,
                    "question": req.question,
                    "report": render_report(result),
                    "frames": _frame_payload(frames, req.inline_frames, read_refs=[str(video_id or req.source)]),
                    "transcript_source": result.transcript.source,
                    "duration_seconds": result.metadata.duration_seconds,
                }
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.post("/v1/ask", tags=["video"])
    def ask_video(req: AskRequest) -> dict[str, Any]:
        """Retrieval-based answer over an already-indexed video."""
        from watch_skill.health.storage import artifact_read_lease
        from watch_skill.index import ask_video as ask

        try:
            with artifact_read_lease([req.video], purpose="rest_ask_video"):
                result = ask(req.video, req.question, max_frames=req.max_frames)
                result["frames"] = _frame_payload(
                    [f["frame_path"] for f in result["frames"]],
                    req.inline_frames,
                    read_refs=[str(result.get("video", {}).get("id") or req.video)],
                )
                return result
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.post("/v1/answer", tags=["video"])
    def answer(req: AskRequest) -> dict[str, Any]:
        """Self-healing answer (v0.6): confidence-scored, escalating, honest.

        The structured twin of MCP ask_video — returns the full Answer
        payload (confidence, verified, escalations_used, evidence, savings).
        /v1/ask remains the raw-retrieval endpoint.
        """
        from watch_skill.answer import answer_question
        from watch_skill.health.storage import artifact_read_lease

        try:
            with artifact_read_lease([req.video], purpose="rest_answer_video"):
                result = answer_question(req.video, req.question)
                payload = result.to_dict()
                payload["frames"] = _frame_payload(
                    result.frames[: req.max_frames],
                    min(req.inline_frames, req.max_frames),
                    read_refs=[req.video],
                )
                return payload
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.get("/v1/videos/{video}/freshness", tags=["video"])
    def freshness(video: str) -> dict[str, Any]:
        """Whether the indexed evidence still describes the live source."""
        from watch_skill.index.store import check_freshness, source_revisions

        try:
            payload = check_freshness(video)
            payload["revisions"] = source_revisions(video)
        except WatchSkillError as exc:
            raise _http_error(exc) from exc
        return payload

    @app.get("/v1/jobs", tags=["jobs"])
    def jobs_list(state: str | None = None, limit: int = 25) -> dict[str, Any]:
        """Durable jobs on this machine, newest first."""
        from watch_skill import jobs

        return {"jobs": [job.to_dict() for job in jobs.list_jobs(state, limit)]}

    @app.get("/v1/jobs/{job_id}", tags=["jobs"])
    def jobs_status(job_id: str, events: bool = False) -> dict[str, Any]:
        """One durable job's state, optionally with its append-only log."""
        from watch_skill import jobs

        try:
            job = jobs.get(job_id)
        except WatchSkillError as exc:
            raise _http_error(exc) from exc
        payload = job.to_dict()
        if events:
            payload["events"] = [e.model_dump(mode="json") for e in jobs.events(job_id)]
        return payload

    @app.post("/v1/jobs/{job_id}/cancel", tags=["jobs"])
    def jobs_cancel(job_id: str) -> dict[str, Any]:
        """Ask a job to stop; running jobs stop at their next checkpoint."""
        from watch_skill import jobs

        try:
            return jobs.cancel(job_id).to_dict()
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.get("/v1/plan", tags=["system"])
    def plan(frames: int = 0, tier: str = "strong") -> dict[str, Any]:
        """The effective policy and what a run would send, before it runs."""
        from watch_skill.policy import execution_plan

        settings = get_settings()
        provider = (settings.vision_cheap_provider if tier == "cheap"
                    else settings.vision_strong_provider)
        model = (settings.vision_cheap_model if tier == "cheap"
                 else settings.vision_strong_model)
        return execution_plan(phase=f"vision.{tier}", provider=provider,
                              model=model, frames=frames)

    @app.get("/v1/videos/{video}/moment", tags=["video"])
    def get_moment(
        video: str,
        timestamp: str = Query(description="SS, MM:SS, or HH:MM:SS."),
        window: float = Query(default=10.0, gt=0, le=120),
        max_frames: int = Query(default=6, ge=1, le=12),
        inline_frames: int = Query(default=0, ge=0, le=12),
    ) -> dict[str, Any]:
        """Dense frames + transcript + OCR around one moment."""
        from watch_skill.health.storage import artifact_read_lease
        from watch_skill.index import get_moment as moment

        try:
            ts, valid_window = parse_moment_args(timestamp, window)
            with artifact_read_lease([video], purpose="rest_moment_frames"):
                ctx = moment(video, ts, window=valid_window, max_frames=max_frames)
                return {
                    "video_id": ctx.video_id,
                    "timestamp": ctx.timestamp,
                    "window": ctx.window,
                    "segments": ctx.segments,
                    "ocr": ctx.ocr,
                    "frames": _frame_payload(
                        [f["frame_path"] for f in ctx.frames], inline_frames, read_refs=[ctx.video_id]
                    ),
                }
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.get("/v1/search", tags=["video"])
    def search_videos(q: str = Query(min_length=1)) -> list[dict[str, Any]]:
        """Hybrid keyword + semantic search across every indexed video."""
        from watch_skill.index import search_videos as search

        return search(q)

    @app.get("/v1/videos", tags=["video"])
    def list_videos() -> list[dict[str, Any]]:
        """Every video in the persistent index."""
        from watch_skill.index import list_videos as videos

        return videos()

    @app.post("/v1/library/synthesize", tags=["library"])
    def library_synthesize(req: LibraryAskRequest) -> dict[str, Any]:
        """Cross-video synthesis from distilled notes, per-video citations."""
        from watch_skill.library import library_synthesize as run

        try:
            return run(req.question, k_videos=req.k_videos).to_dict()
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.get("/v1/library/overview", tags=["library"])
    def library_overview() -> dict[str, Any]:
        """What the library knows: sizes, note counts, cross-video entities."""
        from watch_skill.library import library_overview as run

        return run()

    @app.get("/v1/stats", tags=["system"])
    def stats(disk: bool = False, top: int = 10) -> dict[str, Any]:
        """Token-savings meter and optional full storage inventory."""
        from watch_skill.answer.cache import lifetime_stats

        payload = dict(lifetime_stats())
        if disk:
            from watch_skill.index.usage import full_storage_usage, index_usage

            payload["disk"] = index_usage(top=top if top > 0 else None).to_dict()
            payload["storage"] = full_storage_usage().to_dict()
        return payload

    @app.post("/v1/batch", tags=["video"])
    def watch_batch(req: BatchRequest) -> dict[str, Any]:
        """Watch and index a folder, playlist URL, or list of sources."""
        from watch_skill.batch import watch_batch as run

        try:
            return run(req.sources, limit=req.limit).to_dict()
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.post("/v1/videos/compare", tags=["video"])
    def compare_videos_endpoint(req: CompareRequest) -> dict[str, Any]:
        """Compare 2 to 5 explicitly specified indexed videos."""
        from watch_skill.index import compare_videos as _compare

        try:
            return _compare(req.video_ids, criteria=req.criteria)
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.get("/v1/videos/{video}", tags=["video"])
    def get_video_info_endpoint(video: str) -> dict[str, Any]:
        """Inspect stored video metadata, coverage, freshness, and storage."""
        from watch_skill.index import get_video_info as _info

        try:
            return _info(video)
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.get("/v1/videos/{video}/timeline", tags=["video"])
    def get_timeline_endpoint(
        video: str,
        start: float | None = Query(default=None),
        end: float | None = Query(default=None),
        modalities: list[str] | None = Query(default=None),
        limit: int = Query(default=50),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """Paginated chronological timeline over transcript, ocr, scene, and frame metadata."""
        from watch_skill.index import get_timeline as _timeline

        try:
            return _timeline(
                video,
                start=start,
                end=end,
                modalities=modalities,
                limit=limit,
                cursor=cursor,
            )
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.post("/v1/videos/{video}/summarize", tags=["video"])
    def summarize_video_endpoint(
        video: str, req: SummarizeRequest | None = None
    ) -> dict[str, Any]:
        """Systematically summarize an indexed video (or range) chronologically."""
        from watch_skill.index import summarize_video as _summarize

        body = req or SummarizeRequest()
        try:
            return _summarize(video, detail=body.detail, start=body.start, end=body.end)
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.post("/v1/videos/{video}/viewer", tags=["video"])
    def generate_viewer_endpoint(
        video: str, req: ViewerRequest | None = None
    ) -> dict[str, Any]:
        """Render a standalone offline HTML viewer for an analyzed video."""
        from watch_skill.viewer import generate_viewer as _viewer

        body = req or ViewerRequest()
        try:
            path = _viewer(video, out_path=body.out_path)
        except WatchSkillError as exc:
            raise _http_error(exc) from exc
        return {"video_id": video, "viewer_path": str(path)}

    @app.get("/v1/videos/{video}/chapters", tags=["extract"])
    def extract_chapters_endpoint(video: str) -> list[dict[str, Any]]:
        """Segment an indexed video into titled chapters."""
        from watch_skill.extract import extract_chapters as _chapters

        try:
            return [c.to_dict() for c in _chapters(video)]
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.get("/v1/videos/{video}/bug-report", tags=["extract"])
    def extract_bug_report_endpoint(
        video: str, min_severity: int = Query(default=3, ge=1, le=5)
    ) -> dict[str, Any]:
        """Locate the earliest on-screen error in an indexed screen recording."""
        from watch_skill.extract import extract_bug_report as _bug

        try:
            return _bug(video, min_severity=min_severity).to_dict()
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.post("/v1/videos/{video}/hook", tags=["extract"])
    def analyze_hook_endpoint(
        video: str, req: HookRequest | None = None
    ) -> dict[str, Any]:
        """Score the opening seconds of an indexed video."""
        from watch_skill.extract import analyze_hook as _hook

        body = req or HookRequest()
        try:
            return _hook(video, window_seconds=body.seconds).to_dict()
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    @app.post("/v1/videos/{video}/lessons", tags=["lessons"])
    def report_mistake_endpoint(video: str, req: LessonRequest) -> dict[str, Any]:
        """Record a mistake and correction lesson locally."""
        from watch_skill.lessons import report_mistake as _report

        try:
            return _report(
                video,
                req.question,
                req.wrong_answer,
                req.correction,
                agent="rest",
                session_id=req.session_id,
            )
        except WatchSkillError as exc:
            raise _http_error(exc) from exc

    return app


def serve(host: str = "127.0.0.1", port: int = 8748) -> None:
    """Run the REST API with uvicorn. Refuses public binds without a token."""
    import uvicorn

    from watch_skill.errors import ConfigError

    if host not in ("127.0.0.1", "localhost", "::1") and get_settings().api_bearer_token is None:
        raise ConfigError(
            f"refusing to bind {host} without auth",
            code="config.public_bind_no_token",
            fix="set WATCHSKILL_API_BEARER_TOKEN, or bind 127.0.0.1",
        )
    uvicorn.run(create_app(), host=host, port=port)

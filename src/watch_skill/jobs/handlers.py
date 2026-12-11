"""The durable job kinds Watch Skill ships.

Each handler returns a *reference* — a video_id, a session_id — rather than a
live object, because that is what still means something after the process
that produced it has exited.
"""
from __future__ import annotations

from watch_skill.errors import PerceptionError
from watch_skill.jobs.registry import JobCancelled, JobContext, register
from watch_skill.jobs.types import JobStage

# Rough share of a watch that each stage accounts for. Progress from real
# stage boundaries rather than a hard-coded percentage per phase, so a video
# that spends ten minutes in transcription does not sit at "70%" throughout.
_STAGE_PROGRESS: dict[JobStage, float] = {
    JobStage.ACQUIRE: 0.10,
    JobStage.PROBE: 0.15,
    JobStage.FRAMES: 0.40,
    JobStage.OCR: 0.55,
    JobStage.TRANSCRIBE: 0.80,
    JobStage.EMBED: 0.92,
    JobStage.FINALIZE: 0.98,
}


def _watch_job(ctx: JobContext) -> tuple[str | None, str | None]:
    """Watch and index a source, checkpointing at every stage boundary."""
    from watch_skill.index.store import index_watch_result
    from watch_skill.perceive.budget import parse_watch_times
    from watch_skill.watch import watch

    payload = ctx.payload
    ctx.checkpoint(JobStage.ACQUIRE, _STAGE_PROGRESS[JobStage.ACQUIRE])

    # The pipeline's own progress callback is mapped onto stages so a cancel
    # lands between phases rather than only at the end.
    phase_to_stage = {
        "acquiring source": JobStage.ACQUIRE,
        "extracting frames (scenes, dedup, OCR)": JobStage.FRAMES,
        "transcribing (captions -> local whisper)": JobStage.TRANSCRIBE,
    }

    def on_progress(phase: str, fraction: float) -> None:
        stage = phase_to_stage.get(phase, JobStage.PROBE)
        ctx.checkpoint(stage, _STAGE_PROGRESS.get(stage, fraction))

    start_seconds, end_seconds, cues = parse_watch_times(
        payload.get("start"), payload.get("end"), payload.get("timestamps")
    )
    try:
        result = watch(
            payload["source"],
            start_seconds=start_seconds,
            end_seconds=end_seconds,
            max_frames=payload.get("budget"),
            frame_width=payload.get("resolution"),
            cue_timestamps=cues,
            transcript_only=bool(payload.get("transcript_only", False)),
            allow_cloud_stt=payload.get("cloud_stt"),
            on_progress=on_progress,
            is_cancelled=ctx.is_cancelled,
        )
    except PerceptionError as exc:
        if exc.code == "perceive.cancelled":
            raise JobCancelled(ctx.job.job_id) from exc
        raise
    ctx.checkpoint(JobStage.EMBED, _STAGE_PROGRESS[JobStage.EMBED])
    video_id = index_watch_result(result)
    ctx.checkpoint(JobStage.FINALIZE, _STAGE_PROGRESS[JobStage.FINALIZE])
    return video_id, "video_id"


register("watch", _watch_job)

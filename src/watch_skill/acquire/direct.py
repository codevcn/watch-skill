"""Direct ffmpeg pull: media URLs and HLS/DASH manifests, incl. bounded live capture."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from watch_skill.errors import AcquisitionError, WatchSkillError
from watch_skill.health.binaries import require_binary


def ffmpeg_pull(
    url: str,
    dest: Path,
    duration_seconds: float | None = None,
    timeout: float = 3600.0,
    *,
    max_bytes: int | None = None,
    lease: Any = None,
) -> Path:
    """Fetch a direct media URL or HLS/DASH manifest into a local mp4.

    ``duration_seconds`` bounds the capture — required for live streams,
    which would otherwise download forever. Stream-copies when possible and
    falls back to transcoding only if the container rejects the codecs.
    """
    from watch_skill.health.storage import (  # noqa: PLC0415
        current_download_budget,
        run_subprocess_with_storage_budget,
        safe_dir_bytes,
    )

    ctx_max, ctx_lease = current_download_budget()
    max_bytes = max_bytes if max_bytes is not None else ctx_max
    lease = lease if lease is not None else ctx_lease
    ffmpeg = require_binary("ffmpeg")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if lease is not None and max_bytes is not None:
        max_bytes = lease.reserve_budget_up_to(max_bytes, minimum_bytes=1)

    def _build_base(cap_bytes: int | None) -> list[str]:
        cmd_base: list[str] = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-i", url]
        if duration_seconds is not None:
            cmd_base += ["-t", f"{duration_seconds:.3f}"]
        if cap_bytes is not None:
            if int(cap_bytes) < 512:
                raise WatchSkillError(
                    f"remaining write quota ({int(cap_bytes)} B) is below minimum media container margin",
                    code="storage.quota_exceeded",
                    fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                )
            # Leave conservative muxing/moov margin so FFmpeg's -fs cap does not overshoot quota.
            margin = min(65_536, max(256, int(cap_bytes) // 16))
            fs_cap = max(1, int(cap_bytes) - margin)
            cmd_base += ["-fs", str(fs_cap)]
        return cmd_base

    copy_cmd = _build_base(max_bytes) + ["-c", "copy", "-movflags", "+faststart", str(dest)]
    result = run_subprocess_with_storage_budget(
        copy_cmd,
        tracked_dir=dest.parent,
        timeout=timeout,
        max_bytes=max_bytes,
        lease=lease,
    )
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        print("[watch-skill] stream copy failed — transcoding…", file=sys.stderr)
        if lease is not None and max_bytes is not None:
            max_bytes = lease.reserve_budget_up_to(max_bytes, minimum_bytes=1)
        transcode_cmd = _build_base(max_bytes) + ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", str(dest)]
        result = run_subprocess_with_storage_budget(
            transcode_cmd,
            tracked_dir=dest.parent,
            timeout=timeout,
            max_bytes=max_bytes,
            lease=lease,
        )
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        if lease is not None:
            lease.renew(planned_total_bytes=safe_dir_bytes(dest.parent))
        raise AcquisitionError(
            "ffmpeg could not fetch the media URL",
            code="acquire.ffmpeg_pull_failed",
            fix="check the URL is reachable and actually points at media/a manifest",
            details={"url": url, "stderr_tail": result.stderr[-2000:]},
        )
    size = dest.stat().st_size
    if (max_bytes is not None and size > max_bytes) or lease is not None:
        if max_bytes is not None and size > max_bytes:
            dest.unlink(missing_ok=True)
            raise WatchSkillError(
                f"direct ffmpeg pull ({size} B) exceeded remaining storage quota ({max_bytes} B)",
                code="storage.quota_exceeded",
                fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                details={"url": url, "size": size, "max_bytes": max_bytes},
            )
        if lease is not None:
            try:
                lease.renew(planned_total_bytes=size)
            except WatchSkillError:
                dest.unlink(missing_ok=True)
                raise
    return dest

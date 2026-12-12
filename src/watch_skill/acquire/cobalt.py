"""cobalt fallback acquirer (self-hosted instances only).

Used only after yt-dlp (and its self-update retry) failed, and only when the
user configured ``WATCHSKILL_COBALT_API_URL``. The public api.cobalt.tools
now requires JWT auth (verified 2026-07-05: anonymous POST returns
``error.api.auth.jwt.missing``), so without a configured self-hosted
instance the chain skips straight to the direct-URL fallback instead of
burning a doomed network round-trip.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx

from watch_skill.errors import AcquisitionError, WatchSkillError


def _api_url() -> str | None:
    return os.environ.get("WATCHSKILL_COBALT_API_URL") or None


def is_configured() -> bool:
    """cobalt participates in the fallback chain only when an instance is set."""
    return _api_url() is not None


def _request_media_url(url: str, timeout: float = 60.0) -> str:
    """Ask the cobalt instance to resolve ``url`` to a downloadable media URL."""
    api_url = _api_url()
    if api_url is None:
        raise AcquisitionError(
            "no cobalt instance configured",
            code="acquire.cobalt_not_configured",
            fix="set WATCHSKILL_COBALT_API_URL to a self-hosted cobalt instance "
            "(the public API requires auth); the chain continues without it",
            details={"url": url},
        )
    try:
        response = httpx.post(
            api_url,
            json={"url": url, "videoQuality": "720", "filenameStyle": "basic"},
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=timeout,
            follow_redirects=True,
        )
        payload: dict[str, Any] = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AcquisitionError(
            f"cobalt API unreachable or returned non-JSON: {exc}",
            code="acquire.cobalt_unreachable",
            fix="set WATCHSKILL_COBALT_API_URL to a working cobalt instance, or skip",
            details={"url": url, "api": _api_url()},
        ) from exc

    status = payload.get("status")
    if status in ("tunnel", "redirect", "stream") and payload.get("url"):
        return str(payload["url"])
    raise AcquisitionError(
        f"cobalt could not resolve this URL (status={status!r})",
        code="acquire.cobalt_failed",
        fix="the resolver will continue down the fallback chain",
        details={"url": url, "response": {k: payload.get(k) for k in ("status", "error")}},
    )


def download(
    url: str,
    dest: Path,
    timeout: float = 1800.0,
    *,
    max_bytes: int | None = None,
    lease: Any = None,
) -> Path:
    """Resolve via cobalt and stream the media to ``dest`` within storage quota."""
    from watch_skill.health.storage import current_download_budget, safe_dir_bytes  # noqa: PLC0415

    ctx_max, ctx_lease = current_download_budget()
    eff_max = max_bytes if max_bytes is not None else ctx_max
    eff_lease = lease if lease is not None else ctx_lease
    max_bytes, lease = eff_max, eff_lease
    media_url = _request_media_url(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    written = 0
    base_dir_bytes = safe_dir_bytes(dest.parent)
    cur_ceiling = int(lease.tracked_ceiling) if lease is not None else None
    try:
        with httpx.stream("GET", media_url, follow_redirects=True, timeout=timeout) as resp:
            resp.raise_for_status()
            raw_cl = resp.headers.get("content-length")
            if raw_cl and raw_cl.strip().isdigit():
                cl = int(raw_cl.strip())
                if max_bytes is not None and cl > max_bytes:
                    raise WatchSkillError(
                        f"remote download size ({cl} B) exceeds remaining storage quota ({max_bytes} B)",
                        code="storage.quota_exceeded",
                        fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                        details={"url": url, "content_length": cl, "max_bytes": max_bytes},
                    )
                if lease is not None:
                    cur_ceiling = lease.reserve_ahead(cl, slab_bytes=cl)

            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes(65536):
                    if not chunk:
                        continue
                    next_total = written + len(chunk)
                    if max_bytes is not None and next_total > max_bytes:
                        raise WatchSkillError(
                            f"download stream exceeded remaining quota ({next_total} > {max_bytes} B)",
                            code="storage.quota_exceeded",
                            fix="run `watch-skill clean --all` or raise WATCHSKILL_DATA_MAX_BYTES",
                            details={"url": url, "written": next_total, "max_bytes": max_bytes},
                        )
                    if lease is not None and cur_ceiling is not None and (base_dir_bytes + next_total) > cur_ceiling:
                        fh.flush()
                        cur_ceiling = lease.reserve_ahead(len(chunk))
                    fh.write(chunk)
                    written = next_total
        if lease is not None:
            lease.renew(planned_total_bytes=base_dir_bytes + written)
        tmp.replace(dest)
    except WatchSkillError:
        tmp.unlink(missing_ok=True)
        raise
    except httpx.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        raise AcquisitionError(
            f"cobalt media download failed: {exc}",
            code="acquire.cobalt_download_failed",
            fix="the resolver will continue down the fallback chain",
            details={"url": url},
        ) from exc
    if not dest.is_file() or dest.stat().st_size == 0:
        raise AcquisitionError(
            "cobalt returned an empty file",
            code="acquire.cobalt_empty",
            fix="the resolver continues down the fallback chain on its own",
            details={"url": url},
        )
    return dest

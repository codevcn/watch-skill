"""Structured video inspection, timeline pagination, summarization, and comparison.

Every function here reads strictly from the persistent SQLite index and on-disk
frame metadata — never re-downloading media, never triggering re-perception,
and never silently inventing unsupported claims or timestamps.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

from watch_skill.errors import IndexError_
from watch_skill.index.db import connect
from watch_skill.index.store import _lookup_row, check_freshness, get_video, require_current
from watch_skill.index.textnorm import normalize_for_search
from watch_skill.perceive.budget import format_time

TIMELINE_MODALITIES: tuple[str, ...] = ("transcript", "ocr", "scene", "frame")
_MODALITY_ORDER = {name: idx for idx, name in enumerate(TIMELINE_MODALITIES)}
_SUMMARY_DETAILS: frozenset[str] = frozenset({"brief", "standard", "detailed"})
_DEFAULT_TIMELINE_LIMIT = 50
_MAX_TIMELINE_LIMIT = 200
_COMPARE_MIN_VIDEOS = 2
_COMPARE_MAX_VIDEOS = 5
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "have", "has", "had", "not", "but", "you", "your", "can", "will", "into",
    "about", "what", "when", "where", "which", "how", "why", "who", "all",
    "any", "each", "more", "some", "than", "then", "them", "they", "their",
    "there", "here", "one", "two", "also", "been", "being", "over", "just",
})


def _require_indexed_video(video_id: str) -> dict[str, Any]:
    row = get_video(video_id)
    if row is None:
        raise IndexError_(
            f"video not indexed: {video_id}",
            code="index.video_not_found",
            fix="run `watch-skill watch <source>` / `watch_video` first, or call `list_videos`",
        )
    return row


def _validate_range(
    start: float | None, end: float | None, duration: float
) -> tuple[float, float]:
    import math

    lo = 0.0
    if start is not None:
        try:
            lo = float(start)
        except (TypeError, ValueError) as exc:
            raise IndexError_(
                f"invalid start timestamp: {start!r}",
                code="index.invalid_range",
                fix="pass a finite non-negative `start` timestamp in seconds",
            ) from exc
        if not math.isfinite(lo) or lo < 0.0:
            raise IndexError_(
                f"start must be a finite non-negative number (got {start})",
                code="index.invalid_range",
                fix="pass a finite non-negative `start` timestamp in seconds",
            )
    if end is not None:
        try:
            hi_cand = float(end)
        except (TypeError, ValueError) as exc:
            raise IndexError_(
                f"invalid end timestamp: {end!r}",
                code="index.invalid_range",
                fix="pass a finite non-negative `end` timestamp in seconds",
            ) from exc
        if not math.isfinite(hi_cand) or hi_cand < 0.0:
            raise IndexError_(
                f"end must be a finite non-negative number (got {end})",
                code="index.invalid_range",
                fix="pass a finite non-negative `end` timestamp in seconds",
            )
    if start is not None and end is not None and float(end) <= lo:
        raise IndexError_(
            f"end ({end}) must be greater than start ({start})",
            code="index.invalid_range",
            fix="pass `end` strictly greater than `start`, or omit one bound",
        )
    if duration > 0.0:
        if start is not None and lo >= duration + 1e-6:
            raise IndexError_(
                f"start ({lo:.2f}s) exceeds video duration ({duration:.2f}s)",
                code="index.invalid_range",
                fix=f"pass `start` below {duration:.2f}s",
            )
        if end is not None and float(end) > duration + 0.05:
            raise IndexError_(
                f"end ({float(end):.2f}s) exceeds video duration ({duration:.2f}s)",
                code="index.invalid_range",
                fix=f"pass `end` at most {duration:.2f}s (or omit it for full duration)",
            )
    if end is not None:
        hi = float(end)
    elif duration > 0:
        hi = max(float(duration), lo)
    else:
        hi = float("inf")
    return lo, hi


def _index_revision_stamp(conn: sqlite3.Connection, video: dict[str, Any]) -> str:
    """Digest binding timeline pagination to this video's current index contents."""
    vid = video["id"]
    seg = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m, COALESCE(SUM(LENGTH(text)), 0) AS b "
        "FROM segments WHERE video_id = ?",
        (vid,),
    ).fetchone()
    scn = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m, "
        "COALESCE(SUM(LENGTH(COALESCE(description, ''))), 0) AS b FROM scenes WHERE video_id = ?",
        (vid,),
    ).fetchone()
    ocr = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m, COALESCE(SUM(LENGTH(text)), 0) AS b "
        "FROM ocr_blocks WHERE video_id = ?",
        (vid,),
    ).fetchone()
    raw = "|".join([
        vid,
        str(video.get("revision_id") or ""),
        str(video.get("content_digest") or ""),
        str(video.get("index_generation") or 1),
        str(video.get("last_analyzed_at") or ""),
        f"{seg['n']}:{seg['m']}:{seg['b']}:{scn['n']}:{scn['m']}:{scn['b']}:{ocr['n']}:{ocr['m']}:{ocr['b']}",
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _filter_digest(
    start: float | None, end: float | None, modalities: list[str]
) -> str:
    payload = json.dumps(
        {"s": start, "e": end, "m": modalities}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _encode_cursor(
    *, video_id: str, stamp: str, flt: str, offset: int, char_offset: int = 0
) -> str:
    body = json.dumps(
        {"v": 2, "vid": video_id, "stamp": stamp, "flt": flt, "off": offset, "coff": char_offset},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def _decode_cursor(
    cursor: str, *, expected_vid: str, expected_stamp: str, expected_flt: str
) -> tuple[int, int]:
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise IndexError_(
            "invalid timeline cursor",
            code="index.cursor_stale",
            fix="restart timeline pagination with `cursor=None`",
        ) from exc
    ver = payload.get("v") if isinstance(payload, dict) else None
    coff = payload.get("coff", 0) if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or ver not in (1, 2)
        or payload.get("vid") != expected_vid
        or payload.get("stamp") != expected_stamp
        or payload.get("flt") != expected_flt
        or not isinstance(payload.get("off"), int)
        or payload["off"] < 0
        or not isinstance(coff, int)
        or coff < 0
    ):
        raise IndexError_(
            "timeline cursor no longer matches the indexed video revision or filter",
            code="index.cursor_stale",
            fix="the video index changed or cursor belongs to another query; restart with `cursor=None`",
        )
    return int(payload["off"]), int(coff)


def _safe_json_loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def get_video_info(video_id: str) -> dict[str, Any]:
    """Return stored metadata, coverage, freshness, revision, storage, and gaps.

    Does not re-analyze media or hit the network.
    """
    row = _require_indexed_video(video_id)
    vid = row["id"]
    freshness = check_freshness(video_id)

    conn = connect()
    try:
        seg_count = int(conn.execute(
            "SELECT COUNT(*) AS n FROM segments WHERE video_id = ?", (vid,)
        ).fetchone()["n"])
        frame_count = int(conn.execute(
            "SELECT COUNT(*) AS n FROM scenes WHERE video_id = ?", (vid,)
        ).fetchone()["n"])
        desc_count = int(conn.execute(
            "SELECT COUNT(*) AS n FROM scenes WHERE video_id = ? AND description IS NOT NULL AND description != ''",
            (vid,),
        ).fetchone()["n"])
        ocr_count = int(conn.execute(
            "SELECT COUNT(*) AS n FROM ocr_blocks WHERE video_id = ?", (vid,)
        ).fetchone()["n"])
        ocr_frame_count = int(conn.execute(
            "SELECT COUNT(DISTINCT scene_row_id) AS n FROM ocr_blocks WHERE video_id = ?",
            (vid,),
        ).fetchone()["n"])
        emb_row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(vector)), 0) AS bytes "
            "FROM embeddings WHERE video_id = ?",
            (vid,),
        ).fetchone()
        notes_count = int(conn.execute(
            "SELECT COUNT(*) AS n FROM notes WHERE video_id = ?", (vid,)
        ).fetchone()["n"])
        rev_row = (
            conn.execute(
                "SELECT digest_algorithm, digest_source, acquired_at "
                "FROM revisions WHERE id = ?",
                (row["revision_id"],),
            ).fetchone()
            if row.get("revision_id")
            else None
        )
        frame_paths = [
            r["frame_path"]
            for r in conn.execute(
                "SELECT frame_path FROM scenes WHERE video_id = ?", (vid,)
            ).fetchall()
        ]
    finally:
        conn.close()

    present_files = 0
    missing_files = 0
    for fp in frame_paths:
        if fp and Path(fp).is_file():
            present_files += 1
        else:
            missing_files += 1

    frames_dir = Path(row["frames_dir"]) if row.get("frames_dir") else None
    frames_bytes = 0
    if frames_dir and frames_dir.is_dir():
        for entry in frames_dir.iterdir():
            if entry.is_file() and not entry.is_symlink():
                try:
                    frames_bytes += entry.stat().st_size
                except OSError:
                    pass

    coverage = _safe_json_loads(row.get("coverage_json"))
    if coverage is None:
        coverage = {
            "status": "unknown",
            "reason": "indexed before perception coverage metadata was recorded",
        }

    limitations: list[str] = []
    if freshness.get("state") != "fresh":
        limitations.append(
            f"source freshness is `{freshness.get('state')}`: {freshness.get('reason', '')}".strip()
        )
    if row.get("fps") is None or row.get("codec") is None:
        limitations.append("stream fps/codec not recorded on this index row")
    if coverage.get("status") == "unknown":
        limitations.append(str(coverage.get("reason", "sampling coverage is unknown")))
    if seg_count == 0:
        limitations.append("no transcript segments indexed")
    if ocr_count == 0:
        limitations.append("no on-screen OCR blocks indexed")
    if missing_files > 0:
        limitations.append(f"{missing_files} referenced frame file(s) missing from disk")

    return {
        "video_id": vid,
        "source": row["source"],
        "title": row.get("title"),
        "uploader": row.get("uploader"),
        "duration_seconds": float(row.get("duration_seconds") or 0.0),
        "width": row.get("width"),
        "height": row.get("height"),
        "resolution": {"width": row.get("width"), "height": row.get("height")},
        "fps": row.get("fps"),
        "codec": row.get("codec"),
        "transcript": {
            "available": seg_count > 0 or (bool(row.get("transcript_source")) and row.get("transcript_source") != "none"),
            "source": row.get("transcript_source"),
            "segment_count": seg_count,
        },
        "ocr": {
            "available": ocr_count > 0,
            "block_count": ocr_count,
            "frames_with_ocr": ocr_frame_count,
        },
        "frames": {
            "count": frame_count,
            "descriptions_count": desc_count,
            "frames_dir": row.get("frames_dir"),
            "files_present": present_files,
            "missing_files": missing_files,
        },
        "coverage": coverage,
        "revision": {
            "asset_id": row.get("asset_id"),
            "revision_id": row.get("revision_id"),
            "content_digest": row.get("content_digest"),
            "digest_algorithm": rev_row["digest_algorithm"] if rev_row else None,
            "digest_source": rev_row["digest_source"] if rev_row else None,
            "acquired_at": rev_row["acquired_at"] if rev_row else None,
            "superseded": bool(row.get("superseded_at")),
            "superseded_at": row.get("superseded_at"),
        },
        "freshness": freshness,
        "storage": {
            "frames_bytes": frames_bytes,
            "embeddings_bytes": int(emb_row["bytes"]),
            "embeddings_count": int(emb_row["n"]),
            "notes_count": notes_count,
        },
        "created_at": row.get("created_at"),
        "last_analyzed_at": row.get("last_analyzed_at"),
        "limitations": limitations,
    }


_TIMELINE_PAGE_MAX_BYTES = 32768


def _format_row_item(
    r: sqlite3.Row,
    snap: dict[str, Any],
    *,
    text_slice: tuple[int, int] | None = None,
) -> tuple[dict[str, Any], str | None, str]:
    """Build a timeline event item dict and return (item, text_field_name, full_text)."""
    mod = r["modality"]
    if mod == "transcript":
        full_text = str(r["text"] or "")
        field_name: str | None = "text"
        chunk = full_text[text_slice[0] : text_slice[1]] if text_slice is not None else full_text
        item: dict[str, Any] = {
            "modality": "transcript",
            "timestamp": float(r["ts"]),
            "end_timestamp": float(r["end_ts"]),
            "ref_id": int(r["ref_id"]),
            "text": chunk,
            "source": snap.get("transcript_source"),
        }
    elif mod == "ocr":
        full_text = str(r["text"] or "")
        field_name = "text"
        chunk = full_text[text_slice[0] : text_slice[1]] if text_slice is not None else full_text
        item = {
            "modality": "ocr",
            "timestamp": float(r["ts"]),
            "ref_id": int(r["ref_id"]),
            "scene_row_id": r["scene_row_id"],
            "text": chunk,
            "confidence": r["confidence"],
            "bbox": [r["x1"], r["y1"], r["x2"], r["y2"]],
        }
    elif mod == "scene":
        full_text = str(r["description"] or "") if r["description"] is not None else ""
        field_name = "description" if r["description"] is not None else None
        chunk = full_text[text_slice[0] : text_slice[1]] if (text_slice is not None and field_name) else full_text
        item = {
            "modality": "scene",
            "timestamp": float(r["ts"]),
            "ref_id": int(r["ref_id"]),
            "scene_id": int(r["scene_id"]),
            "reason": r["reason"],
            "description": chunk if field_name else None,
        }
    else:
        full_text = ""
        field_name = None
        fp = r["frame_path"]
        item = {
            "modality": "frame",
            "timestamp": float(r["ts"]),
            "ref_id": int(r["ref_id"]),
            "scene_id": int(r["scene_id"]),
            "reason": r["reason"],
            "frame_path": fp,
            "phash": r["phash"],
            "exists": bool(fp and Path(fp).is_file()),
        }

    if text_slice is not None and field_name is not None:
        c_start, c_end = text_slice
        is_partial = c_end < len(full_text)
        if c_start > 0 or is_partial:
            item["chunk_start"] = c_start
            item["chunk_end"] = c_end
            item["total_chars"] = len(full_text)
            item["text_truncated"] = is_partial
    return item, field_name, full_text


def _build_timeline_envelope(
    *,
    snap: dict[str, Any],
    freshness: dict[str, Any],
    selected: list[str],
    start: float | None,
    end: float | None,
    total: int,
    limit: int,
    offset: int,
    stamp: str,
    flt: str,
    page: list[dict[str, Any]],
    next_pos: tuple[int, int] | None,
) -> dict[str, Any]:
    has_more = next_pos is not None
    next_cursor = (
        _encode_cursor(
            video_id=snap["id"],
            stamp=stamp,
            flt=flt,
            offset=next_pos[0],
            char_offset=next_pos[1],
        )
        if next_pos is not None
        else None
    )
    end_idx = offset + len(page)
    notice = (
        f"Showing items {offset + 1}-{max(offset + 1, end_idx)} of {total}; "
        f"pass cursor='{next_cursor}' for the next page."
        if has_more and page and next_cursor
        else None
    )
    return {
        "video_id": snap["id"],
        "revision_id": snap.get("revision_id"),
        "index_generation": int(snap.get("index_generation") or 1),
        "freshness": freshness,
        "modalities": selected,
        "range": {"start": start, "end": end},
        "total": total,
        "returned": len(page),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "truncated": has_more,
        "next_cursor": next_cursor,
        "notice": notice,
        "items": page,
    }


def serialize_timeline_payload(payload: dict[str, Any]) -> str:
    """Canonical public timeline JSON serializer shared by wire surfaces."""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _envelope_utf8_bytes(payload: dict[str, Any]) -> int:
    # Account for both indented MCP serialization and the CLI OutputEnvelope wrapper so
    # every supported wire representation stays strictly within 32768 UTF-8 bytes.
    mcp_bytes = len(serialize_timeline_payload(payload).encode("utf-8"))
    cli_wrapped = {
        "schema_version": "1.0",
        "ok": True,
        "command": "timeline",
        "video_id": payload.get("video_id"),
        "answer": None,
        "confidence": None,
        "evidence": [],
        "frame_paths": [],
        "data": payload,
        "error": None,
    }
    # Account for emit_json's trailing newline (`+ "\n"` -> +1 byte).
    cli_bytes = len((json.dumps(cli_wrapped, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return max(mcp_bytes, cli_bytes)


def get_timeline(
    video_id: str,
    start: float | None = None,
    end: float | None = None,
    modalities: list[str] | None = None,
    limit: int = _DEFAULT_TIMELINE_LIMIT,
    cursor: str | None = None,
    *,
    allow_stale: bool = False,
) -> dict[str, Any]:
    """Return chronologically ordered index events with revision-bound pagination.

    Supports ``transcript``, ``ocr``, ``scene``, and ``frame`` (path metadata only;
    never embeds frame image bytes or calls any LLM). Enforces a strict 32 KiB
    UTF-8 byte ceiling on every serialized page with continuable chunk cursors.
    """
    if limit < 1 or limit > _MAX_TIMELINE_LIMIT:
        raise IndexError_(
            f"limit must be between 1 and {_MAX_TIMELINE_LIMIT} (got {limit})",
            code="index.invalid_limit",
            fix=f"pass `limit` between 1 and {_MAX_TIMELINE_LIMIT} (default {_DEFAULT_TIMELINE_LIMIT})",
        )

    if modalities is None:
        selected = list(TIMELINE_MODALITIES)
    else:
        seen: list[str] = []
        for raw_m in modalities:
            mod = str(raw_m).strip().lower()
            if mod not in _MODALITY_ORDER:
                raise IndexError_(
                    f"unsupported timeline modality: {raw_m!r}",
                    code="index.invalid_modality",
                    fix=f"choose modalities from: {', '.join(TIMELINE_MODALITIES)}",
                )
            if mod not in seen:
                seen.append(mod)
        if not seen:
            raise IndexError_(
                "modalities cannot be empty",
                code="index.invalid_modality",
                fix=f"omit modalities or pick from: {', '.join(TIMELINE_MODALITIES)}",
            )
        selected = seen

    conn = connect()
    try:
        conn.execute("BEGIN")
        snap_row = _lookup_row(conn, video_id)
        if snap_row is None:
            raise IndexError_(
                f"video not indexed: {video_id}",
                code="index.video_not_found",
                fix="run `watch-skill watch <source>` / `watch_video` first, or call `list_videos`",
            )
        snap = dict(snap_row)
        vid = snap["id"]
        freshness = require_current(video_id, allow_stale=allow_stale, conn=conn)
        duration = float(snap.get("duration_seconds") or 0.0)
        lo, hi = _validate_range(start, end, duration)
        stamp = _index_revision_stamp(conn, snap)
        flt = _filter_digest(start, end, selected)
        offset = 0
        initial_coff = 0
        if cursor is not None and cursor != "":
            offset, initial_coff = _decode_cursor(
                cursor, expected_vid=vid, expected_stamp=stamp, expected_flt=flt
            )

        subqueries: list[str] = []
        params: list[Any] = []
        hi_bound = hi if hi < float("inf") else 1e15
        if "transcript" in selected:
            subqueries.append(
                "SELECT start AS ts, 0 AS mod_rank, id AS ref_id, 'transcript' AS modality, "
                "end AS end_ts, text, NULL AS scene_row_id, NULL AS confidence, "
                "NULL AS x1, NULL AS y1, NULL AS x2, NULL AS y2, "
                "NULL AS scene_id, NULL AS reason, NULL AS description, NULL AS frame_path, NULL AS phash "
                "FROM segments WHERE video_id = ? AND end >= ? AND start <= ?"
            )
            params.extend([vid, lo, hi_bound])
        if "ocr" in selected:
            subqueries.append(
                "SELECT timestamp AS ts, 1 AS mod_rank, id AS ref_id, 'ocr' AS modality, "
                "NULL AS end_ts, text, scene_row_id, confidence, x1, y1, x2, y2, "
                "NULL AS scene_id, NULL AS reason, NULL AS description, NULL AS frame_path, NULL AS phash "
                "FROM ocr_blocks WHERE video_id = ? AND timestamp BETWEEN ? AND ?"
            )
            params.extend([vid, lo, hi_bound])
        if "scene" in selected:
            subqueries.append(
                "SELECT timestamp AS ts, 2 AS mod_rank, id AS ref_id, 'scene' AS modality, "
                "NULL AS end_ts, NULL AS text, NULL AS scene_row_id, NULL AS confidence, "
                "NULL AS x1, NULL AS y1, NULL AS x2, NULL AS y2, "
                "scene_id, reason, description, NULL AS frame_path, NULL AS phash "
                "FROM scenes WHERE video_id = ? AND timestamp BETWEEN ? AND ?"
            )
            params.extend([vid, lo, hi_bound])
        if "frame" in selected:
            subqueries.append(
                "SELECT timestamp AS ts, 3 AS mod_rank, id AS ref_id, 'frame' AS modality, "
                "NULL AS end_ts, NULL AS text, NULL AS scene_row_id, NULL AS confidence, "
                "NULL AS x1, NULL AS y1, NULL AS x2, NULL AS y2, "
                "scene_id, reason, NULL AS description, frame_path, phash "
                "FROM scenes WHERE video_id = ? AND timestamp BETWEEN ? AND ?"
            )
            params.extend([vid, lo, hi_bound])

        union_sql = " UNION ALL ".join(subqueries)
        total_row = conn.execute(f"SELECT COUNT(*) AS n FROM ({union_sql})", params).fetchone()
        total = int(total_row["n"]) if total_row else 0
        if offset > total or (offset == total and initial_coff > 0):
            raise IndexError_(
                f"cursor offset {offset} exceeds timeline length {total}",
                code="index.cursor_stale",
                fix="restart timeline pagination with `cursor=None`",
            )

        sql_cur = conn.execute(
            f"SELECT * FROM ({union_sql}) ORDER BY ts ASC, mod_rank ASC, ref_id ASC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )

        page: list[dict[str, Any]] = []
        next_pos: tuple[int, int] | None = None
        row_idx = offset
        while len(page) < limit:
            r = sql_cur.fetchone()
            if r is None:
                break
            c_start = initial_coff if row_idx == offset else 0
            _, field_name, full_text = _format_row_item(r, snap)
            if field_name is not None and c_start > len(full_text):
                raise IndexError_(
                    "timeline cursor offset exceeds record text length",
                    code="index.cursor_stale",
                    fix="restart timeline pagination with `cursor=None`",
                )
            slice_arg = (c_start, len(full_text)) if field_name is not None and c_start > 0 else None
            cand_item, _, _ = _format_row_item(r, snap, text_slice=slice_arg)
            after_full_pos = (row_idx + 1, 0) if (row_idx + 1) < total else None
            cand_env = _build_timeline_envelope(
                snap=snap, freshness=freshness, selected=selected, start=start, end=end,
                total=total, limit=limit, offset=offset, stamp=stamp, flt=flt,
                page=[*page, cand_item], next_pos=after_full_pos,
            )
            if _envelope_utf8_bytes(cand_env) <= _TIMELINE_PAGE_MAX_BYTES:
                page.append(cand_item)
                next_pos = after_full_pos
                row_idx += 1
                continue

            if page and c_start == 0:
                next_pos = (row_idx, 0)
                break

            if field_name is None or c_start >= len(full_text):
                raise IndexError_(
                    "timeline item metadata exceeds the 32 KiB response byte limit",
                    code="index.page_overflow",
                    fix="narrow `modalities` or inspect the record directly via `get_video_info`",
                )

            lo_end = c_start + 1
            hi_end = min(len(full_text), c_start + _TIMELINE_PAGE_MAX_BYTES)
            best_item: dict[str, Any] | None = None
            best_end = c_start
            while lo_end <= hi_end:
                mid = (lo_end + hi_end) // 2
                partial_pos = (row_idx, mid) if mid < len(full_text) else after_full_pos
                trial_item, _, _ = _format_row_item(r, snap, text_slice=(c_start, mid))
                trial_env = _build_timeline_envelope(
                    snap=snap, freshness=freshness, selected=selected, start=start, end=end,
                    total=total, limit=limit, offset=offset, stamp=stamp, flt=flt,
                    page=[*page, trial_item], next_pos=partial_pos,
                )
                if _envelope_utf8_bytes(trial_env) <= _TIMELINE_PAGE_MAX_BYTES:
                    best_item = trial_item
                    best_end = mid
                    lo_end = mid + 1
                else:
                    hi_end = mid - 1

            if best_item is None or best_end <= c_start:
                raise IndexError_(
                    "timeline chunk could not fit inside the 32 KiB response byte limit",
                    code="index.page_overflow",
                    fix="reduce `limit` or inspect shorter timeline slices with `start`/`end`",
                )
            page.append(best_item)
            if best_end < len(full_text):
                next_pos = (row_idx, best_end)
                break
            next_pos = after_full_pos
            row_idx += 1

        return _build_timeline_envelope(
            snap=snap, freshness=freshness, selected=selected, start=start, end=end,
            total=total, limit=limit, offset=offset, stamp=stamp, flt=flt,
            page=page, next_pos=next_pos,
        )
    finally:
        conn.close()


def _dedupe_text_items(items: list[dict[str, Any]], key: str = "text") -> list[dict[str, Any]]:
    seen: list[str] = []
    kept: list[dict[str, Any]] = []
    for item in items:
        norm = normalize_for_search(str(item.get(key) or ""))
        if not norm:
            continue
        if any(norm == s or norm in s or s in norm for s in seen):
            continue
        seen.append(norm)
        kept.append(item)
    return kept


def summarize_video(
    video_id: str,
    detail: Literal["brief", "standard", "detailed"] = "standard",
    start: float | None = None,
    end: float | None = None,
    *,
    allow_stale: bool = False,
) -> dict[str, Any]:
    """Systematically summarize an indexed video (or range) chronologically.

    Unlike `ask_video`, which does top-K query retrieval, this covers the full
    requested timeline sequentially and falls back deterministically to the index
    with zero API-key requirement.
    """
    from watch_skill.extract.chapters import extract_chapters

    row = _require_indexed_video(video_id)
    freshness = require_current(video_id, allow_stale=allow_stale)
    if detail not in _SUMMARY_DETAILS:
        raise IndexError_(
            f"unsupported summary detail level: {detail!r}",
            code="index.invalid_detail",
            fix="pass detail='brief', 'standard', or 'detailed'",
        )

    duration = float(row.get("duration_seconds") or 0.0)
    lo, hi = _validate_range(start, end, duration)
    span_end = hi if hi < float("inf") else duration

    conn = connect()
    try:
        vid = row["id"]
        segments = [
            dict(r) for r in conn.execute(
                "SELECT id, start, end, text FROM segments "
                "WHERE video_id = ? AND end >= ? AND start <= ? ORDER BY start, id",
                (vid, lo, hi),
            ).fetchall()
        ]
        scenes = [
            dict(r) for r in conn.execute(
                "SELECT id, scene_id, timestamp, frame_path, reason, description "
                "FROM scenes WHERE video_id = ? AND timestamp BETWEEN ? AND ? "
                "ORDER BY timestamp, id",
                (vid, lo, hi),
            ).fetchall()
        ]
        ocr_rows = [
            dict(r) for r in conn.execute(
                "SELECT id, timestamp, text, confidence FROM ocr_blocks "
                "WHERE video_id = ? AND timestamp BETWEEN ? AND ? ORDER BY timestamp, id",
                (vid, lo, hi),
            ).fetchall()
        ]
    finally:
        conn.close()

    chapters = [
        ch for ch in extract_chapters(vid)
        if ch.end > lo and ch.start < span_end
    ]
    if not chapters and span_end > lo:
        n_bins = 3 if detail == "brief" else (5 if detail == "standard" else 8)
        step = max(1.0, (span_end - lo) / n_bins)
        bins: list[tuple[float, float, str, str]] = []
        cur_t = lo
        while cur_t < span_end - 1e-6:
            nxt = min(span_end, cur_t + step)
            bins.append((round(cur_t, 2), round(nxt, 2), f"Segment {format_time(cur_t)}–{format_time(nxt)}", "span"))
            cur_t = nxt
    else:
        bins = [
            (round(max(lo, ch.start), 2), round(min(span_end, ch.end), 2), ch.title, ch.title_source)
            for ch in chapters
        ] or [(round(lo, 2), round(span_end, 2), row.get("title") or "Full video", "video")]

    quotes_cap = 1 if detail == "brief" else (3 if detail == "standard" else 8)
    ocr_cap = 1 if detail == "brief" else (3 if detail == "standard" else 6)
    sections: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []

    for idx, (sec_start, sec_end, sec_title, sec_source) in enumerate(bins, start=1):
        sec_segs = [
            s for s in segments if s["end"] > sec_start and s["start"] < sec_end
        ]
        sec_ocr = _dedupe_text_items([
            o for o in ocr_rows if sec_start - 0.5 <= o["timestamp"] <= sec_end + 0.5
        ])
        sec_scenes = [
            sc for sc in scenes if sec_start - 0.5 <= sc["timestamp"] <= sec_end + 0.5
        ]
        key_quotes = [
            {"timestamp": round(float(s["start"]), 2), "text": s["text"].strip()}
            for s in sec_segs[:quotes_cap]
            if s["text"].strip()
        ]
        key_ocr = [
            {"timestamp": round(float(o["timestamp"]), 2), "text": o["text"].strip()}
            for o in sec_ocr[:ocr_cap]
            if o["text"].strip()
        ]
        key_scenes = [
            {
                "timestamp": round(float(sc["timestamp"]), 2),
                "scene_id": sc["scene_id"],
                "reason": sc["reason"],
                "description": sc["description"],
            }
            for sc in sec_scenes[: (1 if detail == "brief" else 3)]
        ]
        if key_quotes:
            summary_line = " ".join(q["text"] for q in key_quotes)
        elif key_scenes and any(sc.get("description") for sc in key_scenes):
            summary_line = " | ".join(sc["description"] for sc in key_scenes if sc.get("description"))
        elif key_ocr:
            summary_line = "On screen: " + "; ".join(o["text"] for o in key_ocr)
        else:
            summary_line = "No transcript, scene description, or OCR captured in this interval."

        for q in key_quotes[:2]:
            evidence.append({"timestamp": q["timestamp"], "modality": "transcript", "text": q["text"]})
        for o in key_ocr[:2]:
            evidence.append({"timestamp": o["timestamp"], "modality": "ocr", "text": o["text"]})
        if not key_quotes and not key_ocr and key_scenes:
            sc = key_scenes[0]
            evidence.append({
                "timestamp": sc["timestamp"],
                "modality": "scene",
                "text": sc.get("description") or f"scene {sc['scene_id']} ({sc['reason']})",
            })

        sections.append({
            "index": idx,
            "start": sec_start,
            "end": sec_end,
            "title": sec_title,
            "title_source": sec_source,
            "summary": summary_line,
            "quotes": key_quotes,
            "on_screen_text": key_ocr,
            "scenes": key_scenes,
        })

    if detail == "brief" and len(sections) > 5:
        picked_idx = [round(i * (len(sections) - 1) / 4) for i in range(5)]
        sections = [sections[i] for i in dict.fromkeys(picked_idx)]

    unestablished: list[str] = []
    if not segments:
        unestablished.append("No indexed spoken transcript in the requested range; spoken content could not be summarized.")
    if not ocr_rows:
        unestablished.append("No indexed on-screen OCR in the requested range; visual text may be uncaptured.")
    if not scenes:
        unestablished.append("No indexed keyframes in the requested range; visual developments could not be verified.")
    elif span_end - lo > 0:
        # Report large blind spots (> max(15s, 20% of span)) between sampled frames.
        stamps = sorted({lo, *(sc["timestamp"] for sc in scenes), span_end})
        gap_threshold = max(15.0, 0.25 * (span_end - lo))
        large_gaps = [
            f"{format_time(a)}–{format_time(b)}"
            for a, b in zip(stamps, stamps[1:], strict=False)
            if (b - a) > gap_threshold
        ]
        if large_gaps:
            unestablished.append(
                f"Sparse frame sampling across interval(s): {', '.join(large_gaps[:4])}."
            )
    if freshness.get("state") != "fresh":
        unestablished.append(f"Source freshness is `{freshness.get('state')}`.")

    header_title = row.get("title") or row["source"]
    lines = [
        f"# Summary ({detail}): {header_title}",
        f"- **Video:** `{vid}` | **Range:** {format_time(lo)} -> {format_time(span_end)} "
        f"| **Mode:** offline_index (deterministic, no API key required)",
        "",
        "## Key Timeline & Sections",
    ]
    for sec in sections:
        lines.append(
            f"- **[{format_time(sec['start'])}–{format_time(sec['end'])}] {sec['title']}**: {sec['summary']}"
        )
    if unestablished:
        lines += ["", "## Limitations & Unestablished Aspects"]
        lines.extend(f"- {note}" for note in unestablished)

    return {
        "video_id": vid,
        "title": header_title,
        "source": row["source"],
        "detail": detail,
        "range": {"start": round(lo, 2), "end": round(span_end, 2)},
        "analysis_mode": "offline_index",
        "freshness": freshness,
        "counts": {
            "segments": len(segments),
            "scenes": len(scenes),
            "ocr_blocks": len(ocr_rows),
            "sections": len(sections),
        },
        "sections": sections,
        "evidence": evidence,
        "unestablished": unestablished,
        "summary": "\n".join(lines),
    }


def _extract_tokens(text: str) -> list[str]:
    tokens = [
        tok
        for tok in normalize_for_search(text).split()
        if len(tok) >= 3 and tok not in _STOPWORDS
    ]
    return tokens


def compare_videos(
    video_ids: list[str],
    criteria: str | None = None,
    *,
    allow_stale: bool = False,
) -> dict[str, Any]:
    """Compare 2 to 5 explicitly named indexed videos without touching others.

    Never expands the comparison set from the library or triggers re-downloads.
    """
    if len(video_ids) < _COMPARE_MIN_VIDEOS or len(video_ids) > _COMPARE_MAX_VIDEOS:
        raise IndexError_(
            f"compare_videos requires {_COMPARE_MIN_VIDEOS} to {_COMPARE_MAX_VIDEOS} videos (got {len(video_ids)})",
            code="index.invalid_compare_count",
            fix=f"pass between {_COMPARE_MIN_VIDEOS} and {_COMPARE_MAX_VIDEOS} distinct indexed video_ids",
        )

    resolved_rows: list[dict[str, Any]] = []
    freshness_by_vid: dict[str, dict[str, Any]] = {}
    seen_vids: set[str] = set()
    for raw_id in video_ids:
        row = _require_indexed_video(raw_id)
        vid = row["id"]
        if vid in seen_vids:
            raise IndexError_(
                f"duplicate video in comparison set: {raw_id!r} resolved to {vid}",
                code="index.invalid_compare_count",
                fix=f"pass {_COMPARE_MIN_VIDEOS} to {_COMPARE_MAX_VIDEOS} distinct videos",
            )
        seen_vids.add(vid)
        freshness_by_vid[vid] = require_current(raw_id, allow_stale=allow_stale)
        resolved_rows.append(row)

    criteria_tokens = set(_extract_tokens(criteria)) if criteria else set()
    per_video: dict[str, dict[str, Any]] = {}
    token_evidence: dict[str, dict[str, list[dict[str, Any]]]] = {}

    conn = connect()
    try:
        for row in resolved_rows:
            vid = row["id"]
            segs = [
                dict(r) for r in conn.execute(
                    "SELECT start, end, text FROM segments WHERE video_id = ? ORDER BY start",
                    (vid,),
                ).fetchall()
            ]
            ocrs = [
                dict(r) for r in conn.execute(
                    "SELECT timestamp, text FROM ocr_blocks WHERE video_id = ? ORDER BY timestamp",
                    (vid,),
                ).fetchall()
            ]
            scenes = [
                dict(r) for r in conn.execute(
                    "SELECT scene_id, timestamp, description, reason "
                    "FROM scenes WHERE video_id = ? ORDER BY timestamp",
                    (vid,),
                ).fetchall()
            ]
            notes = [
                dict(r) for r in conn.execute(
                    "SELECT kind, text, timestamp FROM notes WHERE video_id = ? ORDER BY weight DESC",
                    (vid,),
                ).fetchall()
            ]

            ev_items: list[dict[str, Any]] = []
            for s in segs:
                ev_items.append({"modality": "transcript", "timestamp": float(s["start"]), "text": s["text"]})
            for o in _dedupe_text_items(ocrs):
                ev_items.append({"modality": "ocr", "timestamp": float(o["timestamp"]), "text": o["text"]})
            for sc in scenes:
                if sc.get("description"):
                    ev_items.append({"modality": "scene", "timestamp": float(sc["timestamp"]), "text": sc["description"]})

            vid_tokens: set[str] = set()
            for item in ev_items:
                toks = set(_extract_tokens(item["text"]))
                vid_tokens |= toks
                for tok in toks:
                    bucket = token_evidence.setdefault(tok, {}).setdefault(vid, [])
                    if len(bucket) < 2:
                        bucket.append({
                            "video_id": vid,
                            "timestamp": round(item["timestamp"], 2),
                            "modality": item["modality"],
                            "excerpt": item["text"][:180],
                        })
            for note in notes:
                toks = set(_extract_tokens(note["text"]))
                vid_tokens |= toks
                for tok in toks:
                    bucket = token_evidence.setdefault(tok, {}).setdefault(vid, [])
                    if len(bucket) < 2 and note["timestamp"] is not None:
                        bucket.append({
                            "video_id": vid,
                            "timestamp": round(float(note["timestamp"]), 2),
                            "modality": f"note:{note['kind']}",
                            "excerpt": note["text"][:180],
                        })

            criteria_hits = [
                item for item in ev_items
                if criteria_tokens and (set(_extract_tokens(item["text"])) & criteria_tokens)
            ]
            per_video[vid] = {
                "video_id": vid,
                "title": row.get("title") or row["source"],
                "source": row["source"],
                "duration_seconds": float(row.get("duration_seconds") or 0.0),
                "transcript_source": row.get("transcript_source"),
                "counts": {"segments": len(segs), "frames": len(scenes), "ocr": len(ocrs)},
                "freshness": freshness_by_vid[vid],
                "tokens": vid_tokens,
                "evidence_items": ev_items,
                "criteria_hits": criteria_hits,
            }
    finally:
        conn.close()

    ordered_vids = [r["id"] for r in resolved_rows]
    # Shared concepts appearing in >= 2 compared videos; prioritize criteria matches when specified.
    shared_candidates: list[tuple[int, int, str]] = []
    for tok, vid_map in token_evidence.items():
        if len(vid_map) < 2:
            continue
        criteria_bonus = 1 if tok in criteria_tokens else 0
        shared_candidates.append((criteria_bonus, len(vid_map), tok))
    shared_candidates.sort(key=lambda x: (-x[0], -x[1], x[2]))

    similarities: list[dict[str, Any]] = []
    used_sim_excerpts: set[tuple[str, str]] = set()
    for _, _, tok in shared_candidates:
        if len(similarities) >= 10:
            break
        ev_list: list[dict[str, Any]] = []
        for vid in ordered_vids:
            for cit in token_evidence[tok].get(vid, []):
                sig = (vid, cit["excerpt"][:80])
                if sig not in used_sim_excerpts:
                    used_sim_excerpts.add(sig)
                    ev_list.append(cit)
                    break
        if len({c["video_id"] for c in ev_list}) >= 2:
            similarities.append({"topic": tok, "videos": [c["video_id"] for c in ev_list], "evidence": ev_list})

    unique_per_video: dict[str, list[dict[str, Any]]] = {}
    for vid in ordered_vids:
        other_tokens = set().union(*(per_video[o]["tokens"] for o in ordered_vids if o != vid))
        distinctive: list[dict[str, Any]] = []
        source_pool = per_video[vid]["criteria_hits"] if criteria_tokens else per_video[vid]["evidence_items"]
        if criteria_tokens and not source_pool:
            source_pool = per_video[vid]["evidence_items"]
        for item in source_pool:
            item_toks = set(_extract_tokens(item["text"]))
            unique_toks = sorted(item_toks - other_tokens)
            if unique_toks:
                distinctive.append({
                    "timestamp": round(float(item["timestamp"]), 2),
                    "modality": item["modality"],
                    "excerpt": item["text"][:180],
                    "distinctive_terms": unique_toks[:5],
                })
            if len(distinctive) >= 5:
                break
        unique_per_video[vid] = distinctive

    differences: list[dict[str, Any]] = []
    durations = [(vid, per_video[vid]["duration_seconds"]) for vid in ordered_vids]
    min_v, min_d = min(durations, key=lambda x: x[1])
    max_v, max_d = max(durations, key=lambda x: x[1])
    if max_d - min_d >= 1.0:
        differences.append({
            "aspect": "duration",
            "summary": f"Longest video `{max_v}` ({max_d:.1f}s) vs shortest `{min_v}` ({min_d:.1f}s).",
            "evidence": [
                {"video_id": max_v, "timestamp": 0.0, "detail": f"duration {max_d:.1f}s"},
                {"video_id": min_v, "timestamp": 0.0, "detail": f"duration {min_d:.1f}s"},
            ],
        })
    for vid in ordered_vids:
        uniq = unique_per_video[vid]
        if uniq:
            first = uniq[0]
            differences.append({
                "aspect": "unique_content",
                "summary": (
                    f"In sampled indexed evidence, `{vid}` covers "
                    f"(not observed in other compared indexes): {first['excerpt']}"
                ),
                "evidence": [{
                    "video_id": vid,
                    "timestamp": first["timestamp"],
                    "modality": first["modality"],
                    "excerpt": first["excerpt"],
                }],
            })

    insufficient_evidence: list[str] = []
    for vid in ordered_vids:
        info = per_video[vid]
        if info["counts"]["segments"] == 0:
            insufficient_evidence.append(f"`{vid}` has no indexed spoken transcript.")
        if info["counts"]["ocr"] == 0:
            insufficient_evidence.append(f"`{vid}` has no indexed OCR blocks.")
        if criteria_tokens and not info["criteria_hits"]:
            insufficient_evidence.append(
                f"No indexed transcript/OCR/scene evidence in `{vid}` matched criteria {criteria!r}."
            )
    if not similarities:
        insufficient_evidence.append(
            "No overlapping indexed transcript/OCR terms were found across two or more compared videos."
        )

    summary_videos = [
        {k: v for k, v in per_video[vid].items() if k not in ("tokens", "evidence_items", "criteria_hits")}
        for vid in ordered_vids
    ]

    lines = [
        f"# Video Comparison ({len(ordered_vids)} videos)",
        f"- **Criteria:** {criteria or 'general'} | **Mode:** offline_index",
        "",
        "## Compared Videos",
    ]
    for sv in summary_videos:
        lines.append(
            f"- `{sv['video_id']}` — {sv['title']} ({format_time(sv['duration_seconds'])}, "
            f"transcript: {sv['transcript_source']}, ocr: {sv['counts']['ocr']}, frames: {sv['counts']['frames']})"
        )
    if similarities:
        lines += ["", "## Similarities"]
        for sim in similarities[:5]:
            cits = "; ".join(f"`{c['video_id']}` @ {format_time(c['timestamp'])}" for c in sim["evidence"])
            lines.append(f"- Shared topic `{sim['topic']}` ({cits})")
    if differences:
        lines += ["", "## Differences"]
        for diff in differences[:6]:
            lines.append(f"- {diff['summary']}")
    if insufficient_evidence:
        lines += ["", "## Insufficient Evidence"]
        for gap in insufficient_evidence:
            lines.append(f"- {gap}")

    return {
        "video_ids": ordered_vids,
        "criteria": criteria,
        "analysis_mode": "offline_index",
        "videos": summary_videos,
        "similarities": similarities,
        "differences": differences,
        "unique_per_video": unique_per_video,
        "insufficient_evidence": insufficient_evidence,
        "report": "\n".join(lines),
    }

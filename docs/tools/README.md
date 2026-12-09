# MCP tool reference

All 23 tools exposed by the `watch-skill` MCP server
(`src/watch_skill/surfaces/mcp/server.py`), with parameters, defaults, and
what comes back. Every tool has a REST twin — the mapping table is at the
bottom.

Two conventions hold everywhere:

- **Errors are structured.** Failures return
  `{"error": "<code>", "message": ..., "fix": ..., "details": {...}}` —
  act on `fix` (it usually says "run doctor" or names the setting to
  change). Error codes are namespaced by stage: `acquire.*`, `perceive.*`,
  `transcribe.*`, `index.*`, `vision.*`, `storage.*`, `health.*`, `config.*`,
  `policy.*`, `jobs.*`.
- **Stored evidence is freshness-checked.** `ask_video`, `get_moment`,
  `get_video_info`, `get_timeline`, `summarize_video`, and `compare_videos`
  check source freshness (`index.stale`) so answers are never silently served
  from stale revisions. Pass `allow_stale` where supported or re-watch to
  index the current revision.
- **Images are capped.** Responses attach at most
  `WATCHSKILL_RESPONSE_FRAME_CAP` images (even-sampled, first + last kept).

Times are accepted as `SS`, `MM:SS`, or `HH:MM:SS` everywhere a timestamp
or range is a parameter.

## Watch & ask

### `watch_video`

First look at any video you have **not** analyzed yet. Downloads (if remote),
extracts scene-aware deduplicated frames with decoded PTS timestamps, OCRs them,
transcribes (captions first, then local whisper), records sampling coverage,
and indexes everything. For follow-ups call `ask_video` — never re-watch.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `source` | str | required | Any yt-dlp-supported URL (1800+ sites), direct media URL, HLS/DASH manifest, or local file path |
| `question` | str | — | Echoed in the report header |
| `start` / `end` | str | — | Zoom into a section with dense sampling |
| `budget` | int | config | Frame-count cap for this call |
| `background` | bool | `false` | Return a `job_id` instantly; poll `get_status` |
| `resolution` | int | `512` | Extracted frame width in px (`768`/`1024` for dense UI or small text) |
| `timestamps` | str | — | Explicit comma-separated timestamps (`SS`, `MM:SS`, `HH:MM:SS`) protected from sampling drop and dedup |
| `transcript_only` | bool | `false` | Skip frame extraction and analyze captions/speech only |
| `cloud_stt` | bool | config | Explicitly opt in/out of cloud STT for this watch |

### `get_status`

Poll a durable background job started with `watch_video(background=true)`.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `job_id` | str | required | Job identifier returned by `watch_video` |

### `cancel_job`

Cancel a queued or running background job cleanly at the next checkpoint.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `job_id` | str | required | Job identifier returned by `watch_video` |

### `ask_video`

Self-healing follow-up Q&A over an indexed video. Retrieves from hybrid search,
scores grounded confidence, escalates locally when unsure, verifies when a vision
provider is enabled, and declines with `honest_floor` when evidence is absent or
sampling coverage is sparse/partial.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `video` | str | required | `video_id` or original source URL/path |
| `question` | str | required | Natural language, any language |
| `max_frames` | int | `6` | Cap on attached evidence frames |
| `include_frames` | bool | engine | Force frames on/off |
| `verify` | bool | config | Force the model verify pass on/off |

### `get_moment`

Zoom into one specific moment of an indexed video (`SS`, `MM:SS`, `HH:MM:SS`)
with dense transcript, OCR, and frame images around it.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `video` | str | required | `video_id` or source URL/path |
| `timestamp` | str | required | Timestamp (`SS`, `MM:SS`, `HH:MM:SS`) |
| `window_seconds` | float | `10.0` | Half-window radius in seconds (`0.5`–`120.0`) |
| `max_frames` | int | `4` | Max attached frame images |

## Video inspection & comparison

### `get_video_info`

Inspect stored video metadata (`fps`, `codec`, resolution, duration), revision
freshness, sampling coverage status (`ok` / `sparse` / `partial` / `failed` /
`unknown`), OCR health report, storage footprint, and index caveats.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `video` | str | required | `video_id` or original source URL/path |

### `get_timeline`

Read bounded, paginated timeline events (`transcript`, `ocr`, `scene`, `frame`)
across a video or inside `[start_seconds, end_seconds]`.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `video` | str | required | `video_id` or source |
| `start_seconds` | float \| null | `null` | Window start filter |
| `end_seconds` | float \| null | `null` | Window end filter |
| `kinds` | str \| null | `null` | Comma-separated filter (`transcript,ocr,scene,frame`) |
| `offset` | int | `0` | Pagination offset |
| `limit` | int | `50` | Max timeline items returned |

### `summarize_video`

Assemble a structured summary, key highlights, transcript overview, and coverage
caveats directly from an already-indexed video.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `video` | str | required | `video_id` or source |
| `max_highlights` | int | `8` | Maximum highlight entries |
| `allow_stale` | bool | `false` | Allow reading stale revisions explicitly |

### `compare_videos`

Compare 2 to 5 explicitly named indexed videos side by side across duration,
metadata, transcripts, OCR overlap, and sampling coverage.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `video_ids` | list[str] | required | List of 2–5 `video_id`s or sources |
| `criteria` | str \| null | `null` | Optional focus topic/aspect for comparison |

## Across the whole index

### `search_videos`

Hybrid BM25 + semantic vector search across every indexed video (supporting
Arabic folding, CJK and Thai segmentation).

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `query` | str | required | Phrase or keywords |
| `limit` | int | `10` | Max hits returned |

### `list_videos`

List every indexed video with its `video_id`, title, duration, and transcript
source.

## Learning & storage stats

### `report_mistake`

Record a user correction for a wrong answer as a local lesson and re-ask to
verify improvement.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `video` | str | required | `video_id` or source |
| `question` | str | required | The question answered poorly |
| `wrong_answer` | str | required | What was wrong |
| `correction` | str | required | Ground-truth correction |

### `stats`

Report lifetime token savings, answer counts, and optional full `<data_dir>`
disk/quota inventory (`disk=true`, top N videos).

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `disk` | bool | `false` | Include per-video and per-category storage breakdown |
| `top` | int | `10` | Number of heaviest indexed videos to list |

## Structured extraction

### `extract_chapters`

Generate titled chapters with timestamps from indexed scene and topic shifts.

### `extract_bug_report`

Pinpoint an on-screen error in an indexed recording with timestamp, frame path,
OCR error text, and preceding narration (`found: false` when absent).

### `analyze_hook`

Score a video's opening seconds across opening trigger, speech pacing, visual
change density, and on-screen text hooks.

## Batch & sharing

### `watch_batch`

Watch and index a folder, playlist URL, or list of sources (`limit` default 20).

### `generate_viewer`

Export a self-contained single-file offline HTML viewer with embedded frames,
transcript, OCR, and cached cited answers.

## Cross-video library memory

### `library_synthesize`

Synthesize an answer spanning multiple indexed videos with per-video timestamp
citations and honest refusal when evidence is insufficient.

### `library_overview`

Inspect distilled library notes, video counts, and recurring entities across videos.

## Health, freshness & policy

### `doctor`

Inspect Python environment, managed binaries (`ffmpeg`, `yt-dlp`, `deno`),
OCR models, disk quota headroom, index integrity, and API key status. Defaults to
read-only (`fix=false`); pass `fix=true` explicitly for automated remediation.

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `fix` | bool | `false` | Remediate fixable issues automatically when explicitly requested |

### `check_source`

Inspect whether a local file's current bytes still match its latest indexed revision.

### `execution_plan`

Inspect what egress channels, providers, and local/cloud paths an operation
would use under the current policy before running it.

---

## REST twins

Every MCP tool has a REST counterpart on `watch-skill api` (`http://127.0.0.1:8748`):

| MCP tool | REST endpoint |
|---|---|
| `watch_video` | `POST /v1/watch` |
| `get_status` | `GET /v1/jobs/{job_id}` |
| `cancel_job` | `POST /v1/jobs/{job_id}/cancel` |
| `ask_video` | `POST /v1/answer` |
| `get_moment` | `GET /v1/videos/{video}/moment` |
| `get_video_info` | `GET /v1/videos/{video}` |
| `get_timeline` | `GET /v1/videos/{video}/timeline` |
| `summarize_video` | `POST /v1/videos/{video}/summarize` |
| `compare_videos` | `POST /v1/videos/compare` |
| `search_videos` | `GET /v1/search?q=` |
| `list_videos` | `GET /v1/videos` |
| `report_mistake` | `POST /v1/lessons` |
| `stats` | `GET /v1/stats` |
| `extract_chapters` | `GET /v1/videos/{video}/chapters` |
| `extract_bug_report` | `GET /v1/videos/{video}/bug-report` |
| `analyze_hook` | `GET /v1/videos/{video}/hook` |
| `watch_batch` | `POST /v1/batch` |
| `generate_viewer` | `POST /v1/videos/{video}/viewer` |
| `library_synthesize` | `POST /v1/library/synthesize` |
| `library_overview` | `GET /v1/library/overview` |
| `doctor` | `POST /v1/doctor` |
| `check_source` | `GET /v1/videos/{video}/freshness` |
| `execution_plan` | `GET /v1/plan` |

When `WATCHSKILL_API_BEARER_TOKEN` is set, every REST request must include
`Authorization: Bearer <token>`; binding non-loopback hosts without a bearer
token is refused.

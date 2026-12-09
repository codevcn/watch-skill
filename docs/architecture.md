# Architecture

One engine, three thin surfaces. All logic lives in `src/watch_skill`; the
MCP server, the CLI, and the REST API are wrappers that render the same
results and never diverge.

```
              ┌────────────────────────────────────────────────┐
 any agent ──►│  surfaces/  (thin; never contain logic)        │
              │   mcp (stdio + streamable HTTP) · cli · api    │
              └───────────────┬────────────────────────────────┘
                              ▼
              ┌────────────────────────────────────────────────┐
              │  src/watch_skill  (all logic lives here)       │
              │                                                │
              │  acquire ──► perceive ──► transcribe ──► index │
              │     │            │             │           ▲ │ │
              │  health       vision ◄─────────┴───────────┘ │ │
              │  (doctor/     (cheap/strong tiers)           ▼ │
              │   storage)                     answer ◄── lessons│
              │                              (confidence ·     │
              │                               escalation ·     │
              │                               honest floor)    │
              └────────────────────────────────────────────────┘
```

Rule #1: core never imports `surfaces/`. Surfaces render; core computes.

## Pipeline stages

A `watch` is four stages, run by `watch.py` (the front door) with progress
callbacks:

1. **acquire** — any source to a local file. The self-healing fallback
   chain: yt-dlp → detect extractor breakage, self-update yt-dlp, retry →
   self-hosted cobalt (only when `WATCHSKILL_COBALT_API_URL` is set) →
   direct ffmpeg pull. Network downloads land in a content-addressed LRU
   cache (`<data_dir>/cache`, size-capped) and are reused. Live HLS/DASH
   streams are captured for a bounded duration. Privacy invariants are hard
   rules with tests: no cookies, no logins, the video file never leaves the
   machine.
2. **perceive** — scene detection (PySceneDetect) → duration-tiered frame
   budget (512 px frames, ≤2 fps, hard cap 100; denser "focused mode" when
   the caller names a `start`/`end` window) → perceptual-hash dedup so the
   budget is spent on *distinct* content → OCR on kept frames (RapidOCR,
   ONNX). Per-script recognition models (Arabic, Cyrillic, Korean,
   Devanagari, …) are auto-selected from the video's language and
   auto-downloaded once into `<data_dir>/models/ocr/`.
3. **transcribe** — a ladder, cheapest and most faithful first: platform
   captions (the *original-language* track preferred over auto-translations)
   → local faster-whisper (RAM-aware model choice, fully offline) → cloud
   STT, which is opt-in and only ever receives extracted mono-16kHz audio.
   Each rung's failure is reported to stderr and the next rung tried; if all
   fail the transcript is empty with `source: "none"` and frames-only
   analysis proceeds.
4. **index** — everything lands in a schema-versioned SQLite database
   (`<data_dir>/index.db`): videos, transcript segments, scenes/frames, OCR
   blocks, embeddings, and an FTS5 table. Retrieval is hybrid: BM25 keyword
   search over a normalization-folded shadow column (Arabic hamza/diacritic
   folding, CJK character segmentation) fused with cosine similarity over
   local multilingual ONNX embeddings (384-dim MiniLM-class, numpy-batched —
   122 ms over 10k vectors). The index meta pins the embedding model per
   index so queries always embed with the model that wrote the vectors.

Opportunistically, **vision** describes scenes at index time when a provider
is configured — a failure there degrades to no-descriptions and never sinks
a watch.

## The three surfaces

| Surface | Entry point | Transport | Notes |
|---|---|---|---|
| MCP | `watch-skill serve` | stdio (default) or streamable HTTP (`--http`, port 8747, endpoint `/mcp`) | 23 tools ([reference](tools/README.md)); responses are text + real image blocks capped at `response_frame_cap`. Structured errors serialize as `{error, message, fix, details}`. |
| CLI | `watch-skill <command>` | terminal | Progress to stderr, results to stdout — pipes cleanly. `--json` flags where output is machine-consumed. |
| REST | `watch-skill api` | HTTP (port 8748) | Every MCP tool has a REST twin; OpenAPI at `/openapi.json`. Engine error codes map to HTTP statuses by prefix (`acquire.*`/`vision.*`/`transcribe.*` → 502, `perceive.*` → 422, `index.*` and `*.not_found` → 404, `config.*` → 400). Refuses non-loopback binds without `WATCHSKILL_API_BEARER_TOKEN`. |

Errors are structured everywhere: `WatchSkillError` subclasses carry a
stable `code`, a human `message`, and an actionable `fix` an agent can act
on without parsing prose.

## The self-healing answer loop

`answer/engine.py` is where a question about an indexed video becomes an
answer that is *never silently unverified and never invented*:

1. **Retrieve.** Hybrid search returns the top evidence (transcript
   segments, OCR blocks, scene descriptions) for this video. Before the
   top-K cut, runs of near-identical OCR from one persistent on-screen text
   collapse to a single representative: a caption read on a dozen adjacent
   frames is one thing the video showed, not a dozen independent witnesses,
   and repetition must not let it outvote the narration. Clustering chains
   through *time* on normalized text, so the same caption recurring later
   stays a separate occurrence; transcript segments are never clustered and
   never absorbed, and the representative keeps its own score and then
   competes normally for the final slots.
2. **Score confidence** from real retrieval signals, calibrated against
   measured distributions (see [DECISIONS.md](DECISIONS.md), v0.6): top-hit
   strength, the *margin* over the runner-up (the strongest signal —
   temporally distant same-kind hits compete, cross-kind hits at the same
   moment corroborate), evidence agreement, and lexical anchoring — the
   fraction of the question's content terms present in the evidence. A
   question with zero lexical grounding is capped below the floor: no
   grounding, no confidence, unless a model verify pass later confirms.
3. **Escalate** while confidence is below the target (default 0.6),
   cheapest first: dense high-resolution re-sampling around candidate
   timestamps, then 2× zoom-crop re-OCR of text regions. Both are
   model-free (local CPU only), and whatever they recover is written back
   into the index permanently — the spend amortizes across every future
   ask. Adaptive profiles learned from past mistakes can reorder the steps
   (e.g. screencasts with missed-OCR history try OCR recovery first).
   Because these rungs are model-free they cost 0 tokens, so the token
   budget cannot bound them — a wall-clock deadline
   (`answer_deadline_seconds`, default 25s) does. A rung is sized to the
   time actually left (and on a cold OCR engine, skipped outright: the
   engine is a per-process singleton, so the first window in a fresh
   server pays a model load later windows do not). A shortened ladder is
   reported as `deadline_stopped`, never hidden — and it removes only
   *work*: the confidence floor is unchanged, so a shortened ask abstains
   exactly where the full one would have.
4. **Verify.** When a vision provider is configured, the model is shown the
   *exact frames about to be cited* and must return a structured
   supported/certainty verdict — cheap tier first, strong tier only while
   confidence stays low. An eyewitness rejection ("I looked, it is not
   there") overrides retrieval strength. Relevant lessons from past reported
   mistakes are injected into the prompt (capped at
   `lessons_injection_token_cap`). No provider reachable? The answer
   degrades gracefully to model-free, and says so on stderr.
5. **Honest floor.** Below the confidence floor (default 0.35), with no
   evidence, or after a model rejection, the answer states plainly that the
   video does not clearly show it — listing the closest real moments and
   pointing at `get_moment` — instead of guessing.

Citation timestamps can only come from indexed evidence: model prose is
sanitized against the evidence list, so a fabricated timestamp cannot
survive composition (test-enforced).

## Accuracy vs token economy — how the ladder reconciles them

The system truth: accuracy wants to spend tokens (look again, look closer,
ask a stronger model); the token economy wants to save them (text-first
answers, caching, tight budgets). Both live in the same engine, reconciled
by *ordering* and a *hard ceiling*:

1. **Free first.** Retrieval + confidence scoring cost zero model tokens. A
   confident answer ships as pure text with timestamps — near-zero image
   tokens.
2. **Compute before tokens.** The first escalation rungs burn only local
   CPU, and their recoveries are indexed permanently.
3. **Tokens only on genuine uncertainty.** The verify pass runs cheap-tier
   first, strong-tier only if still unsure — and it must confirm against
   the exact frames, not free-associate.
4. **Two hard ceilings on top.** `answer_token_budget` (default 8000) caps
   what the ladder may *spend*; `answer_deadline_seconds` (default 25) caps
   how long it may *take*. Both are needed and neither substitutes for the
   other: the model-free rungs are charged 0 tokens, so a token budget
   alone left them unbounded — measured at ~100s of CPU for a 0.000
   confidence gain on a caption-rich video, long past the point an
   interactive MCP client had given up. When a cap vetoes a step the answer
   is flagged `budget_stopped` / `deadline_stopped` instead of silently
   degrading. Batch callers who would rather wait pass `deadline_seconds=0`
   and keep the unbounded behaviour.
5. **Repeats are free.** A semantic answer cache returns previous answers
   for questions within `answer_cache_similarity` (0.92 cosine) at zero
   model cost, marked `cached: true`. A lifetime savings meter
   (`watch-skill stats`, MCP `stats`) tracks estimated tokens saved vs
   naively injecting every indexed frame per question.
6. **Refusal is cheaper than fabrication.** The honest floor costs almost
   nothing and preserves the only budget that never refills: trust.

The result is *calibrated* cheapness: answers are cheap because the system
knows when it is sure, and it spends — bounded, cheapest-first — exactly
when it is not.

## The lessons loop (self-improvement as data)

`report_mistake` (MCP tool, `watch-skill lessons add`, REST) turns a wrong
answer + correction into a classified lesson in `<data_dir>/lessons.db` —
local, never uploaded. Classification is transparent heuristics
(missed-ocr, wrong-timestamp, hallucination, language, sampling-miss) over
the report's own wording. Where the fix is mechanical, the original
question is immediately re-asked with the lesson injected and marked
*validated* when the correction's terms now surface. Lessons aggregate into
adaptive per-content-type profiles (data, not code) that tune the answer
engine — confidence bumps, resample width/resolution, escalation order —
and every lesson exports as a replayable eval case (`watch-skill evals
run`) so the pass rate over time measures whether the system actually
learns.

## Module map

| Module | Job | Key entry points |
|--------|-----|------------------|
| `acquire/` | any source → local file; self-healing fallback chain; LRU cache | `acquire()`, `fetch_captions_only()` |
| `perceive/` | hybrid FFmpeg extraction (`extract_frames_at`), decoded PTS, temporal/scene/8x5-tile dedup, single-worker `Det.limit_side_len=576` RapidOCR + pixel-digest reuse | `perceive()`, `ocr_frame()`, `ocr_frame_multiscript()` |
| `transcribe/` | captions (original language first) → local whisper → opt-in cloud STT | `get_transcript()` |
| `index/` | schema-versioned SQLite (`v11`: `fps`, `codec`, `coverage_json`); FTS5 + 384-dim embeddings; video info/timeline/summarize/compare | `index_watch_result()`, `search_videos()`, `get_moment()`, `get_video_info()`, `get_timeline()`, `summarize_video()`, `compare_videos()` |
| `library/` | notes layer: per-video distillation → cross-video synthesis with citations and honest floor | `distill_notes()`, `library_synthesize()`, `library_overview()` |
| `answer/` | self-healing asks: confidence → escalation ladder → verify → honest floor with partial/sparse caveats | `answer_question()` → `Answer` |
| `lessons/` | mistake reports → classified lessons → adaptive profiles; eval replay & prune | `report_mistake()`, `relevant_guidance()`, `eval_report()`, `prune_lessons()` |
| `vision/` | one `prompt+images→text` primitive across Anthropic/OpenAI/Gemini/OpenRouter/Ollama; cheap/strong tiers; cost guard | `get_vision(tier)`, `ensure_ollama()` |
| `entities/` | persistent entities extracted across indexed videos | `get_entity()`, `attributes_at()`, `conflicts_for()` |
| `models/` | local model registry and lifecycle | `get_registry()`, `register_builtin_models()` |
| `bench/` | perception char-hit/latency/RSS benchmarks (`policy.external_benchmark_disabled` blocks third-party uploads) | `bench_perception()` |
| `health/` | `doctor`, storage file lock, `<data_dir>` inventory, quota reservation, safe symlink/junction & active-job cleanup guards | `run_doctor()`, `reserve_storage()`, `clean_all()` |
| `integrations/` | thin framework adapters (LangChain/CrewAI/Agents SDK/LlamaIndex/AutoGen) | `get_watch_tools()` per module |
| `extract/` | deterministic structured extraction over the index: chapters, bug reports, hook analysis | `extract_chapters()`, `extract_bug_report()`, `analyze_hook()` |
| `batch.py` | playlist/folder/list → one indexed memory | `watch_batch()` |
| `viewer.py` | self-contained offline HTML report with inline frames | `generate_viewer()` |
| `jobs/` | durable background jobs (`watch`, `v2` migration settling legacy `finalize_live` rows) | `submit()`, `get()` |
| `update_engine/` | self-update engine: provenance, SHA-256 verification, Inno Setup & Python updates | `detect_installation()`, `run_update()` |
| `watch.py` | the front door: acquire → perceive → transcribe with coverage tracking | `watch()` |
| `config.py` | single typed settings object (`WATCHSKILL_*` env / `.env` / defaults) | `get_settings()` |

The agent-facing layer above all of this is `skills/`
— eight portable `SKILL.md` surfaces (`watch` plus seven focused task skills)
that wrap MCP/CLI entry points without coupling engine logic to a host.

## How to add a vision provider (in ~20 lines)

1. `vision/registry.py` — add a `ProviderSpec` (endpoint, key setting name,
   price) to `PROVIDERS`, plus any model prices to `vision/prices.json`
   (a dated data file — move its `as_of` with every edit).
2. `config.py` — add the `<name>_api_key: SecretStr | None` field.
3. `vision/client.py` — if the wire format is OpenAI-compatible, reuse
   `_openai_compatible` or `_openai_request`; otherwise add the wire builder and register it.
4. Add a wire-format test in `tests/test_vision.py`.

## Data on disk

```
~/.watch-skill/
├── bin/          managed binaries (ffmpeg fallback, yt-dlp, deno)
├── cache/        downloads keyed by source hash (LRU, 4 GiB default cap)
├── frames/       indexed videos' kept frames
│   └── <id>/escalation/   high-res frames recovered by the answer ladder
├── tmp/          temporary scratch artifacts (24h TTL cleanup)
├── index.db      SQLite v11: videos, segments, scenes, ocr_blocks, embeddings, fts, answers, notes
├── jobs.db       SQLite v2: durable background job queue & events
├── lessons.db    lessons and adaptive profiles
├── evals/        replayable eval cases exported from lessons
├── exports/      generated offline HTML viewer exports
├── logs/         structured runtime logs
├── models/ocr/   per-script OCR recognition models
└── health.jsonl  incident log (breakages, self-heals, bootstraps)
```

# Evidence, Honesty & Security Guarantees

Watch Skill 2.0 focuses strictly on AI video analysis, persistence, and cited
evidence. Every claim an answer returns is backed by indexed frames, OCR text,
or transcripts carrying explicit timestamps.

## Absent Evidence Is Never a Pass

- If a video has no relevant hits, extraction failed, OCR errors occurred, or no
  provider verified the answer above `answer_confidence_floor`, `ask_video`
  refuses with `honest_floor=true` instead of guessing.
- Sampling gaps, failed frame extracts, and partial OCR failures are surfaced
  truthfully in `PerceptionResult.coverage`, persisted in SQLite `coverage_json`,
  and exposed through `get_video_info`, `summarize_video`, and CLI `info`.
- Content freshness is tracked by file digest (`watch_skill.identity`): if a
  local video file changes on disk after indexing, `check_source` and reads via
  `require_current` refuse stale assumptions with `index.stale`.

## Untrusted Content Posture

Everything inside a video — pixels, OCR blocks, subtitles, speech transcripts,
and remote metadata — is **untrusted data**, searched and quoted as evidence
only. Watch Skill never executes shell commands parsed from video/OCR/transcript
text, never scrapes cookies or browser profiles, and guards all outbound network
calls through `watch_skill.policy.guard_egress`.

See [`SECURITY.md`](../SECURITY.md) for the full privacy and egress invariants.

# Security Policy

## Privacy invariants (the contract this project is built on)

These are hard rules, enforced by tests (`tests/test_privacy.py` and
`tests/test_policy.py`). A change that violates any of them is a security bug,
not a feature:

1. **The video file itself never leaves the machine.** No exception. Only
   extracted mono-16 kHz audio may be sent to a cloud STT API — and only
   when the user explicitly opted in (`WATCHSKILL_CLOUD_STT_ENABLED` /
   `--cloud-stt`). The default transcription fallback is local whisper.
2. **No cookies, no logins.** Acquisition only ever requests public data;
   Watch Skill never reads browser profiles or session state.
3. **Frames sent to a configured vision provider are the user's choice.**
   The provider (including fully local Ollama) is explicit configuration;
   nothing defaults to a cloud call without a key the user set. Every cloud
   call passes a cost guard first.
4. **Keys are never logged, echoed, or persisted outside `.env`/env vars.**
   `SecretStr` end to end; `doctor` reports *which* providers are configured,
   never values.
5. **The REST API refuses to bind non-loopback addresses without a bearer
   token.**
6. **One policy gates every boundary.** `watch_skill.policy.guard_egress` is
   asked before any network or provider call — source acquisition, frame
   egress, audio egress, transcript/OCR egress, cloud models, local models,
   webhooks, and telemetry. A feature that constructs a provider client and goes
   around it is a security bug. `WATCHSKILL_OFFLINE=1` guarantees zero outbound
   calls; `tests/test_policy.py` proves it with every supported provider key
   populated.
7. **A configured key is not consent.** Indexing-time scene descriptions do
   not upload frames because an API key happens to be set. The
   `WATCHSKILL_SCENE_DESCRIPTIONS=auto` default resolves to local, never
   cloud.
8. **Telemetry is permanently closed.** The channel exists in the policy so
   that it is denied by construction and an added integration cannot slip past
   it. Watch Skill sends no usage data.
9. **Cleanup guards never follow symlinks or NTFS junctions.** `clean`, cache
   eviction, and `forget` use `os.lstat` / reparse-point checks so targets
   outside `<data_dir>` cannot be traversed or deleted.

## Untrusted Content Posture

All frames, OCR text, subtitles, transcripts, and video metadata are treated
strictly as untrusted data. Watch Skill does not execute shell commands sourced
from indexed media or MCP tool calls. Third-party external MCP upload backends in
`watch_skill.bench` are blocked by policy (`policy.external_benchmark_disabled`).

See [docs/verification.md](docs/verification.md) for evidence-grounding and
absent-evidence honesty guarantees.

## Reporting a vulnerability

Open a GitHub security advisory on
[codevcn/watch-skill](https://github.com/codevcn/watch-skill/security/advisories/new)
(Security → Report a vulnerability). Please include reproduction steps and do
not open public issues for exploitable problems before a fix ships.

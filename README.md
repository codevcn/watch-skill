<!-- mcp-name: io.github.codevcn/watch-skill -->
<div align="center">

<img src="docs/assets/watch-skill-logo.svg" alt="Watch Skill — Dot Matrix Iris logo" width="96">

# Watch Skill v2.0

**Local-first AI Video Analysis Engine for AI agents.**

**Watch Skill** turns local video files, direct media URLs, and 1800+ supported platforms into a persistent, searchable index of deduplicated frames, decoded PTS timestamps, on-screen OCR, and speech transcripts. Built for multimodal coding agents via a **23-tool MCP server**, **CLI (`--json`)**, **REST API**, and **Python SDK** — with zero telemetry and a Windows 1-Click Installer.

<br>

**Distribution & Releases**

[![Release](https://img.shields.io/github/v/release/codevcn/watch-skill?label=release%20(v2.0.0)&color=blue&logo=github)](https://github.com/codevcn/watch-skill/releases)
[![Windows Release](https://img.shields.io/badge/Windows-1--Click%20MCP%20%26%20CLI%20Installer-0078D6?logo=windows&logoColor=white)](https://github.com/codevcn/watch-skill/releases)
[![License](https://img.shields.io/github/license/codevcn/watch-skill)](LICENSE)

**Python · PyPI**

[![watch-skill on PyPI](https://img.shields.io/pypi/v/watch-skill?label=watch-skill&logo=pypi&logoColor=white)](https://pypi.org/project/watch-skill/)
[![PyPI downloads](https://img.shields.io/pypi/dm/watch-skill?label=downloads%2Fmonth&color=blue)](https://pypistats.org/packages/watch-skill)
[![Python versions](https://img.shields.io/pypi/pyversions/watch-skill?logo=python&logoColor=white)](https://pypi.org/project/watch-skill/)

**Quality Gates & Agents**

[![CI](https://github.com/codevcn/watch-skill/actions/workflows/ci.yml/badge.svg)](https://github.com/codevcn/watch-skill/actions/workflows/ci.yml)
[![Windows Packaging](https://github.com/codevcn/watch-skill/actions/workflows/packaging-windows.yml/badge.svg)](https://github.com/codevcn/watch-skill/actions/workflows/packaging-windows.yml)
[![Agent Skills](https://www.skills.sh/b/codevcn/watch-skill)](https://www.skills.sh/codevcn/watch-skill/watch)
[![MCP](https://img.shields.io/badge/MCP-stdio%20%C2%B7%20HTTP-8A2BE2)](docs/agents/README.md)

[Start Here](#start-here) ·
[Windows 1-Click](#windows-1-click-installer) ·
[Agent Integration](#ai-agent-integration--protocol) ·
[Architecture](#how-it-fits-together) ·
[CLI Reference](#cli-command-reference) ·
[Storage & Quotas](#storage-lifecycle--quotas) ·
[Attribution](#acknowledgements--upstream-attribution)

</div>

---

## Pure AI Video Analysis Engine

Watch Skill focuses exclusively on fast, accurate, offline-capable video understanding:

- **Hybrid Perception Engine**: Adaptive grouped FFmpeg single-pass decode + bounded sparse fast-seeks (`extract_frames_at`), truthful decoded container `pts_time` across CFR, VFR, and non-zero-start containers (`.mp4`, `.ts`), explicit timestamp protection, temporal + scene-scoped + 8x5 tile pixel-delta deduplication (preserving returning scenes and small localized UI diffs), and single-worker RapidOCR (`Det.limit_side_len=576`) with lossless pixel-digest reuse.
- **Persistent Video Memory**: Content-addressed SQLite FTS5 + 384-dim semantic vector store (`~/.watch-skill/index.db`) with schema-versioned migrations, coverage/partial-error reporting, video metadata/timeline/summary inspection (`get_video_info`, `get_timeline`, `summarize_video`, `compare_videos`), and cross-video synthesis.
- **Storage Lifecycle & Quotas**: Cross-process lock, 10 GiB default `data_dir` quota and 4 GiB download-cache LRU cap, 2 GiB free-disk guard (`storage.quota_exceeded`), active-job and NTFS junction/symlink cleanup guards, and explicit video eviction (`clean --evict-videos --yes`).
- **Four Thin Surfaces**: One shared core exposed over **MCP** (23 tools), **CLI** (`--json`), **REST** (`/v1/*`), and **Python**.

---

## Start here

| You have | You want | Recommended path |
| --- | --- | --- |
| **Windows (Zero Python/Node)** | 1-Click native installation & updates | [Windows 1-Click Installer](#windows-1-click-installer) |
| **AI Agent (Antigravity, Claude Code, Cursor, Codex)** | MCP server, skills library & JSON CLI | [AI Agent Integration](#ai-agent-integration--protocol) |
| **Python 3.11, 3.12 or 3.13** | Core engine CLI, MCP server, REST API | [Python & CLI Quickstart](#python--cross-platform-cli) |

---

## Windows 1-Click Installer

Download the installer from **[GitHub Releases](https://github.com/codevcn/watch-skill/releases)** (latest `core-v*` release):

| Asset | Type | Description |
|---|---|---|
| `watch-skill-installer.exe` | Setup Wizard | Installs `watch-skill.exe` (`watch-skill serve` MCP server + CLI) and `_internal/` to `%LOCALAPPDATA%\Programs\watch-skill`, deploys the consolidated `watch` skill cleanly (while removing stale v1.x managed skills), registers MCP servers, updates User `PATH`, and registers Windows Uninstaller. |
| `watch-skill-uninstaller.exe` | Clean Uninstaller | Removes the application directory (`_internal/`), cleans User `PATH`, and removes marker-managed skills. |
| `SHA256SUMS.txt` | Verification | SHA-256 checksums for all release installers. |

### 1-Click Installation Steps

1. Download `watch-skill-installer.exe` from **[GitHub Releases](https://github.com/codevcn/watch-skill/releases)**.
2. Double-click to run (no admin rights required). Bundles the 23-tool MCP server (`watch-skill serve`) and deploys the `watch` skill.
3. Verify in PowerShell:
   ```powershell
   watch-skill --version
   watch-skill doctor --json
   watch-skill setup --yes
   watch-skill watch "<video-url-or-file>"
   ```

---

## AI Agent Integration & Protocol

### Installing the Agent Skills Library

Watch Skill consolidates its workflows into **eight portable skills** (`skills/watch/SKILL.md` plus seven focused task skills):

```bash
npx skills add codevcn/watch-skill -g
```

Or copy the consolidated `/watch` entrypoint manually into Antigravity (`~/.gemini/config/skills/watch/SKILL.md`) or Claude Code (`~/.claude/skills/watch/SKILL.md`).

### Agent CLI Protocol & Inspection

1. **Deterministic `--json` Envelopes**: Pass `--json` to `watch`, `ask`, `moment`, `info`, `timeline`, `summarize`, `compare`, `search`, `list`, `stats`, `clean`, or `config`.
2. **Visual Grounding via `frame_paths`**: Returned image paths let multimodal agents read exact extracted frames directly.
3. **Structured Errors (`code` + `fix`)**: Every error includes a stable error code and remediation instruction.
4. **Secret Redaction**: Configure credentials with `watch-skill config set WATCHSKILL_<KEY> <VAL>` and verify via `watch-skill config list --json`.

---

## Python & Cross-Platform CLI

Requires Python 3.11, 3.12, or 3.13:

```bash
# Ephemeral run via uvx
uvx --from "watch-skill[cli]" watch-skill --help

# Or persistent install via pip / pipx
pip install 'watch-skill[standard]'   # frames, OCR, retrieval, MCP (23 tools)
pip install 'watch-skill[all]'        # adds local Whisper + REST API
watch-skill doctor --fix              # checks and bootstraps ffmpeg / yt-dlp / deno
```

Start the MCP server over stdio or HTTP:

```bash
watch-skill serve                     # stdio MCP server (23 tools)
watch-skill serve --http              # streamable HTTP on 127.0.0.1:8747
```

---

## How it fits together

```mermaid
flowchart LR
  Agent["AI Agent<br/>MCP · CLI · REST · Python"] <--> Engine["Watch Skill Engine<br/>src/watch_skill"]
  Engine --> Acq["acquire<br/>yt-dlp · cobalt · ffmpeg · cache"]
  Acq --> Perc["perceive<br/>hybrid decode · PTS · tile-dedup · RapidOCR"]
  Perc --> Trans["transcribe<br/>captions · local whisper · opt-in STT"]
  Trans --> Idx[("index<br/>SQLite FTS5 + 384d vectors + coverage")]
  Idx --> Ans["answer & extract<br/>confidence · escalation · honest floor · viewer"]
  Engine --> Store["health/storage<br/>quota lock · inventory · clean"]
```

Read more in **[architecture](docs/architecture.md)**, **[evidence & honesty](docs/verification.md)**, and **[all 23 tools](docs/tools/README.md)**.

---

## CLI Command Reference

| Command | Usage | Description |
|---|---|---|
| `doctor` | `watch-skill doctor [--fix] [--json]` | Diagnose binaries, OCR models, index health, and storage quotas. |
| `watch` | `watch-skill watch <source> [--start T --end T] [--timestamps ...] [--json]` | Ingest and index a video into frames, OCR, transcripts, and coverage metadata. |
| `ask` | `watch-skill ask <video_id> "<query>" [--json]` | Self-healing question answering with timestamped evidence. |
| `moment` | `watch-skill moment <video_id> <timestamp> [--window S] [--json]` | Focused frame + transcript + OCR window around a timestamp. |
| `info` | `watch-skill info <video_id> [--json]` | Inspect metadata, FPS, codec, freshness, and sampling coverage. |
| `timeline` | `watch-skill timeline <video_id> [--json]` | Paginated timeline across scenes, frames, OCR, and transcript segments. |
| `summarize` | `watch-skill summarize <video_id> [--json]` | Bounded summary and key highlights from the persistent index. |
| `compare` | `watch-skill compare <v1> <v2> [--criteria ...] [--json]` | Side-by-side comparison across 2–5 indexed videos. |
| `search` | `watch-skill search "<query>" [--json]` | Hybrid BM25 + semantic search across all indexed videos. |
| `list` | `watch-skill list [--json]` | List indexed videos and revisions. |
| `stats` | `watch-skill stats [--disk] [--cost] [--json]` | Token savings meter, cost breakdown, and full `<data_dir>` disk inventory. |
| `clean` | `watch-skill clean --all [--dry-run] [--json]` | Bounded cache LRU, orphan frames, expired temp cleanup, or explicit `--evict-videos --yes`. |
| `config` | `watch-skill config {get\|set\|list\|path}` | Manage configuration with automatic secret masking. |
| `update` | `watch-skill update [--check] [--dry-run] [--json]` | Self-update installed Windows distribution safely. |
| `serve` | `watch-skill serve [--http]` | Launch the 23-tool MCP server. |

---

## Storage Lifecycle & Quotas

Watch Skill accounts for all files inside `~/.watch-skill/` (or `WATCHSKILL_DATA_DIR`):

- **Default Limits**: `data_max_bytes = 10 GiB`, `cache_max_bytes = 4 GiB`, `data_warn_ratio = 0.8`, `min_free_bytes = 2 GiB`, `temp_ttl_seconds = 86400`, `auto_evict_indexed = false`.
- **Safe Reclamation**: `watch-skill clean --all` prunes cache entries past `cache_max_bytes`, orphan frames, expired `tmp/` files, and interrupted `.deleting.*` tombstones under a cross-process file lock — skipping active jobs and external symlinks/NTFS junctions.
- **Explicit Video Eviction**: Indexed videos are never deleted automatically unless `WATCHSKILL_AUTO_EVICT_INDEXED=true` or you run `watch-skill clean --evict-videos --yes`.

---

## Examples

Browse all 14 examples in **[examples/](examples/README.md)**:

| Category | Examples |
| --- | --- |
| Learn the core | [01 Watch and ask](examples/01-watch-and-ask) · [02 Focused moment](examples/02-focused-moment) · [03 Cross-video search](examples/03-cross-video-search) |
| Build with agents | [06 MCP and REST](examples/06-agent-integration) · [09 Framework adapters](examples/09-framework-adapters) · [15 Private offline workflow](examples/15-private-offline-workflow) |
| Understand & organise | [05 Multilingual Arabic](examples/05-multilingual-arabic) · [10 Structured extraction](examples/10-structured-extraction) · [11 Batch mode](examples/11-batch-mode) · [12 Library memory](examples/12-library-memory) · [16 Shareable viewer](examples/16-shareable-viewer) |
| Improve & verify honesty | [07 Lessons and stats](examples/07-lessons-and-stats) · [13 Self-improvement](examples/13-self-improvement) · [17 Freshness and offline](examples/17-freshness-and-offline) |

---

## Upstream Reference Benchmarks (v1 Historical)

> **Note:** The comparison figures below come from the historical upstream v1.x evaluation methodology in [`benchmarks/video_backends/README.md`](benchmarks/video_backends/README.md) and have not been re-run against live remote APIs for v2.0.0. Local v2.0.0 throughput, OCR, and cache benchmarks are executed separately from the offline repo benchmark suite.

---

## Local Development & Testing

```bash
uv sync --extra all
uv run pytest -m "not network"
uv run ruff check .
```

To build Windows executables locally (`dist/watch-skill/`):

```powershell
uv run pyinstaller --clean packaging/watch-skill.spec
iscc packaging/windows/watch-skill-installer.iss
iscc packaging/windows/watch-skill-uninstaller.iss
```

---

## Documentation

| Guide | Description |
| --- | --- |
| [Getting started](docs/getting-started.md) | Install, first watch, first agent connection |
| [Configuration](docs/configuration.md) | Environment variables, quotas, providers |
| [Tool reference](docs/tools/README.md) | All 23 MCP tools and their REST/CLI twins |
| [Evidence & honesty](docs/verification.md) | Grounded answers, absent-evidence refusal, security posture |
| [Architecture](docs/architecture.md) | Engine stages, surfaces, storage design |
| [Agent matrix](docs/agents/README.md) | Per-client setup and verification status |
| [Troubleshooting](docs/troubleshooting.md) | Dependency repair and runtime diagnostics |
| [Cost](docs/cost.md) | Token savings and provider cost controls |
| [Comparison](docs/comparison.md) | Trade-offs vs alternatives |
| [Ecosystem](docs/ecosystem.md) | Agent skills directories and integrations |

---

## Acknowledgements & Upstream Attribution

This repository is maintained by **[codevcn](https://github.com/codevcn)**, building upon original foundations by **[oxbshw](https://github.com/oxbshw)** at [oxbshw/watch-skill](https://github.com/oxbshw/watch-skill) under the **[MIT License](LICENSE)** (`Copyright (c) 2026 oxbshw`).

See [`LICENSE`](LICENSE) and [`SECURITY.md`](SECURITY.md) for license terms and security/privacy guarantees.

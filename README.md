# session-to-obsidian

[![CI](https://github.com/timo9378/session-to-obsidian/actions/workflows/ci.yml/badge.svg)](https://github.com/timo9378/session-to-obsidian/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/session-to-obsidian.svg)](https://pypi.org/project/session-to-obsidian/)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Turn a **Claude Code**, **GitHub Copilot Chat**, **Codex CLI**, or **Antigravity CLI** session into an Obsidian note that is organized **by topic**, easy to browse, good for writing from, and useful as a memory layer your AI can recall after a context compaction.

简体中文说明见 **[README.zh-CN.md](README.zh-CN.md)**.

Not a verbatim log dump. It splits one session into **coherent topic threads** (not time slices). Under each topic: *what you asked + the assistant's full narrative + the tools/files/screenshots involved*, with a table of contents on top — plus a cross-session `INDEX.md`.

## Why

One AI coding session often does several unrelated things (fix a bug, tweak some UI, detour into something else). Later you want to find "how did I solve that thing" — and a timeline is useless, because what you remember is the **topic**, not the timestamp. This tool uses an LLM to cluster steps into topics so the note is organized the way you remember it.

The first audience is the author's own future self (a tool you keep using); open source is a bonus.

## Install

```bash
pipx install session-to-obsidian
```

Topic clustering defaults to `--cluster auto`, which detects the active host agent harness and spawns a fresh isolated headless process (**Claude Code** `claude`, **Codex CLI** `codex`, or **Antigravity CLI** `agy`), falling back to the first available CLI on `PATH` — no API key, uses your existing subscription. You can also choose a harness explicitly via `--cluster claude|codex|agy` (`claude_cli` remains a backward-compatible alias), or use `s2o cluster-prompt` + `--topics <json>` to delegate clustering to a fresh isolated subagent or custom harness. Without any supported CLI, it still works and degrades to time-slicing (see below).

## Usage

```bash
# A Claude Code session (jsonl lives in ~/.claude/projects/<proj>/<uuid>.jsonl)
s2o import ~/.claude/projects/myproj/abc123.jsonl --vault ~/Obsidian

# A Copilot Chat session (VS Code's chatSessions/<uuid>.jsonl append-log)
s2o import "~/…/workspaceStorage/<hash>/chatSessions/<uuid>.jsonl" --vault ~/Obsidian

# A Codex CLI session (jsonl lives in ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl)
s2o import "$HOME/.codex/sessions/2026/12/04/rollout-2026-12-04T12-00-00-019ae4c0-1234-7890-8abc-0123456789ab.jsonl" --vault "$HOME/Obsidian"

# An Antigravity CLI conversation (SQLite lives in ~/.gemini/antigravity-cli/conversations/<id>.db)
s2o import "$HOME/.gemini/antigravity-cli/conversations/019ae4c0-1234-7890-8abc-0123456789ab.db" --vault "$HOME/Obsidian"

# Output language (labels + generated titles). Default: zh-CN
s2o import <file> --vault ~/Obsidian --lang en

# Pick a specific clustering harness (default: auto = active host harness or first available CLI)
s2o import <file> --vault ~/Obsidian --cluster codex

# Two-stage external clustering (for hosts without a standalone CLI, e.g., Copilot Chat subagent)
s2o cluster-prompt <file> --vault ~/Obsidian -o prompt.txt
# After a fresh isolated subagent / custom harness writes topics.json:
s2o import <file> --vault ~/Obsidian --topics topics.json

# No LLM — pure time-segmentation (offline / no CLI harness)
s2o import <file> --vault ~/Obsidian --cluster time

# Rebuild the index only
s2o index --vault ~/Obsidian

# Migrate legacy flat or agent-only sessions into project/agent subdirectories (preview first with --dry-run)
s2o migrate --vault ~/Obsidian --dry-run
s2o migrate --vault ~/Obsidian
```

Replace the example paths with your session file and vault. Run `agy conversations list` to find the Antigravity conversation ID.

Source (Claude native / Copilot append-log / Codex rollout / Antigravity SQLite) is auto-detected. Output is organized by project and agent tool under `<vault>/90-Meta/sessions/<Project>/<Agent>/<date>-<source>-<title>/` (`<Project>` prefers the Git repository name, falls back to the workspace folder name or `Other`, and can be overridden with `--project`; `<Agent>` is `Claude/`, `Copilot/`, `Codex/`, or `Agy/`), containing a `.md` (recap), a `.canvas` (topic-grouped node graph), and — when the session produces user-facing deliverables — an `artifacts/` subfolder, plus a top-level `<vault>/90-Meta/sessions/INDEX.md` grouped by project, agent, and year-month. By default, `s2o import` archives user-facing text deliverables (Antigravity formal artifacts like `implementation_plan.md` / `walkthrough.md`, Orca `chat-scratch` interactive `.html`/`.svg`/`.md` visuals, and Claude Code `~/.claude/plans/*.md` / `ExitPlanMode` plans; 5 MiB per-file cap, excluding internal `scratch/` files and normal repo source files) into `<slug>/artifacts/`, lists them in the recap note, and rewrites `::orca-visual{...}` directives and machine-local absolute links into portable relative links (`--no-artifacts` disables this). Extracted images (`--images`, off by default) follow the same structure under `<vault>/_attachments/sessions/<Project>/<Agent>/<slug>/`. Set `S2O_VAULT` to skip `--vault`, `S2O_LANG` to set a default language, and `S2O_CLUSTER` to set a default clustering backend. Re-importing the same session replaces the previous note and attachments (deduped by an `originSessionId` stored in frontmatter across legacy 1-level, 2-level, and 3-level folders; text-only by default unless `--images` is passed; a hidden `.s2o-manifest.json` inside `artifacts/` protects user-added files and preserves previously archived artifacts if their temporary source files were cleaned up). In semantic clustering mode (`--cluster auto|claude|codex|agy` or external `--topics`), when a session has continued since the last import, s2o keeps its folder name and existing topic grouping and only clusters the new steps, so topic names stay stable across syncs; with no new steps it makes no model call at all. Use `--recluster` to re-cluster the whole session, or `--rename` to rename the folder from the new title. Use `s2o migrate` to move previously exported flat or agent-only sessions (and their local attachments) into `<Project>/<Agent>/` subdirectories safely, automatically looking up local source sessions (`~/.codex`, `~/.gemini/antigravity-cli`, `~/.claude`, and VS Code `workspaceStorage`) to backfill `project` metadata. Notes whose project cannot be resolved default to `Other/<Agent>/<slug>/` without writing `project: "Other"` into frontmatter (use `--skip-unknown-project` to keep them in place, or `--no-lookup` to skip local lookup; conflicts, mixed-ownership folders, and ambiguous paths are skipped without overwriting).

## How it works

```
detect source → adapter restores steps → extract "ask + files + first-line gist"
   → cluster (LLM) → render .md/.canvas → update INDEX.md
```

Clustering only feeds the LLM **the ask list + each step's touched filenames + the assistant's first line** (never the full transcript), so token use is bounded. Compound asks go to their dominant topic; topics may be non-contiguous in time; each step keeps its original number.

## Limitations

- **Topic clustering needs an agent harness** (built-in headless CLIs: `claude`, `codex`, `agy`; or external `cluster-prompt` + `--topics` with an isolated subagent). Without one, it falls back to `--cluster time`.
- Images are not extracted by default (`--images` to enable). By Obsidian convention images live under `_attachments/` (gitignore them; sync via Syncthing to avoid bloating git). Text deliverables (plan `.md`, interactive `.html`, etc.) are archived into `<slug>/artifacts/` by default (5 MiB per-file cap; pass `--no-artifacts` to disable).
- Codex and Antigravity are read from their private on-disk formats (Codex rollout JSONL, Antigravity protobuf-in-SQLite). If an upstream CLI changes the format, the adapter may need an update; `--source codex|agy` can force the right reader.
- Topic names / titles are LLM-generated; quality depends on the model. Re-run a single session to regenerate.

## Development

```bash
pip install pytest -e .
pytest
```

## License

MIT — see [LICENSE](LICENSE).

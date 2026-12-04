# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/), and this project adheres to
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Import OpenAI Codex CLI sessions (`~/.codex/sessions/**/rollout-*.jsonl`). Reads user
  and assistant messages, tool calls, and inline images; harness-injected context
  (`<environment_context>`, `AGENTS.md`, developer instructions) is skipped.
- Import Antigravity CLI (`agy`) conversations
  (`~/.gemini/antigravity-cli/conversations/<id>.db`). Decodes the SQLite step store's
  protobuf payloads (user input, planner response, tool calls, images, timestamps)
  with the standard library only.
- `--source codex|agy` for explicit selection; both formats are auto-detected.

### Fixed
- CLI output is forced to UTF-8, so `✓`/`⚠` and Chinese text no longer crash on
  Windows consoles or pipes using a legacy code page (e.g. cp936).

### Changed
- Chinese documentation and CLI status messages are now Simplified Chinese. The
  secondary README is renamed from `README.zh-TW.md` to `README.zh-CN.md`; Traditional
  Chinese note output is still available with `--lang zh-TW`.

## [0.3.0] - 2026-10-13

### Changed
- Re-importing a session that has continued since the last import keeps its existing
  topic grouping and only clusters the new steps, assigning each to an existing topic
  (name kept verbatim) or a new one. Topic names no longer change on every sync, and a
  re-import with no new steps makes no model call. Falls back to full clustering when the
  previous note no longer matches the session's steps or was time-segmented; if clustering
  the new steps fails, they go under "Other" instead of degrading the whole note.
  Pass `--recluster` to re-cluster the whole session.

## [0.2.1] - 2026-10-03

### Fixed
- Extract images the agent itself viewed, not only images pasted by the user. When
  the agent saves a screenshot (e.g. Playwright) and opens it with Read, or uses a
  browser tool, the image is stored inside a `tool_result` block, which was skipped.
  Duplicate screenshots (the same image read several times) are kept once.
- Agent-viewed images are written as `agent_NNN.*`, numbered separately from
  user-pasted `shot_NNN.*`, so re-importing keeps existing `shot_` numbers stable.

## [0.2.0] - 2026-10-03

### Changed
- Re-importing a session now keeps its existing folder name instead of renaming it
  from the newly clustered title, which broke wikilinks and external references.
  Pass `--rename` to opt back into renaming, or `--slug` to set a name explicitly.

### Fixed
- Each step's intent is capped at 300 characters in the clustering input. A step
  containing a huge pasted prompt (e.g. another session's step list) could dominate
  the input, and the model would copy its labels as topic names.

## [0.1.1] - 2026-07-26

### Fixed
- Copilot: detect version-3 whole-file JSON sessions and restore code blocks from
  `textEditGroup` edits (previously rendered as empty blocks).
- Clustering runs `claude -p` in a temporary cwd and cleans up afterwards, so headless
  clustering sessions no longer appear in the Claude Code session picker.

### Added
- Helper converters for Cline / Roo Code and Gemini CLI sessions
  (`cline_to_claude.py`, `gemini_cli_to_claude.py`).

## [0.1.0] - 2026-06-19

Initial release.

### Added
- `s2o import <file> --vault <dir>` — import a Claude Code or GitHub Copilot
  Chat session into Obsidian as a topic-organized recap note + topic-grouped
  Canvas, and update a cross-session `INDEX.md`.
- Auto source detection: Claude native jsonl, Copilot Chat append-log (replayed).
- Semantic topic clustering via the local `claude` CLI (headless, no API key);
  `--cluster time` fallback with no LLM.
- Bilingual output (`--lang en|zh-TW`, default `en`; `S2O_LANG` env).
- Frontmatter `originSessionId` for dedupe — re-importing a session replaces it.
- `s2o index` to rebuild the index.

[Unreleased]: https://github.com/timo9378/session-to-obsidian/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/timo9378/session-to-obsidian/releases/tag/v0.1.0

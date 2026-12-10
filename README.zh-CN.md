# session-to-obsidian

[![CI](https://github.com/timo9378/session-to-obsidian/actions/workflows/ci.yml/badge.svg)](https://github.com/timo9378/session-to-obsidian/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/session-to-obsidian.svg)](https://pypi.org/project/session-to-obsidian/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

把一场 **Claude Code**、**GitHub Copilot Chat**、**Codex CLI** 或 **Antigravity CLI** 的对话 session，变成 Obsidian 里**按语义主题分区、可快速翻找、可给 Claude compact 后回想、可拿来写文章**的回顾笔记。

> English: **[README.md](README.md)**

不是逐字 log dump。它把一场 session 拆成**连贯的主题串**（不是时间段），每条主题底下是「我问 + 助手完整叙述 + 用到的工具/文件/截图」，顶部附目录，并维护一份跨 session 的 `INDEX.md` 索引。

## 为什么

AI coding 一场 session 常常一次解好几件事（修个 bug、顺手改 UI、中间插一段别的）。事后想翻「那个问题当时怎么解的」，时间轴没用——你记得的是**主题**，不是几点做的。这工具用 LLM 把步骤分到主题，让笔记按你记忆的方式组织。第一受众是作者本人；开源是顺手。

## 安装

```bash
pipx install session-to-obsidian
```

语义分群默认使用 `--cluster auto`：优先自动探测当前宿主智能体 harness 并新起一个隔离的 headless 进程（支持 **Claude Code** `claude`、**Codex CLI** `codex`、**Antigravity CLI** `agy`），探测不到时按本机可用 CLI 依次选用——零额外 API 密钥、直接用你现有订阅。也可以显式指定 `--cluster claude|codex|agy`（兼容旧名 `claude_cli`），或用 `s2o cluster-prompt` + `--topics <json>` 交由任意隔离 subagent / 自定义 harness 分群。本机无可用 CLI 时也能正常导出，分群自动退化为时间分段。

## 用法

```bash
# Claude Code session（jsonl 在 ~/.claude/projects/<项目>/<uuid>.jsonl）
s2o import ~/.claude/projects/myproj/abc123.jsonl --vault ~/Obsidian

# Copilot Chat session（VS Code 的 chatSessions/<uuid>.jsonl append-log）
s2o import "~/…/workspaceStorage/<hash>/chatSessions/<uuid>.jsonl" --vault ~/Obsidian

# Codex CLI session（jsonl 在 ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl）
s2o import "$HOME/.codex/sessions/2026/12/04/rollout-2026-12-04T12-00-00-019ae4c0-1234-7890-8abc-0123456789ab.jsonl" --vault "$HOME/Obsidian"

# Antigravity CLI 对话（SQLite 在 ~/.gemini/antigravity-cli/conversations/<id>.db）
s2o import "$HOME/.gemini/antigravity-cli/conversations/019ae4c0-1234-7890-8abc-0123456789ab.db" --vault "$HOME/Obsidian"

# 输出语言（标签 + 生成的标题），默认 zh-CN
s2o import <file> --vault ~/Obsidian --lang en

# 指定分群 harness（默认 auto 自动选用当前主智能体 harness 或本机可用 CLI）
s2o import <file> --vault ~/Obsidian --cluster codex

# 两段式外部化分群（适合无独立 CLI 的宿主，如 Copilot Chat 新起 subagent）
s2o cluster-prompt <file> --vault ~/Obsidian -o prompt.txt
# 由新起的隔离 subagent / 自定义 harness 按 prompt.txt 生成 topics.json 后：
s2o import <file> --vault ~/Obsidian --topics topics.json

# 不靠 LLM，纯时间分段（离线 / 无可用 CLI）
s2o import <file> --vault ~/Obsidian --cluster time

# 只重建索引
s2o index --vault ~/Obsidian

# 一键迁移历史扁平目录或旧 Agent 目录到 项目/Agent 两级目录（可先用 --dry-run 预览）
s2o migrate --vault ~/Obsidian --dry-run
s2o migrate --vault ~/Obsidian
```

将示例路径替换为实际的会话文件和笔记库路径。运行 `agy conversations list` 可以找到 Antigravity 会话 ID。

来源（Claude / Copilot / Codex / Antigravity）自动检测。输出按项目目录与 Agent 工具两级分类存放到 `<vault>/90-Meta/sessions/<Project>/<Agent>/<日期>-<来源>-<标题>/`（`<Project>` 优先取 Git 仓库名，非 Git 目录取工作区目录名，无法识别归入 `Other`，也可用 `--project` 手动指定；`<Agent>` 为 `Claude/`、`Copilot/`、`Codex/`、`Agy/`，内含 `.md`、`.canvas` 以及存在交付物时的 `artifacts/` 子目录），并在 `<vault>/90-Meta/sessions/INDEX.md` 按项目、工具与年月三级汇总索引；仅在开启 `--images` 时创建附件目录 `<vault>/_attachments/sessions/<Project>/<Agent>/<slug>/`。`s2o import` 默认自动归档对话中生成的用户可见文本产物（Antigravity 的 `implementation_plan.md` / `walkthrough.md` 等正式产物、Orca `chat-scratch` 交互式 `.html`/`.svg`/`.md` 及 Claude Code 计划 `.md`，单文件上限 5 MiB；排除 `scratch/` 草稿与普通项目源码）到 `<slug>/artifacts/`，并在主笔记中生成「产物」清单、将 `::orca-visual{...}` 与本机绝对路径改写为跨设备可用的相对链接（加 `--no-artifacts` 可关闭）。`S2O_VAULT` 可省 `--vault`，`S2O_LANG` 设默认语言，`S2O_CLUSTER` 设默认分群后端。重新导入同一场会自动取代旧版笔记与旧附件（靠 frontmatter 的 `originSessionId` 去重，同时兼容清理旧 1 层扁平、旧 2 层 Agent 及旧项目目录；默认纯文本导入，仅在加 `--images` 时重新抽图；`artifacts/` 内的隐藏清单 `.s2o-manifest.json` 会在重导时保护用户自定义文件并在源临时文件被清理后保留历史已归档产物）。在默认的语义分群模式（`--cluster auto|claude|codex|agy` 或外部 `--topics`）下，场次有续写时会沿用原本的文件夹名与主题分组、只为新增的步骤分群，主题名不会每次同步都变；没有新步骤就完全不调用模型。要整场重新分群加 `--recluster`，要按新标题改文件夹名加 `--rename`。历史版本导出的旧目录可用 `s2o migrate` 一键安全迁移并更新本地附件链接，自动按 `originSessionId` 反查本机默认会话目录（`~/.codex`、`~/.gemini/antigravity-cli`、`~/.claude`、VS Code `workspaceStorage`）补齐项目目录并回填 `project` frontmatter；未查到项目的旧笔记默认归入 `Other/<Agent>/<slug>/` 且不强写 `project: "Other"`（可用 `--skip-unknown-project` 保留原位，或 `--no-lookup` 关闭本机反查；遇到目标冲突、混合多会话目录或路径歧义会自动跳过，缺少本地附件时会保留原链接并给出警告）。

## 它怎么运作

```
检测来源 → adapter 还原步骤 → 抽「提问+文件名+助手首句」→ 分群（LLM）→ 渲染 .md/.canvas → 更新 INDEX.md
```

分群只喂**提问清单 + 该步文件名 + 助手首句**（不喂全文），token 有界。复合提问归主导主题、主题可跨时间非连续、每步保留原始步号。

## 限制

- **语义分群依赖可用的 agent harness**（内置支持 `claude`、`codex`、`agy` 无头 CLI，或通过 `cluster-prompt` + `--topics` 接入任意隔离 subagent）。离线或无可用 CLI 时会自动退回 `--cluster time`。
- 图片默认不抽（`--images` 开启）；图走 `_attachments/`（自行 gitignore + Syncthing，避免 git 变肥）。文本交付产物（计划 `.md`、交互式 `.html` 等）默认随会话归档到 `<slug>/artifacts/`（单文件上限 5 MiB，可用 `--no-artifacts` 关闭）。
- Codex / Antigravity 直接读其私有磁盘格式（Codex rollout JSONL、Antigravity 的 protobuf-in-SQLite）。上游 CLI 改格式时 adapter 可能需跟着更新；可用 `--source codex|agy` 指定读取器。
- 主题命名/标题由 LLM 生成，质量视模型而定；不满意可重跑单场。

## 开发

```bash
pip install pytest -e .
pytest
```

## License

MIT — 见 [LICENSE](LICENSE)。

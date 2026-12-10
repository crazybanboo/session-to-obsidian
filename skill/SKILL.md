---
name: session-to-obsidian
description: 把一场 Claude Code、GitHub Copilot、Codex 或 Antigravity 对话 session 导入 Obsidian，变成按语义主题分区、可翻找、可 recall 的回顾笔记。当用户说「把这场对话存进 obsidian / 导入 session / 做 session 回顾 / 重建 session 索引 / 查以前做过什么」时使用。
license: MIT
metadata:
  version: "0.3.0"
---

# session-to-obsidian

把一场 AI coding session（JSONL 或 SQLite）转换为 Obsidian 主题回顾笔记（`.md` + `.canvas`）并自动维护跨 session 索引 `INDEX.md`。

本 Skill 已内置完整、零第三方依赖的 `s2o` 纯 Python 运行包，无需全局执行 `pip` 或 `pipx` 安装。

## 运行方式

- **环境要求**：本机已安装 Python `>= 3.10`。
- **内置入口**：位于本 `SKILL.md` 同级目录下的 `scripts/s2o.py`（记作 `<skill_dir>/scripts/s2o.py`）。调用时请始终使用该脚本的绝对路径，以便从任意工作目录直接运行：
  - Windows（PowerShell / cmd）：`python "<skill_dir>/scripts/s2o.py" ...`
  - macOS / Linux：`python3 "<skill_dir>/scripts/s2o.py" ...`
- **版本确认**：`python "<skill_dir>/scripts/s2o.py" --version`
- **语义分群（Harness 路由规则）**：不要写死使用 Claude Code，按以下规则选择分群执行器：
  - **用户未提及分群工具时**：始终**新起一个当前主智能体自身的隔离 harness** 来做分群（不污染主会话上下文）：
    - 当前主智能体是 **Claude Code** → 传 `--cluster claude`（`s2o` 新起 headless `claude -p` 并清理临时会话）。
    - 当前主智能体是 **Codex** → 传 `--cluster codex`（`s2o` 新起 headless `codex exec --ephemeral`）。
    - 当前主智能体是 **Antigravity** → 传 `--cluster agy`（`s2o` 新起 headless `agy -p` 并清理临时会话）。
    - 省略 `--cluster`（默认 `--cluster auto`）时，`s2o` 也会自动探测当前宿主环境对应的主智能体 harness，探测不到时再按本机可用 CLI 依次选用。
    - 若当前主智能体没有内置 CLI 后端（如 **VS Code Copilot Chat**、Cursor 等），改走两段式：用 `cluster-prompt` 导出提示词 → 主智能体**新起一个隔离 subagent** 产出分群 JSON → 用 `--topics <json>` 回传给 `s2o import`。
  - **用户明确提及分群工具 / harness 时**（如“用 claude / codex / agy 分群”或“纯时间分段”）：严格按用户指定的传 `--cluster claude|codex|agy|time`；若用户指定的是内置列表之外的其他 harness，则同样走 `cluster-prompt` → 调用该 harness 新起隔离实例 → `--topics <json>` 回传。
  - **失败保护**：首次整场分群时，若 CLI 调用失败，默认会自动退回时间分段（加 `--no-fallback` 可禁止退回并直接报错）；续写重导时若新步骤分群失败，会保留既有主题分组并把新步骤暂归「其他」；若需完全离线执行可直接加 `--cluster time`。

## 导入一场 session

### 1. 定位 session 文件

根据用户指定的工具找到对应的会话文件（若用户说“刚那场 / 最近这场”，按修改时间倒序列出最新文件让用户确认或直接选取）：

- **Claude Code**：`~/.claude/projects/<项目>/<uuid>.jsonl`
- **GitHub Copilot Chat**：VS Code `workspaceStorage/<hash>/chatSessions/<uuid>.jsonl`
  - Windows：`%APPDATA%\Code\User\workspaceStorage\<hash>\chatSessions\<uuid>.jsonl`
  - macOS：`~/Library/Application Support/Code/User/workspaceStorage/<hash>/chatSessions/<uuid>.jsonl`
  - Linux：`~/.config/Code/User/workspaceStorage/<hash>/chatSessions/<uuid>.jsonl`
- **Codex CLI**：`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`
- **Antigravity CLI（agy）**：`~/.gemini/antigravity-cli/conversations/<id>.db`（可先运行 `agy conversations list` 查找会话 ID）

### 2. 确认 Obsidian Vault 路径

优先检查环境变量 `S2O_VAULT`；若未设置且用户未提供，先向用户确认 Vault 根目录路径。

### 3. 执行导入

按「语义分群（Harness 路由规则）」决定分群后端：用户未提及时传当前主智能体对应的 `--cluster <claude|codex|agy>`（或省略以使用 `--cluster auto` 自动探测当前宿主 harness）；用户有明确提及时传指定的 harness：

```bash
python "<skill_dir>/scripts/s2o.py" import "<session文件路径>" --vault "<vault根目录>" --cluster <harness>
```

若当前主智能体无内置 CLI 后端（例如 Copilot Chat），或用户指定了内置列表之外的 harness，改用两段式外部化分群：

```bash
# 1) 导出分群提示词（已存在旧笔记时自动生成增量提示词；若提示“没有新步骤”可直接跳到 import）
python "<skill_dir>/scripts/s2o.py" cluster-prompt "<session文件路径>" --vault "<vault根目录>" -o "<prompt文件>"

# 2) 新起一个隔离的主智能体 subagent（或用户指定的 harness），读取 <prompt文件> 并将纯 JSON 结果写入 <topics.json>

# 3) 传入 --topics 完成渲染与索引更新
python "<skill_dir>/scripts/s2o.py" import "<session文件路径>" --vault "<vault根目录>" --topics "<topics.json>"
```

- 来源自动检测（覆盖 Claude / Copilot / Codex / Antigravity），必要时可用 `--source claude|copilot|codex|agy` 显式指定。
- 输出到 `<vault>/90-Meta/sessions/<Project>/<Agent>/<日期>-<来源>-<标题>/`（含 `.md`、`.canvas`，以及在会话产出外部交付物时自动创建的 `artifacts/` 子目录：`<Project>` 优先取 Git 仓库名，非 Git 目录取工作区目录名，无法识别时归入 `Other`，也可用 `--project` 手动指定；`<Agent>` 按来源自动归入 `Claude` / `Copilot` / `Codex` / `Agy`），并自动更新 `<vault>/90-Meta/sessions/INDEX.md`（按项目目录 → Agent 工具 → 年月三级分组）。
- **产物自动归档**：默认将对话中生成的用户可见文本交付物（Antigravity 的 `implementation_plan.md` / `walkthrough.md` 等正式产物、Orca `chat-scratch` 交互式 `.html`/`.svg`/`.md`、Claude Code `~/.claude/plans/*.md` / `ExitPlanMode` 计划）原样归档至会话目录下的 `artifacts/`（随 Git 入库，单文件上限 5 MiB；不收录 AGY `scratch/` 临时草稿、中间 `.json` 或普通项目源码），并在主笔记顶部生成「产物」清单，同时将正文中的 `::orca-visual{...}` 与本机绝对路径自动改写为可点击的 `artifacts/...` 相对链接（通过隐藏清单 `.s2o-manifest.json` 保护用户自建文件并支持重导恢复；可用 `--no-artifacts` 关闭）。
- **去重与续写**：重复导入同一场 session 会根据 frontmatter 的 `originSessionId` 自动替换旧版（同时兼容清理早期 1 层扁平目录、2 层 Agent 目录或其他旧项目目录下的旧笔记与旧附件，并将新笔记输出到当前 `<Project>/<Agent>/` 目录；默认纯文本导入，仅在传入 `--images` 时重新提取截图），默认保留原文件夹名；在语义分群模式（`--cluster auto|claude|codex|agy` 或外部 `--topics`）下还会沿用既有主题分组，仅对新增步骤做增量分群（无新增步骤时不调用模型，摘要行显示 `reused`；若使用 `--cluster time` 或 `--recluster` 则整场重新分组）。此外，`s2o` 会自动识别并跳过自身 headless 分群残留的 `s2ocluster*` 临时会话。

## 常用选项与子命令

### `import` 选项
- `--vault <dir>`：Obsidian Vault 根目录（或设置环境变量 `S2O_VAULT`）。
- `--lang zh-CN|zh-TW|en`：输出语言（默认 `zh-CN`，或通过环境变量 `S2O_LANG` 指定）。
- `--source auto|claude|copilot|codex|agy`：来源读取器（默认 `auto`）。
- `--cluster auto|claude|codex|agy|time`：分群后端（默认 `auto`，自动探测当前宿主主智能体 harness，探测不到时按本机可用 CLI 选用；兼容旧别名 `claude_cli` / `codex_cli` / `agy_cli`，亦可通过环境变量 `S2O_CLUSTER` 指定；`time` 为纯时间分段）。
- `--topics <路径|->`：传入外部（新起的隔离 subagent 或指定 harness）产出的分群 JSON 文件（或 `-` 从 stdin 读取），跳过内置 CLI 调用；续写重导时自动识别增量 JSON 并合并到既有主题分组。
- `--model <id>`：指定当前选用的 CLI harness 分群模型。
- `--timeout <秒>`：CLI harness 调用超时秒数（默认 `180`）。
- `--no-fallback`：整场 CLI harness 分群失败时不自动退回时间分段，直接报错退出（不影响续写增量分群失败时保留旧分组并归入「其他」的保护行为）。
- `--images`：提取对话中的截图到 `<vault>/_attachments/sessions/<Project>/<Agent>/<slug>/`（默认纯文本，不创建附件目录）。
- `--no-artifacts`：关闭会话产物自动归档（默认开启，自动归档 AGY 正式产物、Orca 交互式 `.html` 及 Claude Code 计划 `.md` 到 `<slug>/artifacts/`）。
- `--subdir <相对路径>`：笔记在 Vault 内的存放根目录（默认 `90-Meta/sessions`，各场会话按项目与工具归入 `<Project>/<Agent>/<slug>/`）。
- `--attachments <相对路径>`：图片附件在 Vault 内的存放根目录（默认 `_attachments/sessions`，按 `<Project>/<Agent>/<slug>/` 存放）。
- `--slug <名称>`：手动指定输出文件夹名（覆盖 `<日期>-<来源>-<标题>`）。
- `--project <名称>`：手动指定项目目录名（覆盖自动识别的 Git 仓库名 / 工作区目录名）。
- `--recluster`：续写重导时放弃旧分组，对整场重新分群。
- `--rename`：重导时按新生成的标题重命名文件夹（默认保留旧名以免破坏 wikilink）。
- `--no-index`：本次导入后暂不重建 `INDEX.md`。

### 导出分群提示词（两段式外部化分群）

```bash
python "<skill_dir>/scripts/s2o.py" cluster-prompt "<session文件路径>" [--vault "<vault根目录>"] [--lang zh-CN] [-o "<prompt文件>"]
```

常用选项：`--source`、`--lang`、`--vault`（可选；提供后若命中既有笔记会自动生成增量分群提示词）、`--subdir`、`--recluster`（忽略既有笔记强制生成整场提示词）、`-o/--output`。

### 仅重建索引

```bash
python "<skill_dir>/scripts/s2o.py" index --vault "<vault根目录>"
```

### 迁移历史目录到项目 + Agent 结构

如果 Vault 中已有早期版本导出的 1 层扁平目录（`<subdir>/<slug>/`）或 2 层 Agent 目录（`<subdir>/<Agent>/<slug>/`），可一键迁移到 `<subdir>/<Project>/<Agent>/<slug>/`（自动按 `originSessionId` 反查本机原始会话补齐项目目录并回填 `project` frontmatter，同时迁移本地附件、修正 `.md`/`.canvas` 中的附件链接、清理已空的旧 Agent 目录并重建 `INDEX.md`）：

```bash
# 先预览迁移计划（不改动文件）
python "<skill_dir>/scripts/s2o.py" migrate --vault "<vault根目录>" --dry-run

# 确认无误后执行正式迁移
python "<skill_dir>/scripts/s2o.py" migrate --vault "<vault根目录>"
```

常用选项：`--subdir`、`--attachments`、`--lang`、`--dry-run`、`--skip-unknown-project`（反查不到项目时保留原位；默认归入 `Other/<Agent>/<slug>/` 且不强写 `project: "Other"`）、`--no-lookup`（跳过本机源会话反查，仅按已有 frontmatter 迁移）、`--no-index`。本机反查覆盖默认路径（`~/.codex`、`~/.gemini/antigravity-cli`、`~/.claude`、VS Code `workspaceStorage`）；遇到目标冲突、混合多会话目录、附件目录冲突/歧义、非 s2o 目录或无法识别来源的目录时会自动跳过，不会覆盖已有文件；若笔记引用了附件但本地未找到旧附件目录，会正常迁移笔记、保留原链接并打印警告。

## Recall（compact 后回溯历史会话）

当需要查找过往对话中如何解决某个问题时：
1. 读取 `<vault>/90-Meta/sessions/INDEX.md`（按项目目录 → Agent 工具 → 年月总览所有已导入 session 及其主题地图）。
2. 定位相关 session 对应的 `<Project>/<Agent>/<slug>/` 文件夹与 `.md` 文件。
3. 浏览该笔记顶部的主题目录（TOC），直接跳转到对应主题小节查看完整问答、工具调用与涉及文件。

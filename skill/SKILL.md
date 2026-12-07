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
- **语义分群依赖**：默认 `--cluster claude_cli` 会调用本机 `claude` CLI（headless，免 API Key）。首次整场分群时，若本机未安装 `claude` 或调用失败，默认会自动退回时间分段（加 `--no-fallback` 可禁止退回并直接报错）；续写重导时若新步骤分群失败，会保留既有主题分组并把新步骤暂归「其他」；若需完全离线执行可直接加 `--cluster time`。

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

```bash
python "<skill_dir>/scripts/s2o.py" import "<session文件路径>" --vault "<vault根目录>"
```

- 来源自动检测（覆盖 Claude / Copilot / Codex / Antigravity），必要时可用 `--source claude|copilot|codex|agy` 显式指定。
- 输出到 `<vault>/90-Meta/sessions/<Project>/<Agent>/<日期>-<来源>-<标题>/`（含 `.md` 与 `.canvas`：`<Project>` 优先取 Git 仓库名，非 Git 目录取工作区目录名，无法识别时归入 `Other`，也可用 `--project` 手动指定；`<Agent>` 按来源自动归入 `Claude` / `Copilot` / `Codex` / `Agy`），并自动更新 `<vault>/90-Meta/sessions/INDEX.md`（按项目目录 → Agent 工具 → 年月三级分组）。
- **去重与续写**：重复导入同一场 session 会根据 frontmatter 的 `originSessionId` 自动替换旧版（同时兼容清理早期 1 层扁平目录、2 层 Agent 目录或其他旧项目目录下的旧笔记与旧附件，并将新笔记输出到当前 `<Project>/<Agent>/` 目录；默认纯文本导入，仅在传入 `--images` 时重新提取截图），默认保留原文件夹名；在默认的 `--cluster claude_cli` 模式下还会沿用既有主题分组，仅对新增步骤做增量分群（无新增步骤时不调用模型；若使用 `--cluster time` 或 `--recluster` 则整场重新分组）。

## 常用选项与子命令

### `import` 选项
- `--vault <dir>`：Obsidian Vault 根目录（或设置环境变量 `S2O_VAULT`）。
- `--lang zh-CN|zh-TW|en`：输出语言（默认 `zh-CN`，或通过环境变量 `S2O_LANG` 指定）。
- `--source auto|claude|copilot|codex|agy`：来源读取器（默认 `auto`）。
- `--cluster claude_cli|time`：分群后端；`time` 为纯时间分段（离线/无 `claude` CLI 时使用）。
- `--model <id>`：指定 `claude_cli` 分群使用的模型。
- `--timeout <秒>`：`claude_cli` 调用超时秒数（默认 `180`）。
- `--no-fallback`：整场 `claude_cli` 分群失败时不自动退回时间分段，直接报错退出（不影响续写增量分群失败时保留旧分组并归入「其他」的保护行为）。
- `--images`：提取对话中的截图到 `<vault>/_attachments/sessions/<Project>/<Agent>/<slug>/`（默认纯文本，不创建附件目录）。
- `--subdir <相对路径>`：笔记在 Vault 内的存放根目录（默认 `90-Meta/sessions`，各场会话按项目与工具归入 `<Project>/<Agent>/<slug>/`）。
- `--attachments <相对路径>`：图片附件在 Vault 内的存放根目录（默认 `_attachments/sessions`，按 `<Project>/<Agent>/<slug>/` 存放）。
- `--slug <名称>`：手动指定输出文件夹名（覆盖 `<日期>-<来源>-<标题>`）。
- `--project <名称>`：手动指定项目目录名（覆盖自动识别的 Git 仓库名 / 工作区目录名）。
- `--recluster`：续写重导时放弃旧分组，对整场重新分群。
- `--rename`：重导时按新生成的标题重命名文件夹（默认保留旧名以免破坏 wikilink）。
- `--no-index`：本次导入后暂不重建 `INDEX.md`。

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

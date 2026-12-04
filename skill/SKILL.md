---
name: session-to-obsidian
description: 把一场 Claude Code、GitHub Copilot、Codex 或 Antigravity 对话 session 导入 Obsidian，变成按语义主题分区、可翻找、可 recall 的回顾笔记。当用户说「把这场对话存进 obsidian / 导入 session / 做 session 回顾」时使用。
---

# session-to-obsidian

把一场 AI coding session（jsonl 或 SQLite）→ Obsidian 主题回顾笔记 + 跨 session 索引。

## 前置
需要已安装 CLI：`pipx install session-to-obsidian`（提供 `s2o` 命令）。
语义分群会调用本机 `claude` CLI（headless），零密钥。

## 导入一场 session

1. 找到 session 来源：
   - **Claude Code**：`~/.claude/projects/<项目>/<uuid>.jsonl`（挑用户指定那场；最近的用 `ls -t`）。
   - **Copilot Chat**：VS Code `workspaceStorage/<hash>/chatSessions/<uuid>.jsonl`（append-log）。
   - **Codex CLI**：`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`。
   - **Antigravity CLI（agy）**：`~/.gemini/antigravity-cli/conversations/<id>.db`（用 `agy conversations list` 找 ID）。
2. 确认 vault 路径（问用户，或用环境变量 `S2O_VAULT`）。
3. 执行：
   ```bash
   s2o import <jsonl 或 .db 路径> --vault <vault 根>
   ```
   来源自动检测；输出到 `<vault>/90-Meta/sessions/<日期>-<来源>-<标题>/`（`.md` + `.canvas`），并更新 `INDEX.md`。重新导入同一场会自动取代旧版（靠 frontmatter 的 originSessionId 去重）。

## 选项
- `--cluster time`：不用 LLM，纯时间分段（离线/无 Claude Code）。
- `--images`：抽出截图（默认纯文本）。
- `--model <id>`：指定分群用模型。
- `s2o index --vault <vault>`：只重建 INDEX.md。

## recall（compact 后查回过去做过什么）
读 `<vault>/90-Meta/sessions/INDEX.md`（全 session + 主题地图）→ 找到相关 session → 打开该 `.md` → 用 Obsidian Outline 跳主题。

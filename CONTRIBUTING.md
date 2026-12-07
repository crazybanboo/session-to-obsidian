# 贡献指南

感谢你的关注！这是一个轻量、零第三方依赖的小工具，非常欢迎任何保持简洁的改进与贡献。

## 开发环境搭建

```bash
git clone https://github.com/timo9378/session-to-obsidian
cd session-to-obsidian
pip install pytest -e .   # 或在虚拟环境中使用
pytest
```

## 项目结构

```text
s2o/
  parse.py        jsonl → 步骤列表（不调用 LLM）
  adapters/       来源检测与还原（Claude 原生、Copilot append-log 重放、
                  Codex rollout jsonl、Antigravity SQLite/protobuf）
  cluster.py      提问清单 → {title, topics}；后端：claude_cli（本机 Claude）、time
  render.py       步骤 + 主题 → .md（顶部目录 + 主题分区）+ .canvas
  index.py        sessions/ → INDEX.md
  slugs.py        标题 → 跨平台安全的文件名 slug
  i18n.py         输出文案 + 分群提示词（en / zh-CN / zh-TW）
  cli.py          命令行编排（import / index）
skill/
  SKILL.md        Codex Skill 使用说明源文件
  scripts/s2o.py  Skill 内置独立启动入口
scripts/
  sync_skill.py   Codex Skill 构建、隔离冒烟测试与同步脚本
```

核心设计思路见 [SPEC.md](SPEC.md)——修改分群或渲染逻辑前请先阅读。

## 开发规范

- **零运行时外部依赖**：仅使用 Python 标准库（`>=3.10`）；LLM 分群步骤通过调用本机 `claude` CLI 完成。
- **补充测试**：任何 bug 修复或新增行为都请补充对应测试（核心逻辑见 `tests/test_s2o.py`，Skill 打包与同步见 `tests/test_skill_sync.py`）。
- **保持核心用例通过**：Copilot append-log 重放、标题降级与代码块围栏配平、主题分群契约等关键逻辑均有测试保护，改动后请确保全部通过。
- **新增会话来源**（例如其他 AI IDE）：在 `s2o/adapters/` 下新增适配器返回 `(records, meta)`，并接入 `detect()`。
- **新增输出语言**：扩展 `s2o/i18n.py` 中的 `LABELS` 与 `_RULES_NAME`。
- **保持版本一致**：发布新版本时，请同步更新 `pyproject.toml` 的 `project.version` 与 `s2o/__init__.py` 的 `__version__`。

## Codex Skill 打包与同步

本仓库是 `s2o` 代码包与自包含 Codex Skill（`skill/SKILL.md` + `skill/scripts/s2o.py`）的**唯一真相源**。请勿直接手动修改 `~/.codex/skills/session-to-obsidian` 内的文件。

每次更新 `s2o/`、`skill/SKILL.md`、`skill/scripts/s2o.py` 或升级版本号后，按以下步骤同步：

```bash
# 1. 运行全量测试
python -m pytest -v

# 2. 构建、隔离冒烟测试并镜像同步到 ~/.codex/skills/session-to-obsidian
#    （可通过 --target 或环境变量 S2O_SKILL_TARGET 覆盖目标路径）
python scripts/sync_skill.py

# 3. 可选：仅检查同步漂移，不修改任何文件
python scripts/sync_skill.py --check
```

`scripts/sync_skill.py` 常用参数：
- `--build-only`：仅构建并冒烟测试到 `dist/skill/session-to-obsidian`，不触碰 `~/.codex/skills`（与 `--target` 互斥）。
- `--dry-run`：演练模式，预览将新增/更新/删除的文件，不写入目标目录。
- `--target <path>`：指定自定义 Skill 目标目录（目录名须为 `session-to-obsidian`，或已归属 `session-to-obsidian`）。
- `--no-test`：调试打包流程时跳过隔离冒烟测试。
- `--force`：绕过目标目录名称/归属校验（但仍严格禁止覆盖源码仓库与 Skills 根目录）。

`scripts/sync_skill.py` 不会在你的 Skills Git 仓库中执行任何 `git commit` 或 `git push`——请在 `~/.codex/skills` 中通过 `git status` / `git diff` 审查变更后手动提交。

## 问题反馈

提交 Issue 时，请附上会话来源类型（Claude / Copilot / Codex / Antigravity）、实际执行的命令、当前输出结果以及你的预期行为。

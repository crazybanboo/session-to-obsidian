# session-to-obsidian — 项目规格（SPEC）

把 Claude Code session（jsonl）转成 Obsidian 里**可快速翻找、可给 Claude compact 后回想、可拿来写文章**的结构化记录。

## 1. 目的 / 受众
- **单场回顾 + 写文章素材**：翻找「某问题当时怎么解的」，加速回忆；`.md` 是主力。
- **Claude 跨 compact 的记忆层**：context 被压缩后，Claude 能回去查前面做了什么/怎么解 → 这份结构化记录是持久记忆。
- **受众**：AI coding agent 用户 ∩ Obsidian 用户（交集窄）。**第一受众是作者本人**（永久用户容器）；开源是顺手，不以采用率论成败。

## 2. 形态 / 发布
- **一个自有项目**，发布成 **Claude Code skill/plugin（SKILL.md + 脚本）**。
- **语义那步用 host 的 Claude（零外部 LLM 依赖）**；想跑 standalone/cron 再选配外部/本地 LLM（hybrid）。
- 「skill」只是调用格式，骨子里是项目。skill 不稳的疑虑 → 把 agent 的工作限制到**只有「主题分群」**，其余全是死板脚本。

## 3. 分工（谁做、要不要 LLM）
| 步骤 | 谁 | LLM |
|---|---|---|
| 解析 jsonl → 步骤/提问/工具/文件/截图/时间 | 脚本 | ❌ |
| **把步骤分到主题串 + 命名** | host agent（隔离 sub-agent） | ✅ 唯一一处 |
| 组 `.md`（目录 + 主题分区 + 提问当小标题 + 完整做法 + 截图） | 脚本 | ❌ |
| 建图 (b) 单场主题级 / (c) 跨 session | 脚本（有标签就纯机械） | ❌ |
| 存储（git 文字 / Syncthing 图） | 脚本 | ❌ |

## 4. Token 控制（主题分群）
- 原则 = **不喂全 transcript**，但给「便宜且高区分度」的结构信号。实测（2026-06-19，dcfce9f1）：
  **只喂提问清单会坏** —— context-dependent 的提问（「这是链接」「放到 X 后要 run…」）光看字面无法归线，
  agent 会把它并进前一条主题、还生出空主题。**修法 = 提问 + 该步碰的文件名（basename，上限 6）+ 助手首句 gist（上限 160 字）**，
  量仍有界（每步 ≈ 一两百字），救回 context-dependent 步骤。`--dump-intents` 已内置这三项。
- 跑在**隔离 sub-agent（Task）**：不吃主 session context、不害它提前 compact。各场 sub-agent 读自己的 dump、写自己的 topics.json。
- 分群契约：每步恰好一个主题（不重不漏，render 端验证）；**主题可非连续**（隔时收尾步归回原线）；复合提问不拆、归主导线；
  主题按最早步号排；步号保留原始编号（主题视图仍可还原时序）。tiny 场（≤5 步同一事）→ 1 个主题，别硬切。

## 5. 输出
- **`<slug>.md`**：每步「我问 + 助手完整叙述 + 工具/文件 + 截图」，按主题分区 + 顶部目录。**核心价值**。导航靠 Obsidian 原生 Outline/搜索。
- **(b) 单场主题级节点图**：主题串当节点（非每步、非文件 hub —— 那是毛球教训）。对「一场多主题」的 session 有用。
- **(c) 跨 session 图**：每场一个节点。关联信号（由强到弱）：**共用文件（权重，设门槛）+ 同项目分簇 + 共用主题标签（白拿）**；**embedding 语义相似 = opt-in**（新依赖）；模糊字符串搜索最弱、不用。避免毛球 → 只用强边。

## 6. 存储架构（已定案）
- **git 只放文字**（.md/.canvas）→ 永不肥大。
- **图走 Syncthing 的 vault `_attachments/`**（gitignore）→ server↔手机，免 git bloat。
- 全图原档私有封存；文章要用的图才逐张走 blog pipeline 公开（session 截图含敏感，别全公开）。
- 手机：termux SSH（免 PAT）或 Obsidian-Git（HTTPS+PAT）；**手机 pull-only**（多写手会打架）；Android 共用存储 `git config core.filemode false`。

## 7. 未解 / 待做（下次开工）
- ✅ **主题分群 step**（2026-06-19 完成）：`--dump-intents`（提问+files+gist）→ 隔离 sub-agent 分群+命名+总标题 → `--topics` render。20 场已重新导入。
- ✅ **.md 导航**：顶部 TOC（wikilink heading 链接）+ 主题分区 + 原始步号；助手叙述的 ATX 标题 demote 成粗体、fence 强制配对 → Obsidian Outline 只剩 主题/步骤。
- ✅ **手刻 mesh 砍掉**（候选 3 降范围）；单场 `.canvas` 改主题分组彩色框。
- **(b)(c) 图的呈现形式**：仍未做。倾向原生 graph（linked notes，scoped local graph）而非手刻布局。跨 session（c）未动。
- ✅ **文件名带标题**（2026-06-19）：session 文件夹/文件名 = `<date>-<source>-<标题slug>`（跨平台 sanitize + 截长），侧栏一眼看出主题，不再是 uuid。
- ✅ **recall 入口**（2026-06-19）：`build_index.py` 扫 `sessions/*/*.md` 生成 `INDEX.md`（全 session + 主题地图，按月分组）。
  双受众：人一页扫完、Claude compact 后读这张当 recall 地图（找到 → 打开 .md → Outline 跳主题）。惯例已写进 vault `CLAUDE.md`。
  进阶（未做）：`/recall <query>` skill 直接返回命中主题（属候选 5 打包范围）。
- **打包成 skill/plugin**（SKILL.md 把 extract→cluster→render 串起来）+ 选配 standalone CLI。骨架已成形（三段拆分），待写 SKILL.md。

## 现状（2026-06-19）
`session_to_obsidian.py`：解析 → `--dump-intents`（提问+files+gist 给分群 agent）→ `--topics`（吃 {title,topics} render 主题分区 .md + TOC + 主题分组 canvas）；没给 `--topics` 退回时间分段。`NOIMG=1` 纯文本。
**20 场全部按主题分群重新导入完成**（9 copilot + 11 Claude），coverage/headings/fence parity 全验证通过。dump/topics 暂存 `/tmp/s2o/`。mesh 已移除。
待：SKILL.md 打包、recall 入口、(b)(c) 图、选配重抽图（目前 text-only）。

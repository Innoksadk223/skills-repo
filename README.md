# Inno's Skills Pack

个人 AI Agent 技能包，面向 **Claude Code**、**Codex**、**Hermes** 与 **Pi**。具体技能的工具依赖与适用范围见各自说明。

本文供人和 AI 共同阅读，介绍技能、安装与使用；仓库维护规则见 [AGENTS.md](AGENTS.md)。知识库相关技能位于独立仓库 [`kb-skills-repo`](https://github.com/Innoksadk223/kb-skills-repo)。

## 本仓库技能（5 个）

发布清单以 Git 跟踪的技能目录为准，不包含被忽略的本机技能。点击技能名查看完整规则。

| 技能 | 用途与使用时机 |
|------|----------------|
| [cleanup](skills/cleanup/SKILL.md) | 按任务收尾。返工先暂停，再交付时重新计时；用户要求等待验收时，持续保留工作现场。 |
| [image-prompt-designer](skills/image-prompt-designer/SKILL.md) | 把文字需求或成品图片整理成可直接使用的生图提示词，并可保存、复用视觉风格；不直接生成图片。 |
| [uiux-prompt-designer](skills/uiux-prompt-designer/SKILL.md) | 通过逐模块确认设计规则或识图提取规则，生成给 AI 设计与实现 UI 的通用提示词；不直接实现或审查界面。 |
| [plain-output](skills/plain-output/SKILL.md) | 写中文回复或文档时主动遵循的表达规范：每句话带来新信息、判断落在依据上、用日常白话讲清事情；程度词堆叠、名词化、模糊限定、一句多转折、防御性篠垫由自带的 `checks/` 脚本机械判定，需要判断的条目留在文件里，属于写作规范，不是润色流程。 |
| [prompt-translator](skills/prompt-translator/SKILL.md) | 把口语里的效果、体验和限制对到多领域 Wiki 的词条上，再写成能直接交给目标工具的提示词；也负责查 Wiki、收 Wiki 和校 Wiki。 |

## 各技能怎么用

### cleanup

成品、源码和后续修改需要的资料保留。无用的运行残留当次清，其他候选从交付起按用途分别等 24 小时、3 天、7 天。到期先复核，已改动的文件不删。说「再改一下」会暂停这项任务的清理，重新交付后再计时；问进度不续期。说「等我验收」会持续暂停，直到你明确恢复或验收。执行者完成或测试通过不算用户验收。

Pi、Claude Code、Codex 和 Alma 可通过同一个[任务清理脚本](skills/cleanup/references/automation.md)登记与清扫，前提是助手已加载技能并调用脚本。定时清扫由本机统一配置。[Alma 回复钩子](skills/cleanup/references/automation.md#触发配置每台机器一次)还可补登记有写入证据的 `.tmp` 文件和过程计划。其他宿主无需该钩子也能使用任务命令，但不会因此自动发现漏登文件。

### image-prompt-designer

想生成一张图却说不清画面，或者手里有一张喜欢的参考图想拆出风格、构图和光影，就用它。可以说“把这段想法写成能直接用的生图提示词”“这张图是什么风格，换个主体怎么照着画”，也可以让它把一套风格存下来以后复用。你拿到的是可复制的提示词、画面拆解，或存进 `~/.agents/image-prompt-styles/` 的风格文件。它不直接生图；你要求“原样传”时，原文逐字保留，不改写。

### uiux-prompt-designer

想让 AI 按同一套视觉规则设计和实现界面，或者想从一张界面截图里提取规则时用它。文字需求下它会按布局、视觉、字体与图标、交互、渲染验收五个模块逐块确认，一次只问一个；给它界面图，它会一次列出从图中看出的规则和需要补的项，等你核对再出成品。最后得到一份可直接交给 AI 设计与实现界面的通用 UI/UX 提示词。它不搭界面、不改代码、不审查界面，也不倒推已粘贴的提示词文本。

### plain-output

装好后 AI 写中文回复和文档时会一直遵循，不用每次点名。它约束的是表达：每句话带新信息，判断给出依据，用日常白话把事说清，不改动原样引文、代码、命令和路径。程度词堆叠、名词化、模糊限定这类能机械判定的毛病，由自带的 `checks/cli.mjs` 脚本检查。它是写作规范，不是润色流程。

### prompt-translator

说不清自己想要什么效果，或者想让人把口头描述翻成能直接用的提示词时用它。它会先查本地多领域 Wiki，把「防抖」「视差滚动」这类说法对到准确的词条，再写成提示词；点名查 Wiki、收 Wiki、校 Wiki 也走它。有歧义时它会用白话反问你的意思，你只要提示词时它只给可复制的正文。它不执行代码，也不自动往 Wiki 里写东西。

词条库要自备：仓库不带库内容，需要一份按 `references/schema.md` 写的 Markdown 词条目录（同格式的其他词条库也行），用 `--vault` 或 `KNOWLEDGE_WIKI_DIR` 指过去。第一次先跑 `index` 建索引（需要 `pypinyin` 和 `pyyaml`），之后 `search` 会在库变动时自动重建；`check` 和 `digest` 不用索引。

## 安装与更新

可以直接告诉 AI：“把本仓库的 cleanup 和 plain-output 安装到我正在使用的 Agent。”

1. 确认目标 Agent、所需技能及其实际加载目录，不假定所有 Agent 使用相同路径。
2. 将 `skills/<技能名>/` **完整目录**链接或复制到加载位置，保留脚本和参考资料；遇到同名内容先比较，不覆盖用户修改或已有外部技能。
3. 优先链接到本仓库，便于后续读取更新；复制安装则需再次同步。更新前检查本地修改，不强制覆盖。
4. 安装后确认 Agent 能发现技能、所需工具可用，并说明调用方式。

技能的自动触发取决于 Agent 配置，安装不等于增加自动执行钩子。对于 `plain-output` 这类需始终遵循的技能，确认当前 Agent 已自动注入；若没有，再在核心规则文件（如 `AGENTS.md`、`CLAUDE.md`、`SOUL.md`）中加入必读规则。Alma 会读取 SKILL.md frontmatter 的 `always-inject: true`，把该技能每轮都列进技能列表（只列名称和简介，全文仍按需读取）；本仓库的 `cleanup`、`plain-output`、`prompt-translator` 已加，其他宿主不识别这个字段，会忽略。用户画像 `USER.md` 的读取由各 Agent 自身的注入配置负责，不依赖本仓库技能。

若宿主支持自动注入（如 Pi 扩展、Claude Code `@path` 引入、Codex `SessionStart` 钩子），可在用户确认后一并配置；修改任何宿主配置前先确认。

## 使用

直接描述目标，或点名技能，例如“用 cleanup 检查过程文件和旧备份”。各技能什么时候用、能做什么、不做什么，见上方[各技能怎么用](#各技能怎么用)。

## 外部推荐（自用清单）

以下技能与工具**不在本仓库**，需从上游安装。AI 应先说明用途、提供上游与安装地址，取得用户明确同意后再执行；不得主动安装。

| 技能或工具 | 用途 | 上游 / 安装 |
|------------|------|-------------|
| `anysearch` | 实时搜索、垂直搜索、批量搜索、URL 提取 | [anysearch-ai/anysearch-skill](https://github.com/anysearch-ai/anysearch-skill) · 技能市场搜 `anysearch`，或下载 [release zip](https://github.com/anysearch-ai/anysearch-skill/releases) 解压到技能目录，再按上游 README 跑一次入口自检 |
| `skill-creator` | 创建新技能 | [anthropics/skills · skill-creator](https://github.com/anthropics/skills/tree/main/skills/skill-creator) · `npx skills add https://github.com/anthropics/skills --skill skill-creator` |
| `playwright-cli` | 浏览器自动化（Playwright CLI + Skills） | [microsoft/playwright-cli](https://github.com/microsoft/playwright-cli) · `npm install -g @playwright/cli@latest` 后 `npx skills add microsoft/playwright-cli@playwright-cli` |
| `ponytail` | 反过度工程：最懒且能用的解 | [DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail) · `npx skills add https://github.com/DietrichGebert/ponytail --skill ponytail` |
| `rtk` | CLI 输出压缩，降低 LLM token（工具，非 skill 包） | [rtk-ai/rtk](https://github.com/rtk-ai/rtk) · `brew install rtk` 后 `rtk init -g --agent hermes`（Claude/Codex 见上游） |
| `modern-web-guidance` | 查 HTML/CSS 与客户端 JS 的现代最佳实践，写界面前先检索 | [GoogleChrome/modern-web-guidance](https://github.com/GoogleChrome/modern-web-guidance) · `npx modern-web-guidance@latest install`（交互向导，需 Node 22+） |
| `ppt-master` | AI 生成可编辑 PPTX：从文档或主题生成、页面重建、美化、模板填充 | [hugohe3/ppt-master](https://github.com/hugohe3/ppt-master) · `git clone https://github.com/hugohe3/ppt-master.git` 后 `pip install -r requirements.txt`（也可 `npx skills add hugohe3/ppt-master`，仍需补装依赖） |
| `arch-canvas` | 本地架构协同画板（独立工具 + `SKILL.md`）：`.arch.md` 语义与 `.layout.json` 坐标分离、零依赖 Node HTTP/SSE 热同步 | [Innoksadk223/arch-canvas](https://github.com/Innoksadk223/arch-canvas) · `git clone https://github.com/Innoksadk223/arch-canvas.git`，按仓库 README 构建前端并复制 `skill/SKILL.md` 到技能目录（替换仓库路径） |

## 目录结构

```text
skills-repo/
├── skills/          # 发布技能，详见上方清单
├── AGENTS.md        # AI 维护仓库时遵循的规则
└── README.md        # 技能介绍、安装与使用说明
```

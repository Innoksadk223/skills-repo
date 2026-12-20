# Inno's Skills Pack

个人 AI Agent 技能包，面向 **Claude Code**、**Codex**、**Hermes** 与 **Pi**。具体技能的工具依赖与适用范围见各自说明。

本文供人和 AI 共同阅读，介绍技能、安装与使用；仓库维护规则见 [AGENTS.md](AGENTS.md)。知识库相关技能位于独立仓库 [`kb-skills-repo`](https://github.com/Innoksadk223/kb-skills-repo)。

## 本仓库技能（4 个）

发布清单以 Git 跟踪的技能目录为准，不包含被忽略的本机技能。点击技能名查看完整规则。

| 技能 | 用途与使用时机 |
|------|----------------|
| [cleanup](skills/cleanup/SKILL.md) | 产生临时文件或启动临时服务时在收尾、中断或重试前清理，无临时产物则跳过；按用途分直接删、验收后删、只列清单三档，验收含到期自动信号（验收后删 24 小时、只列清单 7 天），待确认项记入全机共用的 `~/.agents/cleanup-ledger.md`，由 `scripts/sweep.py` 到期移入废纸篓/回收站（可退回）；阶段结束一并收掉本轮子代理，只扫本轮产物位置或指定路径，最终产品和用户资料保留。 |
| [image-prompt-designer](skills/image-prompt-designer/SKILL.md) | 把文字需求或成品图片整理成可直接使用的生图提示词，并可保存、复用视觉风格；不直接生成图片。 |
| [uiux-prompt-designer](skills/uiux-prompt-designer/SKILL.md) | 通过逐模块确认设计规则或识图提取规则，生成给 AI 设计与实现 UI 的通用提示词；不直接实现或审查界面。 |
| [plain-output](skills/plain-output/SKILL.md) | 写中文回复或文档时主动遵循的表达规范：每句话带来新信息、判断落在依据上、用日常白话讲清事情；程度词堆叠、名词化、模糊限定、一句多转折、防御性篠垫由自带的 `checks/` 脚本机械判定，需要判断的条目留在文件里，属于写作规范，不是润色流程。 |

## 安装与更新

可以直接告诉 AI：“把本仓库的 cleanup 和 plain-output 安装到我正在使用的 Agent。”

1. 确认目标 Agent、所需技能及其实际加载目录，不假定所有 Agent 使用相同路径。
2. 将 `skills/<技能名>/` **完整目录**链接或复制到加载位置，保留脚本和参考资料；遇到同名内容先比较，不覆盖用户修改或已有外部技能。
3. 优先链接到本仓库，便于后续读取更新；复制安装则需再次同步。更新前检查本地修改，不强制覆盖。
4. 安装后确认 Agent 能发现技能、所需工具可用，并说明调用方式。

技能的自动触发取决于 Agent 配置，安装不等于增加自动执行钩子。对于 `plain-output` 这类需始终遵循的技能，确认当前 Agent 已自动注入；若没有，再在核心规则文件（如 `AGENTS.md`、`CLAUDE.md`、`SOUL.md`）中加入必读规则。用户画像 `USER.md` 的读取由各 Agent 自身的注入配置负责，不依赖本仓库技能。

若宿主支持自动注入（如 Pi 扩展、Claude Code `@path` 引入、Codex `SessionStart` 钩子），可在用户确认后一并配置；修改任何宿主配置前先确认。

## 使用

直接描述目标，或点名技能，例如：

- “用 cleanup 检查过程文件和旧备份。”本次运行残留直接清；一次性工具与旧备份验收后删，没等到验收就记台账、24 小时后自动移入废纸篓；路径内的历史文件进台账，7 天后无异议自动移入废纸篓（到期前说「先别删」可拦下）。

## 外部推荐（自用清单）

以下技能与工具**不在本仓库**，需从上游安装。AI 应先说明用途、提供上游与安装地址，取得用户明确同意后再执行；不得主动安装。

| 技能或工具 | 用途 | 上游 / 安装 |
|------------|------|-------------|
| `anysearch` | 实时搜索、垂直搜索、批量搜索、URL 提取 | [anysearch-ai/anysearch-skill](https://github.com/anysearch-ai/anysearch-skill) · 技能市场搜 `anysearch`，或下载 [release zip](https://github.com/anysearch-ai/anysearch-skill/releases) 解压到技能目录，再按上游 README 跑一次入口自检 |
| `grilling` | 深度质询方案/设计，按决策树逐轮用提问卡片推进（单独装这一个即可，无需装入口壳 `grill-me`） | [mattpocock/skills · grilling](https://github.com/mattpocock/skills/tree/main/skills/productivity/grilling) · `npx skills add https://github.com/mattpocock/skills --skill grilling` |
| `impeccable` | 反 AI 味前端设计工具包（24 个设计/审查/精修指令 + 62 条确定性反 AI 味检测规则，支持实时预览迭代） | [pbakaus/impeccable](https://github.com/pbakaus/impeccable) · `npx impeccable install`（安装后在 Agent 内运行 `/impeccable init`） |
| `skill-creator` | 创建新技能 | [anthropics/skills · skill-creator](https://github.com/anthropics/skills/tree/main/skills/skill-creator) · `npx skills add https://github.com/anthropics/skills --skill skill-creator` |
| `playwright-cli` | 浏览器自动化（Playwright CLI + Skills） | [microsoft/playwright-cli](https://github.com/microsoft/playwright-cli) · `npm install -g @playwright/cli@latest` 后 `npx skills add microsoft/playwright-cli@playwright-cli` |
| `ponytail` | 反过度工程：最懒且能用的解 | [DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail) · `npx skills add https://github.com/DietrichGebert/ponytail --skill ponytail` |
| `rtk` | CLI 输出压缩，降低 LLM token（工具，非 skill 包） | [rtk-ai/rtk](https://github.com/rtk-ai/rtk) · `brew install rtk` 后 `rtk init -g --agent hermes`（Claude/Codex 见上游） |
| `ppt-agent` | PPT 全流程生成 | [Akxan/ppt-agent-skill](https://github.com/Akxan/ppt-agent-skill) · `npx skills add Akxan/ppt-agent-skill` |
| `design-taste-frontend`（仓库名 `taste-skill`） | 反模板化前端审美，v2 从 247 个画廊站点抽签给方向，配真浏览器检查脚本 | [Leonxlnx/taste-skill](https://github.com/Leonxlnx/taste-skill) · `npx skills add https://github.com/Leonxlnx/taste-skill --skill taste-skill` |
| `ui-ux-pro-max` | UI/UX 设计参考；上游一次装 7 个技能（另含 banner-design、brand、design、design-system、slides、ui-styling） | [nextlevelbuilder/ui-ux-pro-max-skill](https://github.com/nextlevelbuilder/ui-ux-pro-max-skill) |
| `agent-reach` | 15 个平台的只读采集（小红书/推特/B站/Reddit/LinkedIn 等），自带工具拿不到正文时补缺口 | [Panniantong/Agent-Reach](https://github.com/Panniantong/Agent-Reach) · 让 Agent 读 [install.md](https://raw.githubusercontent.com/Panniantong/Agent-Reach/main/docs/install.md) 后执行 |
| `archify` | 架构、流程、状态图，产出可交互的独立 HTML | [tt-a1i/archify](https://github.com/tt-a1i/archify) · `npx skills add tt-a1i/archify -g` |

## 目录结构

```text
skills-repo/
├── skills/          # 发布技能，详见上方清单
├── AGENTS.md        # AI 维护仓库时遵循的规则
└── README.md        # 技能介绍、安装与使用说明
```

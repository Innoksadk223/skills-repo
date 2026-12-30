# prompt-translator 流程回归检查

独立验证 `scripts/translator_tool.py` 的 `probe` 行为，不依赖用户真实 Wiki 或缓存。

## 运行

```sh
# 默认：内置合成 Wiki 夹具 + 临时 HOME；只读写临时目录
python3 skills/prompt-translator/checks/regression.py

# 指定被测版本（默认当前技能目录；也可测冻结基线）
python3 skills/prompt-translator/checks/regression.py \
  --skill-dir .tmp/translator-flow-audit/baseline/skills/prompt-translator

# 可选：用本机现有真实索引做只读对照（probe 不会重建或写入索引）
python3 skills/prompt-translator/checks/regression.py --live

# 只跑指定用例 / 写报告
python3 skills/prompt-translator/checks/regression.py --only amb-01,mis-01
python3 skills/prompt-translator/checks/regression.py \
  --json-out .tmp/translator-flow-audit/eval-current-fixture.json \
  --md-out .tmp/translator-flow-audit/eval-current-fixture.md
```

退出码：全部通过为 0，有用例失败为 1，夹具/环境错误为 2。

## 夹具与隔离

- 夹具在运行时写入临时目录：22 张取自真实卡片的对照卡（覆盖视差/滚动/防抖/浮层/颜色/误配干扰项，含 1 张 `pending` 卡），另加 300 张 ASCII 填充卡，用来近似多领域语料规模，不共享中文查询词。
- 夹具模式把 `HOME` 指到临时目录，只在该临时 HOME 下用被测版本自身的 `search --reindex` 建索引；真实 `~/.cache/prompt-translator/`、iCloud Wiki 均不触碰。
- `--live` 只调用 `probe` 读取现有索引；不做建库、不写缓存，用于本机前后对照，不是通用测试的依赖。

## 断言原则

每个用例同时检查三个面向执行者的出口：`--format pi` 的文字块、`--format json` 的结构化字段，以及同一 query 的 `--format brief`（以该 query 的 JSON 为对照）。不能只检查非空：

- `误匹配`：弱相关输入不得出现干扰候选（`逻辑属性`、`预览环境`、`渐进式披露`、`标签页`、`镜头光晕`/`渐变色带`、`磁吸按钮`）。
- `漏问`：真实多义或宽泛口语必须出现相关候选，且有歧义/待确认/白话问句信号；`做个防抖` 必须同时给出两种白话释义。
- `过度追问`：用户已说清（含「能不能…」这类礼貌请求）时不得出现待确认/多义/问句信号。
- `否定`：被禁止的候选不得出现；`不要视差滚动，只要滚到下一屏自动停住` 保留 `滚动吸附` 且不拉入 `滚动显现`；`做个防抖，不要影像防抖` 保留 `事件防抖`；设备范围否定不引入 `底部面板`/`抽屉导航`。
- `多意图`：多句话/连词连接的独立意图都要被识别，不能只保留第一个。
- `跳过`：概念问答、原样输出、润色、确认词、闲聊、仅 `pending` 词条不产出提示，也不改写/纠正原话；「帮我写个暗色模式」必须命中。
- `长句`：超过 400 字或超过 12 个分句的请求中，仍要找到并交付其中的明确需求，不能整条静默丢失。
- `含义必达`：提示块必须包含命中词的白话含义/辨别词，不能只有术语名；多义时两个候选都要有白话释义。
- `离线失败`：无缓存、损坏缓存、知识库路径不存在、坏 stdin 时均退出 0、无异常栈、无提示块输出（静默退回）；`--format brief` 在这些情况下也静默无输出。
- `brief 对照`（不新增用例、不改原有判据和 40/44 分母）：同一 query 的 `--format brief` 无结果且无排除/避免线索时静默；有结果时逐条对照 JSON——候选名称不丢不多、领域一致、完整 `plain` 不被截短、`整体多义` 与 JSON `ambiguous` 一致、`线索·排除`/`线索·避免` 与 JSON `excluded`/`avoided` 一致。

## 独立来源闸门与 JSON 歧义检查

`source_gate.py` 是独立于流程回归 40/44 项和跨类盲测的离线检查，复用上面的合成 Wiki 夹具与临时 HOME，不读取真实 Wiki/索引。

```sh
python3 skills/prompt-translator/checks/source_gate.py
python3 skills/prompt-translator/checks/source_gate.py \
  --skill-dir .tmp/translator-flow-audit/baseline/skills/prompt-translator
python3 skills/prompt-translator/checks/source_gate.py \
  --json-out .tmp/translator-flow-audit/eval-source-gate.json \
  --md-out .tmp/translator-flow-audit/eval-source-gate.md
```

- 覆盖 stdin 来源闸门矩阵：顶层 `source=pi` 有效输入；缺 `source`、`input.source=pi`、顶层/`input` 内 `isCron`、`SYSTEM:` 系统文本、坏 JSON、`谢谢`、`原样输出：防抖` 均静默；`--format alma` 缺 `threadId` 返回 `{}`。
- 增加通用 `probe --query ... --format json` 歧义断言：候选≥2、`ambiguous=true`、至少两条候选的 `plain` 非空且两两可区分。
- 报告只落断言布尔、候选名称与字节数，不复制卡片白话或原始输出。

## 澄清与误配独立回归（clarification.py）

`clarification.py` 是独立于 40/44 回归和来源闸门的只读小规模专测；因为复现依赖本机真实 Wiki 卡片（黏性融合/希克定律），必须传 `--live` 只读现有索引；未传 `--live` 直接失败且不访问真实索引。缺索引、`--only` 中有未知 id、或运行前后索引/脚本 SHA 变化也直接失败。不建库、不写缓存，不改现有分母，原 21 题不变。

```sh
python3 skills/prompt-translator/checks/clarification.py --live \
  --skill-dir .tmp/translator-flow-audit/pre-clarify --tag baseline
python3 skills/prompt-translator/checks/clarification.py --live \
  --skill-dir skills/prompt-translator --tag current
```

- 21 个用例：山景错配（尾句/无尾句前缀/纯原话）不得出现黏性融合/希克定律；同时相关弱匹配（视差滚动 + 事件防抖）必须保留；山景错配与相关弱匹配同现时只剔除错配项；双义防抖给出两义且 ambiguous=true；停输与回车命中事件防抖而非影像防抖；否定保留 excluded 线索；谢谢/闲聊/概念问答/只有元指令等无输出例保持静默。
- 每例同时检查 `--query --format json`、`--query --format brief`、Pi stdin（source=pi）三个出口；正向例除候选名外还核对 JSON 的完整公开 plain 必须出现在 brief 与 Pi 的同一词条行（若长卡在 Pi 预算内确被截断，则核对有实义头句）；两类山景允许空候选但不得出现错配词，只允许视差滚动候选，且 Pi stdin 必须有理解提示或正确解释，不能只靠空结果通过。
- 默认报告：`.tmp/translator-flow-audit/eval-clarification-{tag}.json/.md`；运行前后核对索引和脚本 SHA256，任一变化计入失败。

# 任务台账与清扫脚本

## 任务与台账

- 台账位置：`~/.agents/cleanup-ledger.md`（全机共用一份，可用 `--ledger` 替换）。
- 状态文件：`<台账>.tasks.json`，由脚本原子读写并记录候选身份与 `sha256` 摘要（仅小文件）；台账末尾的 `<!-- cleanup-task:v1:begin -->` 注释块只做展示，旧脚本会当作普通文本跳过，不会误删。
- 状态键：`任务ID@工作区真实路径`，同会话多任务互不串扰；任务 ID 只允许 1–64 位字母数字及 `._:@-`。
- 传统表格行（`验收后删` 24 小时、`自动清理` 72 小时、`只列清单` 7 天）继续兼容。

## 任务命令

```bash
python3 ~/.agents/skills/cleanup/scripts/sweep.py \
  --task 任务ID --action 动作 --root 工作区路径 [--source 会话ID] \
  [--short PATH ...] [--work PATH ...] [--team PATH ...] [--protect PATH ...] \
  [--dry-run] [--json]
```

| 动作 | 行为 |
|---|---|
| `begin` | 开工或返工，冻结旧清理直到下次 `deliver`；不解除显式 `hold`。 |
| `deliver` | 交付后按 `short` 24h / `work` 72h / `team` 168h 重新计时；无新变更的重复交付不续期。 |
| `hold` | 显式无限暂停，`begin` 和 `deliver` 都不会解除。 |
| `resume` | 解除 `hold` 并按完整静默期重新计时；不代表验收。 |
| `accept` | 仅限已交付且未 `hold` 的任务，把候选到期时间提前到现在，不删保护项；返工或 `hold` 中会拒绝。 |
| `protect` | 独立加保护（支持文件或目录），不改期限、不交付、不算验收，并接管/移除同路径旧条目。 |
| `status` | 只读查看状态、到期时间与保护项，不续期、不清理。 |

- `--short` / `--work` / `--team` 只收工作区内普通文件（拒目录、符号链接链、硬链、越界路径和控制文件）。
- 返工修改过文件后，旧登记的候选会在到期复核时因身份或摘要不符而保留并标记退役；如需纳入新版本，重新 `begin`/`deliver` 传入路径。
- `--action` 命令只处理当前任务；无 `--action` 的普通 `sweep.py` 在锁内同时清扫传统台账行和所有已到期任务候选。

## 回收与安全

- 优先移入系统废纸篓/回收站，不直接 `rm`：macOS Finder（失败退回 `~/.Trash`）、Windows 回收站、Linux `gio trash` 或 XDG Trash。
- 回收记录追加到 `~/.agents/cleanup-trash.log`；需要找回时先查这份日志或直接在废纸篓「放回原处」。
- 卷未挂载或父目录缺失时保留记录、标跳过；确认文件已不存在才移除记录。
- 台账与任务读写全程持 `<台账>.lock` 排他锁；并发冲突时打印「另一 sweep 正在跑，跳过」并退出 0。
- 状态文件损坏时，普通清扫与钩子保守跳过，不删文件、不改台账、不补登自动项；需人工修复 `<台账>.tasks.json`。

## 触发配置（每台机器一次）

1. 普通清扫：执行 `python3 ~/.agents/skills/cleanup/scripts/sweep.py`（可加 `--dry-run` 预演）。
2. Alma 钩子：在 `~/.config/alma/hooks.json` 的 `hooks.chat.message.didReceive` 下配置匹配 `.*` 的 command：`python3 "$HOME/.agents/bin/cleanup-sweep.py" --alma-hook >/dev/null`，`timeout` 设为 `15000`（毫秒）。不要把原始事件写入日志。
3. 可选定时：macOS launchd 每天 04:15 调同一脚本，不带 `--alma-hook`（`~/Library/LaunchAgents/com.alma.cleanup-sweep.plist`）。
4. 若宿主读不到软链指向的受保护目录（如 `~/Downloads`），把脚本复制到 `~/.agents/bin/cleanup-sweep.py`，钩子和 plist 均指向副本；改动 `sweep.py` 后用 `cmp` 确认一致。

## 与 Alma 钩子联动

- 回复中单独写 `cleanup-task: 任务ID [工作区]`，或本轮成功执行 `sweep.py --task 任务ID --action begin|deliver`，且能唯一匹配工作区内已登记任务时，本轮新建的 `.tmp/` 文件和过程 `PLAN.md` 会直接挂到该任务下，不写旧式自动行。
- 已被某任务以相同身份持有的路径，钩子不再补登；受任务 `protect` 保护的路径也不会补登，已有旧自动行会撤销。
- 没有唯一任务关联证据时，退回旧式 72 小时自动登记。
- 明确的保留路径若属于 `.tmp/` 或过程计划但文件不存在，跳过当轮同类候选，并撤销同会话同工作区内同类的旧自动登记。

## 自测

```bash
python3 ~/.agents/skills/cleanup/checks/test_sweep.py
python3 ~/.agents/skills/cleanup/checks/test_lifecycle.py
```

两套测试只使用工作树下临时目录、隔离台账和模拟废纸篓，不碰正式台账和系统废纸篓。

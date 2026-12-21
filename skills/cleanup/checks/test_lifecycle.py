#!/usr/bin/env python3
"""run_task 生命周期隔离测试：python3 skills/cleanup/checks/test_lifecycle.py

覆盖：首次直交交付、short/work/team 三档静默、begin 冻结与返工交付重新计时、
重复交付与 status 不续期也不提前清、hold 无限等待与 resume 重新计时、
accept 提前清与返工中不可清、protect 优先（含目录、改写、替换、symlink 链、工作区外）、
多任务同线程与多工作区隔离，另含一条避开真实到期的 CLI smoke。

只用当前工作树下的临时目录、自建台账、自建状态和假废纸篓；不碰正式台账与系统废纸篓。
验收只看实际文件去留，不依赖脚本内部字段。时间一律取整分钟。
"""

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
SKILL_DIR = os.path.dirname(HERE)
WORKTREE = os.path.dirname(os.path.dirname(SKILL_DIR))
sys.path.insert(0, SCRIPTS)
import sweep  # noqa: E402

MIN = dt.timedelta(minutes=1)
SHORT = dt.timedelta(hours=24)
WORK = dt.timedelta(days=3)
TEAM = dt.timedelta(days=7)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(sweep, "run_task", None)),
                        "sweep.run_task 尚未实现，生命周期用例不能算通过")
        os.makedirs(WORKTREE, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="cleanup-lifecycle-test-", dir=WORKTREE)
        self.workspace = os.path.join(self.tmp, "workspace")
        os.makedirs(self.workspace)
        self.ledger = os.path.join(self.tmp, "ledger.md")
        self.trash_log = os.path.join(self.tmp, "trash.log")
        self.trash_dir = os.path.join(self.tmp, "fake-trash")
        self.t_now = dt.datetime(2024, 5, 6, 9, 0, 0)  # 无时区、整分钟

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def file(self, rel, content="x"):
        path = os.path.join(self.workspace, rel)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def fake_trash(self, path):
        os.makedirs(self.trash_dir, exist_ok=True)
        dest = sweep.unique_dest(self.trash_dir, os.path.basename(path.rstrip("/")))
        shutil.move(path, dest)
        return dest, "fake"

    def act(self, action, task="t1", root=None, now=None, dry_run=False, **kwargs):
        with mock.patch.object(sweep, "trash_path", self.fake_trash):
            return sweep.run_task(self.ledger, self.trash_log, task, action,
                                  root if root is not None else self.workspace,
                                  now=now if now is not None else self.t_now,
                                  dry_run=dry_run, **kwargs)

    def act_refused_ok(self, action, **kwargs):
        """不安全或当前不允许的动作可以直接报错；忽略异常，随后按文件去留验收。

        AttributeError/TypeError 是实现缺失或签名不符，不属于「允许报错」的范围。
        """
        try:
            return self.act(action, **kwargs)
        except (AttributeError, TypeError):
            raise
        except Exception:
            return None

    def run_sweep(self, now, dry_run=False):
        with mock.patch.object(sweep, "trash_path", self.fake_trash):
            return sweep.run(self.ledger, self.trash_log, dry_run, now=now)

    # -- 交付与三档静默 ----------------------------------------------------
    def test_deliver_first_without_begin_clears_at_24h(self):
        path = self.file(".tmp/notes.txt")
        self.act("deliver", short=[".tmp/notes.txt"])
        self.run_sweep(self.t_now + SHORT - MIN)
        self.assertTrue(os.path.exists(path), "short 未满 24 小时不应清")
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertFalse(os.path.exists(path), "short 满 24 小时应清")
        self.assertTrue(os.path.exists(os.path.join(self.trash_dir, "notes.txt")),
                        "到期文件应移入废纸篓而不是直接删除")

    def test_three_tiers_expire_at_24h_3d_7d(self):
        short_path = self.file(".tmp/short.log")
        work_path = self.file(".tmp/work.json")
        team_path = self.file("team/notes.md")
        self.act("deliver", short=[".tmp/short.log"], work=[".tmp/work.json"],
                 team=["team/notes.md"])
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertFalse(os.path.exists(short_path), "short 24 小时到期")
        self.assertTrue(os.path.exists(work_path), "work 未到 3 天")
        self.assertTrue(os.path.exists(team_path), "team 未到 7 天")
        self.run_sweep(self.t_now + WORK + MIN)
        self.assertFalse(os.path.exists(work_path), "work 3 天到期")
        self.assertTrue(os.path.exists(team_path), "team 未到 7 天")
        self.run_sweep(self.t_now + TEAM + MIN)
        self.assertFalse(os.path.exists(team_path), "team 7 天到期")

    # -- begin / 返工 ------------------------------------------------------
    def test_begin_freezes_new_task_until_deliver(self):
        path = self.file(".tmp/draft.md")
        self.act("begin", short=[".tmp/draft.md"])
        late = self.t_now + dt.timedelta(days=30)
        self.run_sweep(late)
        self.assertTrue(os.path.exists(path), "begin 后未交付，一直冻结")
        self.act("deliver", short=[".tmp/draft.md"], now=late)
        self.run_sweep(late + SHORT - MIN)
        self.assertTrue(os.path.exists(path), "交付后 24 小时内不清")
        self.run_sweep(late + SHORT + MIN)
        self.assertFalse(os.path.exists(path), "交付后满 24 小时应清")

    def test_rework_begin_then_deliver_restarts_timer(self):
        path = self.file(".tmp/rework.txt")
        self.act("deliver", short=[".tmp/rework.txt"])
        rework = self.t_now + dt.timedelta(hours=10)
        self.act("begin", short=[".tmp/rework.txt"], now=rework)
        self.act("deliver", short=[".tmp/rework.txt"], now=rework)
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.exists(path), "返工交付后按新时间计时，不按旧到期清")
        self.run_sweep(rework + SHORT - MIN)
        self.assertTrue(os.path.exists(path), "新计时未满 24 小时")
        self.run_sweep(rework + SHORT + MIN)
        self.assertFalse(os.path.exists(path), "新计时满 24 小时应清")

    def test_repeat_deliver_without_begin_neither_extends_nor_clears_early(self):
        path = self.file(".tmp/same.txt")
        self.act("deliver", short=[".tmp/same.txt"])
        self.act("deliver", short=[".tmp/same.txt"])  # 不经 begin、无变化
        self.run_sweep(self.t_now + MIN)
        self.assertTrue(os.path.exists(path), "重复 deliver 不应提前清")
        self.act("deliver", short=[".tmp/same.txt"], now=self.t_now + dt.timedelta(hours=12))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertFalse(os.path.exists(path), "重复 deliver 不应延长到期时间")

    def test_status_neither_extends_nor_clears_early(self):
        path = self.file(".tmp/status.txt")
        self.act("deliver", short=[".tmp/status.txt"])
        self.act("status")
        self.run_sweep(self.t_now + MIN)
        self.assertTrue(os.path.exists(path), "status 不应提前清")
        self.act("status", now=self.t_now + dt.timedelta(hours=12))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertFalse(os.path.exists(path), "status 不应延长到期时间")

    # -- hold / resume -----------------------------------------------------
    def test_hold_waits_indefinitely_and_begin_deliver_do_not_lift_it(self):
        path = self.file(".tmp/held.txt")
        self.act("deliver", short=[".tmp/held.txt"])
        self.act("hold", short=[".tmp/held.txt"])
        day_later = self.t_now + dt.timedelta(days=1)
        self.act("begin", short=[".tmp/held.txt"], now=day_later)
        self.act("deliver", short=[".tmp/held.txt"], now=day_later)
        self.run_sweep(self.t_now + dt.timedelta(days=60))
        self.assertTrue(os.path.exists(path), "hold 后 begin/deliver 不解除显式暂停")

    def test_resume_after_hold_restarts_timer(self):
        path = self.file(".tmp/resumed.txt")
        self.act("deliver", short=[".tmp/resumed.txt"])
        self.act("hold", short=[".tmp/resumed.txt"])
        resume = self.t_now + dt.timedelta(days=30)
        self.run_sweep(resume)
        self.assertTrue(os.path.exists(path), "resume 前一直等")
        self.act("resume", short=[".tmp/resumed.txt"], now=resume)
        self.run_sweep(resume + SHORT - MIN)
        self.assertTrue(os.path.exists(path), "resume 后重新计时，未满 24 小时不清")
        self.run_sweep(resume + SHORT + MIN)
        self.assertFalse(os.path.exists(path), "resume 后满 24 小时应清")

    # -- accept ------------------------------------------------------------
    def test_accept_clears_confirmed_candidates_before_due(self):
        path = self.file(".tmp/accepted.txt")
        self.act("deliver", short=[".tmp/accepted.txt"])
        accept = self.t_now + dt.timedelta(hours=1)
        self.act("accept", short=[".tmp/accepted.txt"], now=accept)
        self.run_sweep(accept + MIN)
        self.assertFalse(os.path.exists(path), "验收后应提前清，不等 24 小时")

    def test_accept_during_rework_without_new_delivery_cannot_clear(self):
        path = self.file(".tmp/rework-accept.txt")
        self.act("deliver", short=[".tmp/rework-accept.txt"])
        self.act("begin", short=[".tmp/rework-accept.txt"], now=self.t_now + dt.timedelta(hours=2))
        self.act_refused_ok("accept", short=[".tmp/rework-accept.txt"],
                            now=self.t_now + dt.timedelta(hours=3))
        self.run_sweep(self.t_now + dt.timedelta(hours=4))
        self.assertTrue(os.path.exists(path), "返工进行中无新交付不可清")
        redeliver = self.t_now + dt.timedelta(hours=4)
        self.act("deliver", short=[".tmp/rework-accept.txt"], now=redeliver)
        self.run_sweep(redeliver + SHORT + MIN)
        self.assertFalse(os.path.exists(path), "重新交付后按新计时到期应清")

    def test_accept_before_delivery_cannot_clear(self):
        path = self.file(".tmp/undelivered.txt")
        self.act("begin", short=[".tmp/undelivered.txt"])
        self.act_refused_ok("accept", short=[".tmp/undelivered.txt"], now=self.t_now + MIN)
        self.run_sweep(self.t_now + dt.timedelta(days=2))
        self.assertTrue(os.path.exists(path), "未交付时 accept 不可清")

    # -- protect 与不安全路径 ------------------------------------------------
    def test_protect_file_wins_over_deliver_accept_and_due(self):
        path = self.file("deliverable/report.md")
        self.act("deliver", short=["deliverable/report.md"])
        self.act("protect", protect=["deliverable/report.md"], now=self.t_now + MIN)
        self.act("accept", short=["deliverable/report.md"], now=self.t_now + dt.timedelta(hours=1))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.exists(path), "protect 优先：验收与到期都不删")

    def test_protect_directory_covers_children(self):
        inner = self.file("out/final/result.csv")
        folder = os.path.dirname(inner)
        self.act("protect", protect=["out/final"])
        self.act("deliver", short=["out/final/result.csv"])
        self.act("accept", short=["out/final/result.csv"], now=self.t_now + dt.timedelta(hours=1))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.isdir(folder), "受保护目录仍在")
        self.assertTrue(os.path.exists(inner), "受保护目录下的候选不删")

    def test_protect_survives_rewrite_and_replace(self):
        path = self.file("out/keep.md", "v1")
        self.act("protect", protect=["out/keep.md"])
        self.act("deliver", short=["out/keep.md"])
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("v2 改写")
        os.remove(path)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("v3 替换")  # 新 inode
        self.act("accept", short=["out/keep.md"], now=self.t_now + dt.timedelta(hours=1))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.exists(path), "protect 路径改写、替换后仍不删")

    def test_symlink_chain_target_not_deleted(self):
        real = self.file("out/real.md", "data")
        mid = os.path.join(self.workspace, "out", "mid.md")
        entry = os.path.join(self.workspace, "out", "entry.md")
        os.symlink(real, mid)
        os.symlink(mid, entry)
        self.act_refused_ok("deliver", short=["out/entry.md"])
        self.act_refused_ok("accept", short=["out/entry.md"], now=self.t_now + dt.timedelta(hours=1))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.exists(real), "symlink 链指向的真实文件不删")
        self.assertTrue(os.path.islink(entry) and os.path.islink(mid), "symlink 链本身不删")

    def test_directory_candidate_not_deleted(self):
        inner = self.file("scratch/inner.txt")
        folder = os.path.dirname(inner)
        self.act_refused_ok("deliver", short=["scratch"])
        self.act_refused_ok("accept", short=["scratch"], now=self.t_now + dt.timedelta(hours=1))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.isdir(folder), "目录候选不删")
        self.assertTrue(os.path.exists(inner), "目录内容不删")

    def test_outside_workspace_path_not_deleted(self):
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere, exist_ok=True)
        outside = os.path.join(elsewhere, "outside.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("x")
        for spec in (outside, os.path.join("..", "elsewhere", "outside.txt")):
            self.act_refused_ok("deliver", short=[spec])
            self.act_refused_ok("accept", short=[spec], now=self.t_now + dt.timedelta(hours=1))
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.exists(outside), "工作区外路径不删")

    # -- 多任务与多工作区隔离 ------------------------------------------------
    def test_tasks_isolated_in_same_thread(self):
        held = self.file(".tmp/a.txt")
        accepted = self.file(".tmp/b.txt")
        self.act("deliver", task="task-a", short=[".tmp/a.txt"], source="thread-1")
        self.act("deliver", task="task-b", short=[".tmp/b.txt"], source="thread-1")
        self.act("hold", task="task-a", short=[".tmp/a.txt"], source="thread-1")
        self.act("accept", task="task-b", short=[".tmp/b.txt"], source="thread-1",
                 now=self.t_now + MIN)
        self.run_sweep(self.t_now + MIN * 2)
        self.assertFalse(os.path.exists(accepted), "同线程另一任务验收只清自己")
        self.assertTrue(os.path.exists(held), "同线程 hold 的任务不受影响")
        self.run_sweep(self.t_now + dt.timedelta(days=30))
        self.assertTrue(os.path.exists(held), "同线程 hold 的任务 30 天后仍在")

    def test_tasks_isolated_across_workspaces(self):
        other_ws = os.path.join(self.tmp, "workspace2")
        os.makedirs(os.path.join(other_ws, ".tmp"))
        here = self.file(".tmp/shared.txt")
        there = os.path.join(other_ws, ".tmp", "shared.txt")
        with open(there, "w", encoding="utf-8") as fh:
            fh.write("x")
        self.act("deliver", task="task-1", root=self.workspace, short=[".tmp/shared.txt"])
        self.act("deliver", task="task-2", root=other_ws, short=[".tmp/shared.txt"])
        self.act("accept", task="task-1", root=self.workspace, short=[".tmp/shared.txt"],
                 now=self.t_now + MIN)
        self.run_sweep(self.t_now + MIN * 2)
        self.assertFalse(os.path.exists(here), "task-1 验收只清自己工作区")
        self.assertTrue(os.path.exists(there), "不同工作区同相对路径不受牵连")
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertFalse(os.path.exists(there), "task-2 按自己的 24 小时到期")

    # -- dry-run 与 CLI ----------------------------------------------------
    def test_dry_run_does_not_apply(self):
        path = self.file(".tmp/dry.txt")
        self.act("deliver", short=[".tmp/dry.txt"], dry_run=True)
        self.run_sweep(self.t_now + SHORT + MIN)
        self.assertTrue(os.path.exists(path), "dry_run 的 deliver 不应生效")
        self.act("deliver", short=[".tmp/dry.txt"])
        self.act("accept", short=[".tmp/dry.txt"], now=self.t_now + MIN, dry_run=True)
        self.run_sweep(self.t_now + MIN * 2)
        self.assertTrue(os.path.exists(path), "dry_run 的 accept 不应提前清")
        self.act("accept", short=[".tmp/dry.txt"], now=self.t_now + MIN * 3)
        self.run_sweep(self.t_now + MIN * 4)
        self.assertFalse(os.path.exists(path), "真正 accept 后应清")

    def test_cli_smoke_avoids_real_expiry(self):
        path = self.file(".tmp/cli.md")
        self.file(".tmp/other.md")
        self.file("team/notes.md")
        self.file("out/keep.md")
        self.file("out/keep2.md")
        base = [sys.executable, os.path.join(SCRIPTS, "sweep.py"),
                "--ledger", self.ledger, "--trash-log", self.trash_log]
        delivered = subprocess.run(
            base + ["--json", "--task", "cli-task", "--action", "deliver",
                    "--root", self.workspace, "--source", "thread-cli",
                    "--work", ".tmp/cli.md",
                    "--protect", "out/keep.md", "--protect", "out/keep2.md"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        json.loads(delivered.stdout)  # --json 应输出可解析 JSON，不假设具体字段
        begun = subprocess.run(
            base + ["--json", "--task", "cli-task", "--action", "begin",
                    "--root", self.workspace, "--source", "thread-cli",
                    "--short", ".tmp/cli.md", "--short", ".tmp/other.md",
                    "--team", "team/notes.md", "--protect", "out/keep.md"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(begun.returncode, 0, begun.stderr)
        json.loads(begun.stdout)
        plain = subprocess.run(base, capture_output=True, text=True, timeout=60)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertTrue(os.path.exists(path), "CLI 登记的 short 未到期，文件仍在")

    def test_accept_while_hold_rejected_and_does_not_change_phase(self):
        path = self.file(".tmp/hold-accept.txt")
        self.act("deliver", task="th", short=[".tmp/hold-accept.txt"])
        self.act("hold", task="th", now=self.t_now + MIN)
        r = self.act("accept", task="th", now=self.t_now + MIN * 2)
        self.assertEqual(r.get("error"), "hold")
        self.assertEqual(self.act("status", task="th", now=self.t_now + MIN * 3).get("status"), "delivered")
        self.assertTrue(os.path.exists(path))
        self.act("resume", task="th", now=self.t_now + MIN * 4)
        self.run_sweep(self.t_now + MIN * 5)
        self.assertTrue(os.path.exists(path))
        self.run_sweep(self.t_now + SHORT + MIN * 4)
        self.assertFalse(os.path.exists(path))

    def test_rework_without_reregister_and_cross_task_protect(self):
        a = self.file(".tmp/rework-mod.txt", "v1")
        shared = self.file(".tmp/shared-protect.txt", "s")
        self.act("deliver", task="ta", short=[".tmp/rework-mod.txt", ".tmp/shared-protect.txt"])
        self.act("protect", task="tb", protect=[".tmp/shared-protect.txt"], now=self.t_now + MIN)
        self.act("begin", task="ta", now=self.t_now + MIN * 2)
        with open(a, "w", encoding="utf-8") as fh:
            fh.write("v2")
        self.act("deliver", task="ta", now=self.t_now + MIN * 3)
        self.run_sweep(self.t_now + SHORT + MIN * 10)
        self.assertTrue(os.path.exists(a))
        self.assertTrue(os.path.exists(shared))

    @unittest.skipUnless(hasattr(os.stat("."), "st_birthtime"), "需要 st_birthtime")
    def test_alma_hook_attaches_to_delivered_task_from_now(self):
        path = self.file(".tmp/late.json", "{}")
        st = os.lstat(path)
        self.act("deliver", task="tl")
        ev = {
            "hook": "chat.message.didReceive",
            "input": {
                "threadId": "th-late",
                "workspace": self.workspace,
                "message": {"role": "assistant", "parts": [{
                    "type": "tool-Write",
                    "state": "output-available",
                    "executionStartedAt": int(st.st_birthtime * 1000) - 10,
                    "executionDurationMs": 20,
                    "input": {"file_path": ".tmp/late.json"},
                    "output": {"success": True, "file_path": ".tmp/late.json"},
                }]},
                "response": {"content": "done\ncleanup-task: tl"},
            },
        }
        now_attach = self.t_now + dt.timedelta(hours=48)
        with mock.patch.object(sweep, "trash_path", self.fake_trash):
            r = sweep.run(self.ledger, self.trash_log, False, hook_event=ev, now=now_attach)
        self.assertEqual(r.get("auto_attached"), 1)
        self.assertTrue(os.path.exists(path))
        self.run_sweep(now_attach + WORK - MIN)
        self.assertTrue(os.path.exists(path))
        self.run_sweep(now_attach + WORK)
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main(verbosity=2)

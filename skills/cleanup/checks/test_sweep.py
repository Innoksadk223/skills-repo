#!/usr/bin/env python3
"""sweep.py 自测：python3 skills/cleanup/checks/test_sweep.py

覆盖：dry-run、实跑、幂等、符号链接、卷未挂载、父目录不在、并发锁、Finder 重名落点。
只动临时目录与本进程自建的废纸篓测试条目（名字以 cleanup-sweep-selftest- 开头），不碰真实台账。
"""

import datetime as dt
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)
import sweep  # noqa: E402

HEADER = ("| 路径 | 项目 | 档位 | 交付时间 | 到期时间 | 来源线程 | 说明 |\n"
          "|------|------|------|----------|----------|----------|------|\n")


def fmt(hours_from_now):
    return (dt.datetime.now() + dt.timedelta(hours=hours_from_now)).strftime("%Y-%m-%d %H:%M")


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cleanup-sweep-test-")
        self.ledger = os.path.join(self.tmp, "ledger.md")
        self.trash_log = os.path.join(self.tmp, "trash.log")
        self.trash_prefix = f"cleanup-sweep-selftest-{os.getpid()}"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        trash = os.path.expanduser("~/.Trash")
        try:
            names = [n for n in os.listdir(trash) if n.startswith(self.trash_prefix)]
        except OSError:
            names = []
        for name in names:
            p = os.path.join(trash, name)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.unlink(p)
                except OSError:
                    pass

    # -- helpers ---------------------------------------------------------
    def write_ledger(self, rows):
        with open(self.ledger, "w", encoding="utf-8") as fh:
            fh.write(HEADER)
            for row in rows:
                fh.write(row + "\n")

    def read_ledger(self):
        with open(self.ledger, encoding="utf-8") as fh:
            return fh.read()

    def make_file(self, rel, content="x"):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)
        return p

    def row(self, path, due_hours=-1):
        return f"| {path} | 测试 | 验收后删 | {fmt(-25)} | {fmt(due_hours)} | - | 自测条目 |"

    def run_sweep(self, dry_run=False):
        return sweep.run(self.ledger, self.trash_log, dry_run)

    # -- cases -----------------------------------------------------------
    def test_dry_run_reports_without_changing(self):
        p = self.make_file("a.txt")
        self.write_ledger([self.row(p)])
        before = self.read_ledger()
        r = self.run_sweep(dry_run=True)
        self.assertEqual(r["would_clear"], 1)
        self.assertEqual(r["cleared"], 0)
        self.assertIn("dry-run", r["line"])
        self.assertTrue(os.path.lexists(p))
        self.assertEqual(self.read_ledger(), before)
        self.assertEqual(r["items"][0]["status"], "would_trash")

    def test_real_run_trashes_then_idempotent(self):
        rel = f"{self.trash_prefix}-real.txt"
        p = self.make_file(rel)
        self.write_ledger([self.row(p)])
        r = self.run_sweep()
        self.assertEqual((r["due"], r["cleared"]), (1, 1))
        self.assertFalse(os.path.lexists(p))
        self.assertEqual(r["items"][0]["status"], "trashed")
        dest = r["items"][0]["trash_path"]
        self.assertTrue(os.path.lexists(dest), f"落点不存在：{dest}")
        self.assertTrue(dest.startswith(os.path.expanduser("~/.Trash")))
        self.assertNotIn(rel, self.read_ledger())
        with open(self.trash_log, encoding="utf-8") as fh:
            log = fh.read()
        self.assertIn(p, log)
        self.assertIn(dest, log)
        # 幂等：台账只剩表头，再跑一次什么都不做
        r2 = self.run_sweep()
        self.assertEqual((r2["due"], r2["cleared"], r2["kept"]), (0, 0, 0))
        self.assertEqual(r2["line"], "到期 0 / 清 0 / 留 0")

    def test_not_due_kept(self):
        p = self.make_file("later.txt")
        self.write_ledger([self.row(p, due_hours=5)])
        r = self.run_sweep()
        self.assertEqual(r["items"][0]["status"], "kept")
        self.assertTrue(os.path.lexists(p))
        self.assertIn("later.txt", self.read_ledger())

    def test_symlink_rejected_and_row_kept(self):
        target = self.make_file(f"{self.trash_prefix}-target.txt")
        link = os.path.join(self.tmp, f"{self.trash_prefix}-link.txt")
        os.symlink(target, link)
        self.write_ledger([self.row(link)])
        r = self.run_sweep()
        self.assertEqual(r["items"][0]["status"], "rejected")
        self.assertEqual(r["items"][0]["reason"], "symlink")
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.lexists(target))
        self.assertIn(link, self.read_ledger())

    def test_missing_file_drops_row(self):
        p = os.path.join(self.tmp, "already-gone.txt")  # 父目录在，文件不在
        self.write_ledger([self.row(p)])
        r = self.run_sweep()
        self.assertEqual(r["items"][0]["status"], "missing")
        self.assertEqual(r["cleared"], 1)
        self.assertNotIn("already-gone.txt", self.read_ledger())

    def test_unmounted_volume_skipped_and_row_kept(self):
        if sys.platform == "darwin":
            p = f"/Volumes/NoSuchVolume-{os.getpid()}/work/x.txt"
            expect_reason = "volume-unmounted"
        else:
            self.skipTest("macOS /Volumes 专用")
        self.write_ledger([self.row(p)])
        r = self.run_sweep()
        self.assertEqual(r["items"][0]["status"], "skipped")
        self.assertEqual(r["items"][0]["reason"], expect_reason)
        self.assertEqual(r["cleared"], 0)
        self.assertIn(p, self.read_ledger())
        self.assertIn("卷未挂载", r["line"])
        # dry-run 也照样跳过、不把行当成 would_drop
        r2 = self.run_sweep(dry_run=True)
        self.assertEqual(r2["items"][0]["status"], "skipped")
        self.assertIn(p, self.read_ledger())

    def test_windows_drive_unmounted_unit(self):
        from unittest import mock
        old_name = os.name
        os.name = "nt"
        try:
            with mock.patch.object(sys, "platform", "win32"):
                reason, detail = sweep.missing_skip_reason("Z:\\cleanup-test\\x.txt")
        finally:
            os.name = old_name
        self.assertEqual((reason, detail), ("volume-unmounted", "Z:"))

    def test_parent_missing_skipped_and_row_kept(self):
        p = os.path.join(self.tmp, "vanished-dir", "f.txt")
        self.write_ledger([self.row(p)])
        r = self.run_sweep()
        self.assertEqual(r["items"][0]["status"], "skipped")
        self.assertEqual(r["items"][0]["reason"], "parent-missing")
        self.assertIn(p, self.read_ledger())

    def test_concurrent_lock_skips(self):
        p = self.make_file("locked.txt")
        self.write_ledger([self.row(p)])
        before = self.read_ledger()
        handle, locked = sweep.acquire_lock(self.ledger)
        self.assertTrue(locked)
        try:
            r = self.run_sweep()
            self.assertTrue(r.get("skipped"))
            self.assertEqual(r["line"], "另一 sweep 正在跑，跳过")
            self.assertTrue(os.path.lexists(p))
            self.assertEqual(self.read_ledger(), before)
        finally:
            sweep.release_lock(handle)
        # 锁释放后照常清
        r2 = self.run_sweep()
        self.assertFalse(r2.get("skipped"))
        self.assertEqual(r2["cleared"], 1)

    def test_concurrent_lock_subprocess(self):
        p = self.make_file("locked2.txt")
        self.write_ledger([self.row(p)])
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); import sweep, time; "
             "h, ok = sweep.acquire_lock(sys.argv[2]); print(int(ok), flush=True); "
             "time.sleep(5) if ok else None",
             SCRIPTS, self.ledger],
            stdout=subprocess.PIPE, text=True)
        try:
            first = holder.stdout.readline().strip()
            self.assertEqual(first, "1")
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPTS, "sweep.py"),
                 "--ledger", self.ledger, "--trash-log", self.trash_log],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "另一 sweep 正在跑，跳过")
            self.assertTrue(os.path.lexists(p))
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()

    def test_new_trash_dest_rename_detection(self):
        fake_trash = os.path.join(self.tmp, "fake-trash")
        os.makedirs(fake_trash)
        before = set(os.listdir(fake_trash))
        # 无新增 → 说明文字，不写错路径
        self.assertEqual(sweep._new_trash_dest(fake_trash, before, "a.txt"), sweep.TRASH_UNKNOWN)
        # 唯一新增（Finder 改名后的样子）
        renamed = "a 凌晨3.58.39.txt"
        open(os.path.join(fake_trash, renamed), "w").close()
        self.assertEqual(sweep._new_trash_dest(fake_trash, before, "a.txt"),
                         os.path.join(fake_trash, renamed))
        # 多个新增但含原名 → 取原名
        open(os.path.join(fake_trash, "a.txt"), "w").close()
        self.assertEqual(sweep._new_trash_dest(fake_trash, before, "a.txt"),
                         os.path.join(fake_trash, "a.txt"))
        # 多个新增且都跟原名无关 → 说明文字
        before2 = set(os.listdir(fake_trash))
        open(os.path.join(fake_trash, "b1.txt"), "w").close()
        open(os.path.join(fake_trash, "c2.txt"), "w").close()
        self.assertEqual(sweep._new_trash_dest(fake_trash, before2, "zzz.txt"), sweep.TRASH_UNKNOWN)

    @unittest.skipUnless(sys.platform == "darwin", "Finder 废纸篓专用")
    def test_finder_rename_actual_dest(self):
        trash = os.path.expanduser("~/.Trash")
        os.makedirs(trash, exist_ok=True)
        name = f"{self.trash_prefix}-dup.txt"
        occupied = os.path.join(trash, name)
        with open(occupied, "w", encoding="utf-8") as fh:
            fh.write("occupied")
        src = self.make_file(name, "new")
        dest, backend = sweep.trash_macos(src)
        self.assertFalse(os.path.lexists(src))
        self.assertNotEqual(dest, occupied)
        self.assertTrue(os.path.lexists(dest), f"返回的落点不存在：{dest}")
        self.assertTrue(os.path.lexists(occupied), "占位条目不应被动到")
        with open(dest, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "new")


if __name__ == "__main__":
    unittest.main(verbosity=2)

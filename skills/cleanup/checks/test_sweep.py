#!/usr/bin/env python3
"""sweep.py 自测：python3 skills/cleanup/checks/test_sweep.py

覆盖：原 sweep 回归、Alma hook 补登记、72 小时到期、保护与拦截、身份复核、隔离废纸篓。
只使用工作树下临时目录、自建台账和模拟废纸篓，不碰正式台账与真实用户文件。
"""

import datetime as dt
import json
import os
import re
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

HEADER = ("| 路径 | 项目 | 档位 | 交付时间 | 到期时间 | 来源线程 | 说明 |\n"
          "|------|------|------|----------|----------|----------|------|\n")


def _has_birthtime():
    try:
        probe = WORKTREE if os.path.exists(WORKTREE) else "."
        return getattr(os.stat(probe), "st_birthtime", None) is not None
    except OSError:
        return False


HAS_BIRTHTIME = _has_birthtime()
requires_birthtime = unittest.skipUnless(
    HAS_BIRTHTIME, "本平台 stat 没有 st_birthtime（出生时间），跳过依赖出生时间的用例")


def fmt(hours_from_now):
    return (dt.datetime.now() + dt.timedelta(hours=hours_from_now)).strftime("%Y-%m-%d %H:%M")


class SweepTest(unittest.TestCase):
    def setUp(self):
        os.makedirs(WORKTREE, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="cleanup-sweep-test-", dir=WORKTREE)
        self.workspace = os.path.join(self.tmp, "workspace")
        os.makedirs(self.workspace)
        self.ledger = os.path.join(self.tmp, "ledger.md")
        self.trash_log = os.path.join(self.tmp, "trash.log")
        self.trash_dir = os.path.join(self.tmp, "fake-trash")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def write_ledger(self, rows):
        with open(self.ledger, "w", encoding="utf-8") as fh:
            fh.write(HEADER)
            for row in rows:
                fh.write(row + "\n")

    def read_ledger(self):
        try:
            with open(self.ledger, encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return ""

    def ledger_rows(self):
        rows = []
        for line in self.read_ledger().splitlines():
            cells = sweep.split_row(line)
            if not cells or len(cells) < 4 or sweep.is_separator(cells) or sweep.header_map(cells):
                continue
            rows.append(cells)
        return rows

    def make_file(self, rel, content="x"):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)
        return p

    def make_ws_file(self, rel, content="x"):
        p = os.path.join(self.workspace, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)
        return p

    def row(self, path, due_hours=-1):
        return f"| {path} | 测试 | 验收后删 | {fmt(-25)} | {fmt(due_hours)} | - | 自测条目 |"

    def fake_trash(self, path):
        os.makedirs(self.trash_dir, exist_ok=True)
        dest = sweep.unique_dest(self.trash_dir, os.path.basename(path.rstrip("/")))
        shutil.move(path, dest)
        return dest, "trash-dir"

    def run_sweep(self, dry_run=False, **kwargs):
        with mock.patch.object(sweep, "trash_path", self.fake_trash):
            return sweep.run(self.ledger, self.trash_log, dry_run, **kwargs)

    def birth_window(self, path, duration_ms=1000, late_ms=0, future_offset_s=0.0):
        birth = os.lstat(path).st_birthtime
        if future_offset_s:
            start_ms = int((birth + future_offset_s) * 1000)
            return start_ms, duration_ms
        end_ms = int((birth - (late_ms / 1000.0)) * 1000)
        return end_ms - duration_ms, duration_ms

    def window_covering(self, paths, pad_s=1.0):
        births = [os.lstat(p).st_birthtime for p in paths]
        start = min(births) - pad_s
        end = max(births) + 0.05
        start_ms = int(start * 1000)
        return start_ms, int((end - start) * 1000)

    def write_part(self, file_path, start_ms, duration_ms, output_file_path=None):
        return {
            "type": "tool-Write",
            "state": "output-available",
            "executionStartedAt": start_ms,
            "executionDurationMs": duration_ms,
            "input": {"file_path": file_path},
            "output": {
                "file_path": file_path if output_file_path is None else output_file_path,
                "bytes_written": 1,
                "updatedAt": "2026-12-21T00:00:00Z",
            },
        }

    def bash_part(self, command, cwd, start_ms, duration_ms, exit_code=0,
                  timed_out=False, background=False, state="output-available"):
        return {
            "type": "tool-Bash",
            "state": state,
            "executionStartedAt": start_ms,
            "executionDurationMs": duration_ms,
            "input": {"command": command},
            "output": {
                "cwd": cwd,
                "exitCode": exit_code,
                "timedOut": timed_out,
                "background": background,
            },
        }

    def event(self, parts, content="", workspace=None, hook="chat.message.didReceive",
              role="assistant", thread_id="test-thread"):
        inp = {
            "threadId": thread_id,
            "message": {"id": "m1", "role": role, "parts": parts},
            "response": {"content": content},
        }
        if workspace is not None:
            inp["workspace"] = workspace
        return {"hook": hook, "input": inp}

    def register_ws_tmp(self, rel, content="x", now=None):
        path = self.make_ws_file(rel, content)
        start_ms, duration_ms = self.birth_window(path)
        rel_arg = rel if rel.startswith(".tmp/") else rel
        part = self.bash_part(f"cat > {rel_arg}", self.workspace, start_ms, duration_ms)
        result = self.run_sweep(hook_event=self.event([part]), now=now)
        return path, result

    def auto_row(self, path, root, thread_id="test-thread", due_hours=5):
        note = sweep._encode_auto_note("tmp", root, {
            "dev": 1, "ino": 2, "mtime_ns": 3, "size": 4, "birth_ns": 5,
        })
        return (f"| {path} | ws | {sweep.AUTO_TIER} | {fmt(-25)} | {fmt(due_hours)} | "
                f"{thread_id} | {note} |")

    # -- legacy sweep regression ----------------------------------------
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
        rel = "real.txt"
        p = self.make_file(rel)
        self.write_ledger([self.row(p)])
        r = self.run_sweep()
        self.assertEqual((r["due"], r["cleared"]), (1, 1))
        self.assertFalse(os.path.lexists(p))
        self.assertEqual(r["items"][0]["status"], "trashed")
        dest = r["items"][0]["trash_path"]
        self.assertTrue(os.path.lexists(dest), f"落点不存在：{dest}")
        self.assertTrue(dest.startswith(self.trash_dir))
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
        target = self.make_file("target.txt")
        link = os.path.join(self.tmp, "link.txt")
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
        r2 = self.run_sweep(dry_run=True)
        self.assertEqual(r2["items"][0]["status"], "skipped")
        self.assertIn(p, self.read_ledger())

    def test_windows_drive_unmounted_unit(self):
        old_name = os.name
        os.name = "nt"
        try:
            from unittest import mock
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
        fake_trash = os.path.join(self.tmp, "fake-trash-unit")
        os.makedirs(fake_trash)
        before = set(os.listdir(fake_trash))
        self.assertEqual(sweep._new_trash_dest(fake_trash, before, "a.txt"), sweep.TRASH_UNKNOWN)
        renamed = "a 凌晨3.58.39.txt"
        open(os.path.join(fake_trash, renamed), "w").close()
        self.assertEqual(sweep._new_trash_dest(fake_trash, before, "a.txt"),
                         os.path.join(fake_trash, renamed))
        open(os.path.join(fake_trash, "a.txt"), "w").close()
        self.assertEqual(sweep._new_trash_dest(fake_trash, before, "a.txt"),
                         os.path.join(fake_trash, "a.txt"))
        before2 = set(os.listdir(fake_trash))
        open(os.path.join(fake_trash, "b1.txt"), "w").close()
        open(os.path.join(fake_trash, "c2.txt"), "w").close()
        self.assertEqual(sweep._new_trash_dest(fake_trash, before2, "zzz.txt"), sweep.TRASH_UNKNOWN)

    def test_trash_dir_rename_actual_dest(self):
        os.makedirs(self.trash_dir, exist_ok=True)
        name = "dup.txt"
        occupied = os.path.join(self.trash_dir, name)
        with open(occupied, "w", encoding="utf-8") as fh:
            fh.write("occupied")
        src = self.make_file(name, "new")
        dest, backend = self.fake_trash(src)
        self.assertFalse(os.path.lexists(src))
        self.assertNotEqual(dest, occupied)
        self.assertTrue(os.path.lexists(dest), f"返回的落点不存在：{dest}")
        with open(occupied, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "occupied")
        with open(dest, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "new")
        self.assertEqual(backend, "trash-dir")

    # -- Alma hook: registration ----------------------------------------
    @requires_birthtime
    def test_hook_bash_registers_tmp_and_write_registers_plan(self):
        settings = self.make_ws_file(".tmp/demo-export/settings.json", '{"a":1}')
        unrelated = self.make_ws_file(".tmp/unrelated.json", "same-time")
        plan = self.make_ws_file("PLAN.md", "# plan")
        start_settings, dur_settings = self.birth_window(settings)
        start_plan, dur_plan = self.birth_window(plan)
        command = ("mkdir -p .tmp/demo-export && cat > .tmp/demo-export/settings.json "
                   "; touch .tmp/SECRET-EXECUTED # SECRET-CMD-TOKEN")
        event = self.event(
            [
                self.bash_part(command, self.workspace, start_settings, dur_settings),
                self.write_part("PLAN.md", start_plan, dur_plan, output_file_path="PLAN.md"),
            ],
            content="完成说明 SECRET-RESPONSE-TOKEN",
        )
        r = self.run_sweep(hook_event=event)
        self.assertEqual(r["auto_registered"], 2, r["line"])
        rows = {row[0]: row for row in self.ledger_rows()}
        self.assertEqual(r["kept"], len(rows))
        self.assertIn(settings, rows)
        self.assertIn(plan, rows)
        self.assertNotIn(unrelated, rows)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, ".tmp", "SECRET-EXECUTED")))
        for path, row in rows.items():
            self.assertEqual(row[2], sweep.AUTO_TIER)
            self.assertEqual(row[5], "test-thread")
            self.assertIn(sweep.AUTO_MARKER, row[6])
            for key in ("root=", "dev=", "ino=", "mtime_ns=", "size=", "birth_ns="):
                self.assertIn(key, row[6])
            delivered = sweep.parse_time(row[3])
            due = sweep.parse_time(row[4])
            self.assertEqual(due - delivered, dt.timedelta(days=3))
            self.assertGreaterEqual(due - delivered, dt.timedelta(hours=72))
        ledger_text = self.read_ledger()
        self.assertNotIn("SECRET-CMD-TOKEN", ledger_text)
        self.assertNotIn("SECRET-RESPONSE-TOKEN", ledger_text)
        self.assertTrue(os.path.exists(settings))
        self.assertTrue(os.path.exists(plan))

    @requires_birthtime
    def test_hook_plan_write_tolerance_and_subdirectory_and_absolute_path(self):
        sub_plan = self.make_ws_file("demo-project/PLAN.md", "# handoff plan")
        start_ms, duration_ms = self.birth_window(sub_plan, late_ms=1)
        event = self.event(
            [self.write_part(sub_plan, start_ms, duration_ms, output_file_path=sub_plan)],
            workspace=self.workspace,
        )
        r = self.run_sweep(hook_event=event)
        self.assertEqual(r["auto_registered"], 1, r["line"])
        self.assertIn(sub_plan, self.read_ledger())

        for name in ("Plan.md", "plan.md"):
            path = self.make_ws_file(name, "# process plan")
            start_ms, duration_ms = self.birth_window(path, late_ms=1)
            event = self.event(
                [self.write_part(name, start_ms, duration_ms, output_file_path=name)],
                workspace=self.workspace,
            )
            r = self.run_sweep(hook_event=event)
            self.assertEqual(r["auto_registered"], 1, r["line"])
            self.assertIn(path, self.read_ledger())

        for blocked in (".hidden/PLAN.md", "node_modules/pkg/PLAN.md", "vendor/PLAN.md"):
            path = self.make_ws_file(blocked, "# excluded plan")
            start_ms, duration_ms = self.birth_window(path)
            event = self.event(
                [self.write_part(path, start_ms, duration_ms)],
                workspace=self.workspace,
            )
            r = self.run_sweep(hook_event=event)
            self.assertEqual(r["auto_registered"], 0, blocked)
            self.assertNotIn(path, self.read_ledger())

    @requires_birthtime
    def test_hook_write_only_uses_explicit_workspace_and_no_root_no_guess(self):
        path = self.make_ws_file(".tmp/write-only.txt", "x")
        start_ms, duration_ms = self.birth_window(path)
        part = self.write_part(".tmp/write-only.txt", start_ms, duration_ms)
        r = self.run_sweep(hook_event=self.event([part], workspace=self.workspace))
        self.assertEqual(r["auto_registered"], 1)
        self.assertIn(path, self.read_ledger())

        os.remove(self.ledger)
        path2 = self.make_ws_file(".tmp/no-root.txt", "x")
        start2, dur2 = self.birth_window(path2)
        part2 = self.write_part(".tmp/no-root.txt", start2, dur2)
        r2 = self.run_sweep(hook_event=self.event([part2]))
        self.assertEqual(r2["auto_registered"], 0)
        self.assertNotIn(path2, self.read_ledger())

        r3 = self.run_sweep(hook_event=self.event([part2], workspace="relative/ws"))
        self.assertEqual(r3["auto_registered"], 0)
        self.assertNotIn(path2, self.read_ledger())

    @requires_birthtime
    def test_hook_requires_unique_successful_bash_cwd(self):
        a = self.make_ws_file(".tmp/a.txt", "x")
        other_ws = os.path.join(self.tmp, "other-ws")
        os.makedirs(other_ws)
        b = os.path.join(other_ws, ".tmp", "b.txt")
        os.makedirs(os.path.dirname(b))
        with open(b, "w", encoding="utf-8") as fh:
            fh.write("b")
        start_a, dur_a = self.birth_window(a)
        start_b, dur_b = self.birth_window(b)
        parts = [
            self.bash_part("cat > .tmp/a.txt", self.workspace, start_a, dur_a),
            self.bash_part("cat > .tmp/b.txt", other_ws, start_b, dur_b),
        ]
        r = self.run_sweep(hook_event=self.event(parts))
        self.assertEqual(r["auto_registered"], 0)
        self.assertNotIn(a, self.read_ledger())

        # 失败 / 后台 / 超时 Bash 不能提供可信状态
        if os.path.exists(self.ledger):
            os.remove(self.ledger)
        c = self.make_ws_file(".tmp/failed.txt", "x")
        start_c, dur_c = self.birth_window(c)
        for kwargs in ({"exit_code": 1}, {"background": True}, {"timed_out": True}):
            part = self.bash_part("cat > .tmp/failed.txt", self.workspace,
                                  start_c, dur_c, **kwargs)
            r2 = self.run_sweep(hook_event=self.event([part]))
            self.assertEqual(r2["auto_registered"], 0, kwargs)
            self.assertNotIn(c, self.read_ledger())

    @requires_birthtime
    def test_hook_rejects_old_unrelated_and_bad_paths(self):
        old = self.make_ws_file(".tmp/old.txt", "old")
        unrelated = self.make_ws_file(".tmp/unrelated-same-time.txt", "u")
        # 开始端不提前：即使只早 0.5 秒也不登记
        for future_offset in (0.5, 10):
            start, dur = self.birth_window(old, future_offset_s=future_offset)
            event = self.event([
                self.bash_part("cat > .tmp/old.txt", self.workspace, start, dur)
            ])
            r = self.run_sweep(hook_event=event)
            self.assertEqual(r["auto_registered"], 0, future_offset)
            self.assertNotIn(old, self.read_ledger())
            self.assertNotIn(unrelated, self.read_ledger())
        # 结束端仅容许毫秒级误差：晚 50ms 不登记
        start_late, dur_late = self.birth_window(old, late_ms=50)
        r_late = self.run_sweep(hook_event=self.event([
            self.bash_part("cat > .tmp/old.txt", self.workspace, start_late, dur_late)
        ]))
        self.assertEqual(r_late["auto_registered"], 0)
        self.assertNotIn(old, self.read_ledger())

        external_dir = os.path.join(self.tmp, "external")
        os.makedirs(external_dir)
        ext_file = os.path.join(external_dir, "ext.json")
        with open(ext_file, "w", encoding="utf-8") as fh:
            fh.write("ext")
        os.makedirs(os.path.join(self.workspace, ".tmp"), exist_ok=True)
        link_dir = os.path.join(self.workspace, ".tmp", "linkdir")
        os.symlink(external_dir, link_dir)
        link_file = os.path.join(self.workspace, ".tmp", "linkfile.txt")
        os.symlink(ext_file, link_file)
        hard_file = os.path.join(self.workspace, ".tmp", "hard.txt")
        os.link(ext_file, hard_file)
        subdir = os.path.join(self.workspace, ".tmp", "subdir")
        os.makedirs(subdir, exist_ok=True)
        malformed = os.path.join(self.workspace, ".tmp", "bad*name.txt")
        with open(malformed, "w", encoding="utf-8") as fh:
            fh.write("bad")
        out_of_root = self.make_file("outside.txt", "out")
        start_m, dur_m = self.window_covering([link_file, hard_file, subdir, malformed, out_of_root])
        command = ("cat > .tmp/linkdir/ext.json ; cat > .tmp/linkfile.txt ; "
                   "cat > .tmp/hard.txt ; cat > .tmp/subdir ; "
                   "cat > .tmp/bad*name.txt ; cat > " + out_of_root + " ; "
                   "cat > .tmp/../outside.txt")
        r2 = self.run_sweep(hook_event=self.event([
            self.bash_part(command, self.workspace, start_m, dur_m)
        ]))
        self.assertEqual(r2["auto_registered"], 0, r2["line"])
        ledger = self.read_ledger()
        for forbidden in (link_dir, link_file, hard_file, subdir, malformed, out_of_root):
            self.assertNotIn(forbidden, ledger)

    # -- Alma hook: protections -----------------------------------------
    @requires_birthtime
    def test_hook_protects_delivery_and_keep_retracts(self):
        deliver = self.make_ws_file(".tmp/deliver.txt", "deliver")
        process = self.make_ws_file(".tmp/process.txt", "process")
        plan = self.make_ws_file("PLAN.md", "# plan")
        start_d, dur_d = self.birth_window(deliver)
        start_p, dur_p = self.birth_window(process)
        start_plan, dur_plan = self.birth_window(plan)
        event = self.event(
            [
                self.bash_part("cat > .tmp/deliver.txt", self.workspace, start_d, dur_d),
                self.bash_part("cat > .tmp/process.txt", self.workspace, start_p, dur_p),
                self.write_part("PLAN.md", start_plan, dur_plan),
            ],
            content="交付物：.tmp/deliver.txt\n成果：PLAN.md",
        )
        r = self.run_sweep(hook_event=event)
        rows = [row[0] for row in self.ledger_rows()]
        self.assertEqual(rows, [process], r["line"])
        self.assertGreaterEqual(r["auto_protected"], 2)

        # 明确的「保留：相对路径」拦截已自动登记项
        keep_event = self.event([], content="保留：.tmp/process.txt", workspace=self.workspace)
        r2 = self.run_sweep(hook_event=keep_event)
        self.assertEqual(r2["auto_retracted"], 1, r2["line"])
        self.assertEqual(self.ledger_rows(), [])
        self.assertTrue(os.path.exists(process))

        # 目录级保留同样生效
        keep_dir, keep_result = self.register_ws_tmp(".tmp/keepdir/a.txt")
        self.assertEqual(keep_result["auto_registered"], 1)
        self.assertTrue(any(row[0] == keep_dir for row in self.ledger_rows()))
        r3 = self.run_sweep(hook_event=self.event(
            [], content="保留：.tmp/keepdir/", workspace=self.workspace))
        self.assertEqual(r3["auto_retracted"], 1, r3["line"])
        self.assertEqual(self.ledger_rows(), [])
        self.assertTrue(os.path.exists(keep_dir))

    # -- Alma hook: dedupe, expiry, verification ------------------------
    @requires_birthtime
    def test_hook_duplicate_does_not_extend_expiry(self):
        path, r = self.register_ws_tmp(".tmp/dup.txt", now=dt.datetime(2026, 1, 1, 12, 0))
        self.assertEqual(r["auto_registered"], 1)
        row = self.ledger_rows()[0]
        due_before = row[4]
        start_ms, dur_ms = self.birth_window(path)
        part = self.bash_part("cat > .tmp/dup.txt", self.workspace, start_ms, dur_ms)
        event = self.event([part])
        r2 = self.run_sweep(hook_event=event, now=dt.datetime(2026, 1, 1, 13, 0))
        self.assertEqual(r2["auto_registered"], 0)
        rows = self.ledger_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][4], due_before)
        self.assertEqual(len(self.read_ledger().splitlines()), 3)

    @requires_birthtime
    def test_auto_due_trashes_unchanged_with_fake_trash(self):
        path, r = self.register_ws_tmp(".tmp/due-ok.txt", now=dt.datetime(2026, 1, 1, 12, 0))
        self.assertEqual(r["auto_registered"], 1)
        now = dt.datetime(2026, 1, 4, 12, 5)
        r2 = self.run_sweep(now=now)
        self.assertEqual((r2["due"], r2["cleared"]), (1, 1), r2["line"])
        self.assertFalse(os.path.lexists(path))
        dest = r2["items"][0]["trash_path"]
        self.assertTrue(dest.startswith(self.trash_dir))
        self.assertTrue(os.path.exists(dest))
        with open(dest, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "x")
        with open(self.trash_log, encoding="utf-8") as fh:
            log = fh.read()
        self.assertIn(path, log)
        self.assertEqual(self.ledger_rows(), [])

    @requires_birthtime
    def test_auto_due_verification_blocks_changed_replaced_symlink_corrupt_hardlink(self):
        now = dt.datetime(2026, 2, 1, 12, 0)
        due_now = dt.datetime(2026, 2, 4, 12, 5)

        changed, _ = self.register_ws_tmp(".tmp/changed.txt", "one", now=now)
        with open(changed, "a", encoding="utf-8") as fh:
            fh.write("two")

        replaced, _ = self.register_ws_tmp(".tmp/replaced.txt", "one", now=now)
        os.remove(replaced)
        with open(replaced, "w", encoding="utf-8") as fh:
            fh.write("one")

        symlinked, _ = self.register_ws_tmp(".tmp/symlinked.txt", "one", now=now)
        target = self.make_ws_file(".tmp/target.txt", "one")
        os.remove(symlinked)
        os.symlink(target, symlinked)

        corrupt, _ = self.register_ws_tmp(".tmp/corrupt.txt", "one", now=now)

        hard, _ = self.register_ws_tmp(".tmp/hard-due.txt", "one", now=now)
        os.link(hard, os.path.join(self.tmp, "hard-outside.txt"))

        ok, _ = self.register_ws_tmp(".tmp/untouched.txt", "one", now=now)
        # 只破坏 corrupt 行的身份元数据，不改其他行
        fixed_lines = []
        for line in self.read_ledger().splitlines(True):
            cells = sweep.split_row(line)
            if cells and len(cells) >= 4 and cells[0] == corrupt and not sweep.header_map(cells):
                line = line.replace("mtime_ns=", "mtime_ns=notint-", 1)
            fixed_lines.append(line)
        with open(self.ledger, "w", encoding="utf-8") as fh:
            fh.writelines(fixed_lines)

        r = self.run_sweep(now=due_now)
        for p in (changed, replaced, symlinked, corrupt, hard):
            self.assertTrue(os.path.lexists(p), f"不应删除：{p}")
        self.assertTrue(os.path.islink(symlinked))
        self.assertTrue(os.path.exists(target))
        self.assertFalse(os.path.lexists(ok))
        self.assertEqual(r["auto_cancelled"], 5, r["line"])
        self.assertEqual(r["cleared"], 1, r["line"])
        self.assertEqual(r["auto_events"][0]["status"], "cancelled")
        self.assertIn("未删", r["line"])

    @requires_birthtime
    def test_auto_due_dry_run_does_not_cancel_or_delete(self):
        now = dt.datetime(2026, 3, 1, 12, 0)
        due_now = dt.datetime(2026, 3, 4, 12, 5)
        changed, _ = self.register_ws_tmp(".tmp/dry-changed.txt", "one", now=now)
        with open(changed, "a", encoding="utf-8") as fh:
            fh.write("two")
        before = self.read_ledger()
        r = self.run_sweep(dry_run=True, now=due_now)
        self.assertEqual(r["cleared"], 0)
        self.assertEqual(r["auto_cancelled"], 0)
        self.assertTrue(os.path.exists(changed))
        self.assertEqual(self.read_ledger(), before)

    @requires_birthtime
    def test_hook_bash_read_only_not_creation_evidence(self):
        path = self.make_ws_file(".tmp/read-only.txt", "read")
        start, dur = self.birth_window(path)
        for cmd in ("cat .tmp/read-only.txt", "ls .tmp/read-only.txt",
                    "grep x .tmp/read-only.txt"):
            r = self.run_sweep(hook_event=self.event(
                [self.bash_part(cmd, self.workspace, start, dur)]))
            self.assertEqual(r["auto_registered"], 0, cmd)
            self.assertNotIn(path, self.read_ledger())
        written = self.make_ws_file(".tmp/written.txt", "w")
        start_w, dur_w = self.birth_window(written)
        r2 = self.run_sweep(hook_event=self.event([
            self.bash_part("echo hi > .tmp/written.txt", self.workspace, start_w, dur_w)
        ]))
        self.assertEqual(r2["auto_registered"], 1, r2["line"])
        self.assertIn(written, self.read_ledger())

    @requires_birthtime
    def test_hook_protects_path_before_signal_and_nested_plan(self):
        before = self.make_ws_file(".tmp/before.txt", "a")
        nested_plan = self.make_ws_file("demo-project/PLAN.md", "# plan")
        start_a, dur_a = self.birth_window(before)
        start_b, dur_b = self.birth_window(nested_plan)
        event = self.event(
            [
                self.bash_part("cat > .tmp/before.txt", self.workspace, start_a, dur_a),
                self.write_part(nested_plan, start_b, dur_b),
            ],
            content=".tmp/before.txt 是交付物\ndemo-project/PLAN.md 请保留",
        )
        r = self.run_sweep(hook_event=event)
        self.assertEqual(r["auto_registered"], 0, r["line"])
        self.assertEqual(self.ledger_rows(), [])
        self.assertGreaterEqual(r["auto_protected"], 2)

    @requires_birthtime
    def test_hook_protection_paths_exact_and_special_chars(self):
        a = self.make_ws_file(".tmp/a.txt", "a")
        b = self.make_ws_file(".tmp/b.txt", "b")
        start_a, dur_a = self.birth_window(a)
        start_b, dur_b = self.birth_window(b)
        r = self.run_sweep(hook_event=self.event([
            self.bash_part("cat > .tmp/a.txt", self.workspace, start_a, dur_a),
            self.bash_part("cat > .tmp/b.txt", self.workspace, start_b, dur_b),
        ]))
        self.assertEqual(r["auto_registered"], 2)
        r2 = self.run_sweep(hook_event=self.event(
            [], content="保留：.tmp/a.txt", workspace=self.workspace))
        self.assertEqual(r2["auto_retracted"], 1, r2["line"])
        self.assertEqual([row[0] for row in self.ledger_rows()], [b])
        self.assertTrue(os.path.exists(a))
        self.assertTrue(os.path.exists(b))

        plans = [
            self.make_ws_file("某项目/PLAN.md", "# cn"),
            self.make_ws_file("A B/PLAN.md", "# space"),
            self.make_ws_file("demo-project/PLAN.md", "# dir"),
        ]
        parts = []
        for plan in plans:
            start, dur = self.birth_window(plan)
            parts.append(self.write_part(plan, start, dur))
        r3 = self.run_sweep(hook_event=self.event(
            parts,
            content="保留：某项目/PLAN.md\n保留：`A B/PLAN.md`\n交付物：`demo-project/`",
            workspace=self.workspace,
        ))
        self.assertEqual(r3["auto_registered"], 0, r3["line"])
        self.assertEqual(r3["auto_protected"], 3)
        self.assertEqual([row[0] for row in self.ledger_rows()], [b])

    @requires_birthtime
    def test_auto_tier_marker_missing_never_falls_back_to_legacy(self):
        now = dt.datetime(2026, 4, 1, 12, 0)
        due_now = dt.datetime(2026, 4, 4, 12, 5)
        path, _ = self.register_ws_tmp(".tmp/lost-marker.txt", now=now)
        rebuilt = []
        for line in self.read_ledger().splitlines(True):
            cells = sweep.split_row(line)
            if cells and len(cells) >= 4 and cells[0] == path and not sweep.header_map(cells):
                line = (f"| {path} | ws | {sweep.AUTO_TIER} | {cells[3]} | {cells[4]} | - | "
                        f"标记丢失 |\n")
            rebuilt.append(line)
        with open(self.ledger, "w", encoding="utf-8") as fh:
            fh.writelines(rebuilt)
        r = self.run_sweep(now=due_now)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(r["auto_cancelled"], 1, r["line"])
        self.assertEqual(r["cleared"], 0)
        self.assertEqual(self.ledger_rows(), [])

    @requires_birthtime
    def test_hook_thread_id_sanitized_in_source(self):
        path = self.make_ws_file(".tmp/tid.txt", "x")
        start, dur = self.birth_window(path)
        event = self.event(
            [self.bash_part("cat > .tmp/tid.txt", self.workspace, start, dur)],
            thread_id="bad|id\n",
        )
        r = self.run_sweep(hook_event=event)
        self.assertEqual(r["auto_registered"], 1)
        row = self.ledger_rows()[0]
        self.assertEqual(row[5], "-")

    # -- 复现回归：Write 成功证据、文字保留、特殊路径、cd/注释/引号、无出生时间 --
    def test_write_success_evidence_unit(self):
        ok_cases = [
            {"success": True, "file_path": ".tmp/a"},
            {"ok": True, "file_path": ".tmp/a"},
            {"file_path": ".tmp/a", "bytes_written": 1},
        ]
        bad_cases = [
            None, {}, [], "ok", {"success": False, "file_path": ".tmp/a"},
            {"success": False, "file_path": ".tmp/a", "bytes_written": 1},
            {"error": "boom", "file_path": ".tmp/a"},
            {"isError": True, "file_path": ".tmp/a"},
            {"success": True}, {"success": True, "file_path": ""},
            {"file_path": ".tmp/a"},
        ]
        for out in ok_cases:
            ok, path = sweep._write_success(out)
            self.assertTrue(ok, out)
            self.assertEqual(path, ".tmp/a")
        for out in bad_cases:
            ok, path = sweep._write_success(out)
            self.assertFalse(ok, out)
            self.assertIsNone(path)

    @requires_birthtime
    def test_hook_write_requires_success_and_matching_paths(self):
        path = self.make_ws_file(".tmp/write-bad.txt", "x")
        start, dur = self.birth_window(path)
        base = self.write_part(".tmp/write-bad.txt", start, dur)
        bad_outputs = [
            {"success": False, "file_path": ".tmp/write-bad.txt"},
            {"success": False, "file_path": ".tmp/write-bad.txt", "bytes_written": 1},
            {},
            None,
            "error: disk full",
            {"error": "boom", "file_path": ".tmp/write-bad.txt"},
            {"success": True, "bytes_written": 1},
            {"file_path": ".tmp/write-bad.txt"},
        ]
        for out in bad_outputs:
            part = dict(base)
            part["output"] = out
            r = self.run_sweep(hook_event=self.event([part], workspace=self.workspace))
            self.assertEqual(r["auto_registered"], 0, out)
            self.assertNotIn(path, self.read_ledger())
        mismatch = self.write_part(".tmp/write-bad.txt", start, dur,
                                   output_file_path=".tmp/other.txt")
        r_mis = self.run_sweep(hook_event=self.event([mismatch], workspace=self.workspace))
        self.assertEqual(r_mis["auto_registered"], 0, r_mis["line"])
        self.assertNotIn(path, self.read_ledger())
        no_input = dict(base)
        no_input["input"] = {}
        r_no_in = self.run_sweep(hook_event=self.event([no_input], workspace=self.workspace))
        self.assertEqual(r_no_in["auto_registered"], 0, r_no_in["line"])
        good = dict(base)
        good["output"] = {"success": True, "file_path": ".tmp/write-bad.txt"}
        r_ok = self.run_sweep(hook_event=self.event([good], workspace=self.workspace))
        self.assertEqual(r_ok["auto_registered"], 1, r_ok["line"])
        self.assertIn(path, self.read_ledger())

    def test_hook_text_only_keep_retracts_only_same_thread_registered_auto(self):
        path = self.make_ws_file(".tmp/keep-text.txt", "x")
        self.write_ledger([self.auto_row(path, self.workspace)])
        other = self.event([], content="保留：.tmp/keep-text.txt", thread_id="other-thread")
        r_other = self.run_sweep(hook_event=other)
        self.assertEqual(r_other["auto_retracted"], 0, r_other["line"])
        self.assertEqual([row[0] for row in self.ledger_rows()], [path])
        invalid = self.event([], content="保留：.tmp/keep-text.txt", thread_id="bad id!")
        r_invalid = self.run_sweep(hook_event=invalid)
        self.assertEqual(r_invalid["auto_retracted"], 0, r_invalid["line"])
        self.assertEqual([row[0] for row in self.ledger_rows()], [path])
        vague = self.event([], content="PLAN.md 已更新")
        r_vague = self.run_sweep(hook_event=vague)
        self.assertEqual(r_vague["auto_retracted"], 0, r_vague["line"])
        self.assertEqual([row[0] for row in self.ledger_rows()], [path])
        # 同线程文字回复：无 workspace、无 Bash 也能按原 root 精确撤销
        same = self.event([], content="保留：.tmp/keep-text.txt")
        r_same = self.run_sweep(hook_event=same)
        self.assertEqual(r_same["auto_retracted"], 1, r_same["line"])
        self.assertEqual(self.ledger_rows(), [])
        self.assertTrue(os.path.exists(path))
        # 绝不用于新登记
        fresh = self.make_ws_file(".tmp/text-new.txt", "x")
        r_new = self.run_sweep(hook_event=self.event([], content="交付物：.tmp/text-new.txt"))
        self.assertEqual(r_new["auto_registered"], 0, r_new["line"])
        self.assertNotIn(fresh, self.read_ledger())

    def test_hook_keep_line_exact_with_special_char_paths(self):
        cases = [
            (".tmp/我的，草稿.md", "保留：`.tmp/我的，草稿.md`"),
            (".tmp/我的，草稿.md", "保留：.tmp/我的，草稿.md"),
            (".tmp/a,b.md", "保留：.tmp/a,b.md"),
            (".tmp/semi;colon.md", "保留：.tmp/semi;colon.md"),
            (".tmp/with space.md", "保留：.tmp/with space.md"),
        ]
        for name, content in cases:
            for workspace in (None, self.workspace):
                self.write_ledger([self.auto_row(self.workspace + "/" + name, self.workspace)])
                event = self.event([], content=content, workspace=workspace)
                r = self.run_sweep(hook_event=event)
                self.assertEqual(r["auto_retracted"], 1, f"{content} ({workspace}): {r['line']}")
                self.assertEqual(self.ledger_rows(), [], content)

    @requires_birthtime
    def test_mistyped_keep_protects_same_thread_and_category_only(self):
        rel = ".tmp/稿，壹.json"
        path = self.make_ws_file(rel)
        plan = self.make_ws_file("PLAN.md")
        parts = [self.write_part(rel, *self.birth_window(path)),
                 self.write_part("PLAN.md", *self.birth_window(plan))]
        typo = "保留：`.tmp/稿/壹.json`"
        r = self.run_sweep(hook_event=self.event(parts, content=typo, workspace=self.workspace))
        self.assertEqual([row[0] for row in self.ledger_rows()], [plan], r["line"])
        self.run_sweep(hook_event=self.event(parts, workspace=self.workspace))
        other = self.event([], content=typo, thread_id="other-thread")
        self.assertEqual(self.run_sweep(hook_event=other)["auto_retracted"], 0)
        self.assertEqual(self.run_sweep(hook_event=self.event([], content=typo))["auto_retracted"], 1)
        self.assertEqual([row[0] for row in self.ledger_rows()], [plan])
        self.assertTrue(os.path.exists(path))

    def test_shell_targets_respect_comments_and_multiline_cwd(self):
        for command in ("pwd\ncd another\necho hi > .tmp/data",
                        "# ignored ; echo x > .tmp/ignore",
                        "pwd # ignore && touch .tmp/ignore"):
            self.assertEqual(sweep._command_write_targets(command), [], command)
        self.assertEqual(sweep._command_write_targets('echo x > ".tmp/记录，"'), [".tmp/记录，"])

    def test_command_write_targets_unit(self):
        self.assertEqual(sweep._command_write_targets("cd another && echo x > .tmp/data"), [])
        self.assertEqual(sweep._command_write_targets("cd another; echo x > .tmp/data"), [])
        self.assertEqual(sweep._command_write_targets('echo "unclosed > .tmp/data'), [])
        self.assertEqual(sweep._command_write_targets("# cat > .tmp/fake.txt"), [])
        self.assertEqual(sweep._command_write_targets("#touch .tmp/fake.txt"), [])
        self.assertEqual(sweep._command_write_targets("cat > .tmp/a.txt # > .tmp/b.txt"),
                         [".tmp/a.txt"])
        self.assertEqual(sweep._command_write_targets("echo hi > .tmp/written.txt"),
                         [".tmp/written.txt"])

    @requires_birthtime
    def test_hook_bash_cd_comment_bad_quotes_not_registered(self):
        path = self.make_ws_file(".tmp/data", "x")
        start, dur = self.birth_window(path)
        for cmd in ("cd another && echo x > .tmp/data",
                    "cd another; echo x > .tmp/data",
                    "# echo x > .tmp/data",
                    'echo "unclosed > .tmp/data'):
            r = self.run_sweep(hook_event=self.event(
                [self.bash_part(cmd, self.workspace, start, dur)]))
            self.assertEqual(r["auto_registered"], 0, cmd)
            self.assertNotIn(path, self.read_ledger())
        written = self.make_ws_file(".tmp/written.txt", "w")
        start_w, dur_w = self.birth_window(written)
        r2 = self.run_sweep(hook_event=self.event([
            self.bash_part("echo hi > .tmp/written.txt", self.workspace, start_w, dur_w)
        ]))
        self.assertEqual(r2["auto_registered"], 1, r2["line"])
        self.assertIn(written, self.read_ledger())

    def test_hook_no_birthtime_does_not_register(self):
        path = self.make_ws_file(".tmp/no-birth.txt", "x")
        now_ms = int(dt.datetime.now().timestamp() * 1000)
        part = self.bash_part("cat > .tmp/no-birth.txt", self.workspace,
                              now_ms - 60000, 120000)
        with mock.patch.object(sweep, "_birthtime_s", lambda st: None):
            r = self.run_sweep(hook_event=self.event([part]))
        self.assertEqual(r["auto_registered"], 0, r["line"])
        self.assertNotIn(path, self.read_ledger())

        class _NoBirthStat:
            st_dev = 1
            st_ino = 2
            st_mtime_ns = 3
            st_size = 4

        stat_no_birth = _NoBirthStat()
        self.assertIsNone(sweep._birthtime_ns(stat_no_birth))
        self.assertFalse(sweep._auto_stat_matches(
            {"dev": 1, "ino": 2, "mtime_ns": 3, "size": 4, "birth_ns": 5},
            stat_no_birth))

    # -- plain sweep does not scan; hook fallback -----------------------
    def test_plain_sweep_never_scans(self):
        fresh = self.make_ws_file(".tmp/fresh.txt", "new")
        self.assertFalse(os.path.exists(self.ledger))
        r = self.run_sweep()
        self.assertEqual(r["due"], 0)
        self.assertEqual(self.ledger_rows(), [])
        self.assertTrue(os.path.exists(fresh))
        self.assertFalse(os.path.exists(self.ledger))

    def test_hook_missing_or_invalid_input_still_runs_sweep(self):
        for payload in ("", "{not-json", json.dumps({"hook": "other.event", "input": {}})):
            if os.path.exists(self.ledger):
                os.remove(self.ledger)
            p = os.path.join(self.tmp, f"gone-{len(payload)}-{os.getpid()}.txt")  # 父目录在，文件不在
            self.write_ledger([self.row(p)])
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPTS, "sweep.py"),
                 "--alma-hook", "--ledger", self.ledger,
                 "--trash-log", self.trash_log],
                input=payload, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("到期 1 / 清 1", proc.stdout)
            self.assertEqual(self.ledger_rows(), [])

    @requires_birthtime
    def test_hook_cli_registers_and_does_not_store_event_text(self):
        path = self.make_ws_file(".tmp/cli.txt", "cli")
        start_ms, duration_ms = self.birth_window(path)
        event = self.event(
            [self.bash_part("cat > .tmp/cli.txt # CLI-SECRET", self.workspace,
                            start_ms, duration_ms)],
            content="CLI-RESPONSE-SECRET",
        )
        proc = subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "sweep.py"),
             "--alma-hook", "--ledger", self.ledger,
             "--trash-log", self.trash_log],
            input=json.dumps(event), capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("自动登记 1", proc.stdout)
        self.assertIn(path, self.read_ledger())
        self.assertNotIn("CLI-SECRET", self.read_ledger())
        self.assertNotIn("CLI-RESPONSE-SECRET", self.read_ledger())
        self.assertFalse(os.path.exists(self.trash_log) and
                         "CLI-SECRET" in open(self.trash_log, encoding="utf-8").read())


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""cleanup 台账到期清扫：读台账，到期条目移入废纸篓/回收站，删掉已处理行。

只依赖标准库。无交互、幂等，可由 cleanup 技能、Alma hooks、launchd 重复调用。
台账列为：路径｜项目｜档位｜交付时间｜到期时间｜来源线程｜说明（按表头名取列，缺表头时按此顺序）。
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys

DEFAULT_LEDGER = "~/.agents/cleanup-ledger.md"
DEFAULT_TRASH_LOG = "~/.agents/cleanup-trash.log"

SEP_RE = re.compile(r"^:?-{2,}:?$")
TIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d")
DEFAULT_COLUMNS = {"path": 0, "project": 1, "tier": 2, "delivered": 3, "due": 4, "source": 5, "note": 6}
HEADER_ALIASES = {
    "路径": "path", "path": "path",
    "项目": "project", "project": "project",
    "档位": "tier", "tier": "tier",
    "交付时间": "delivered", "delivered": "delivered",
    "到期时间": "due", "due": "due",
    "来源线程": "source", "source": "source",
    "说明": "note", "note": "note",
}
# 绝不清理的顶层目录与目录本身
PROTECTED_PATHS = ("/", "/Users", "/Applications", "/System", "/Library", "/usr", "/bin", "/sbin",
                   "/etc", "/var", "/private", "/opt", "/tmp", "/dev", "/proc",
                   "/Volumes", "/home", "/root")


def parse_time(text):
    text = (text or "").strip().strip("`")
    for fmt in TIME_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def split_row(line):
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    return [c.strip() for c in stripped.strip("|").split("|")]


def is_separator(cells):
    return bool(cells) and all((not c) or SEP_RE.match(c.replace(" ", "")) for c in cells)


def header_map(cells):
    """若这行是表头，返回列名→下标映射；否则 None。"""
    if not cells or len(cells) < 4:
        return None
    mapped = {}
    for i, cell in enumerate(cells):
        key = HEADER_ALIASES.get(cell.strip().strip("`").lower())
        if key:
            mapped[key] = i
    if "path" not in mapped or "due" not in mapped:
        return None
    if is_separator(cells):
        return None
    return mapped


def check_path_safe(path):
    """返回 (ok, reason)。只放行台账里的绝对路径。"""
    if not path:
        return False, "empty"
    if not os.path.isabs(path):
        return False, "relative"
    raw_parts = path.replace("\\", "/").split("/")
    if ".." in raw_parts:
        return False, "dotdot"
    norm = os.path.normpath(path)
    home = os.path.normpath(os.path.expanduser("~"))
    if norm in PROTECTED_PATHS:
        return False, "protected"
    if norm == home or norm == os.path.dirname(home):
        return False, "home"
    if home.startswith(norm + os.sep):
        return False, "ancestor-of-home"
    return True, ""


def unique_dest(directory, name):
    dest = os.path.join(directory, name)
    if not os.path.lexists(dest):
        return dest
    base, ext = os.path.splitext(name)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = os.path.join(directory, f"{base} {stamp}{ext}")
    n = 2
    while os.path.lexists(candidate):
        candidate = os.path.join(directory, f"{base} {stamp}-{n}{ext}")
        n += 1
    return candidate


TRASH_UNKNOWN = "见废纸篓（可能改名）"
MOUNT_PREFIXES_LINUX = ("/run/media/", "/media/", "/mnt/")


def _trash_entries(trashed):
    try:
        return set(os.listdir(trashed))
    except OSError:
        return set()


def _new_trash_dest(trashed, before, name):
    """对比删除前后的废纸篓，返回新增条目路径；定位不到就返回说明文字，不写错路径。"""
    new = sorted(_trash_entries(trashed) - before)
    if not new:
        return TRASH_UNKNOWN
    if len(new) == 1:
        return os.path.join(trashed, new[0])
    if name in new:
        return os.path.join(trashed, name)
    base, _ = os.path.splitext(name)
    related = [n for n in new if n.startswith(name) or (base and n.startswith(base))]
    if len(related) == 1:
        return os.path.join(trashed, related[0])
    return TRASH_UNKNOWN


def trash_macos(path):
    """优先用 Finder 删除（「放回原处」可用），失败退回 ~/.Trash 移动。"""
    trashed = os.path.expanduser("~/.Trash")
    name = os.path.basename(path.rstrip("/"))
    before = _trash_entries(trashed)
    try:
        escaped = path.replace("\\", "\\\\").replace('"', '\\"')
        script = f'tell application "Finder" to delete (POSIX file "{escaped}" as alias)'
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=20)
    except Exception:
        pass
    if not os.path.lexists(path):
        # Finder 遇重名会把条目改名（如「name 凌晨3.58.39.txt」），以实际新增条目为准
        return _new_trash_dest(trashed, before, name), "finder"
    os.makedirs(trashed, exist_ok=True)
    dest = unique_dest(trashed, name)
    shutil.move(path, dest)
    return dest, "trash-dir"


def unmounted_volume(path):
    """路径所在卷/盘当前未挂载时返回卷根（如 /Volumes/X、D:），否则返回 ''。"""
    if sys.platform == "darwin":
        m = re.match(r"^(/Volumes/[^/]+)", path)
        if m:
            root = m.group(1)
            if not (os.path.isdir(root) and os.path.ismount(root)):
                return root
        return ""
    if os.name == "nt":
        m = re.match(r"^([A-Za-z]:)", path)
        if m and not os.path.exists(m.group(1) + os.sep):
            return m.group(1)
        return ""
    for prefix in MOUNT_PREFIXES_LINUX:
        if path.startswith(prefix):
            rest = [s for s in path[len(prefix):].split("/") if s]
            for depth in (2, 1):
                if len(rest) > depth and os.path.ismount(prefix + "/".join(rest[:depth])):
                    return ""
            return prefix + rest[0] if rest else prefix
    return ""


def missing_skip_reason(path):
    """文件不存在时判断能否删行：卷未挂载或父目录不在就保留行。

    返回 (reason, detail)；确实已不存在（父目录还在）返回 ("", "")。
    """
    vol = unmounted_volume(path)
    if vol:
        return "volume-unmounted", vol
    parent = os.path.dirname(path.rstrip("/\\"))
    if parent and not os.path.isdir(parent):
        return "parent-missing", parent
    return "", ""


def acquire_lock(ledger_path):
    """对台账加排他非阻塞锁（锁文件 <ledger>.lock）。

    成功返回 (handle, True)；已被另一个 sweep 占用返回 (None, False)。
    """
    lock_path = ledger_path + ".lock"
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        fh = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return None, False
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fh.fileno()).st_size == 0:
                fh.write("\n")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh, True
    except OSError:
        fh.close()
        return None, False


def release_lock(handle):
    if handle is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def skipped_result(ledger_path, trash_log_path, dry_run):
    return {
        "skipped": True,
        "due": 0,
        "cleared": 0,
        "kept": 0,
        "dry_run": dry_run,
        "would_clear": 0,
        "ledger": ledger_path,
        "trash_log": os.path.abspath(os.path.expanduser(trash_log_path)),
        "items": [],
        "line": "另一 sweep 正在跑，跳过",
    }


def trash_windows(path):
    """用 Microsoft.VisualBasic 送入回收站 Recycle Bin（可还原）。"""
    ps = (
        "$ErrorActionPreference='Stop'; "
        "Add-Type -AssemblyName Microsoft.VisualBasic; "
        "$t=$env:SWEEP_TARGET; "
        "if (Test-Path -LiteralPath $t -PathType Container) { "
        "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($t,'OnlyErrorDialogs','SendToRecycleBin') "
        "} else { "
        "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($t,'OnlyErrorDialogs','SendToRecycleBin') }"
    )
    env = dict(os.environ, SWEEP_TARGET=path)
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                   capture_output=True, timeout=30, env=env)
    if os.path.lexists(path):
        raise RuntimeError("recycle bin failed")
    return "Recycle Bin", "powershell-recyclebin"


def trash_linux(path):
    """有 gio 用 gio trash；否则按 XDG 规范移入 ~/.local/share/Trash。"""
    if shutil.which("gio"):
        subprocess.run(["gio", "trash", "--", path], capture_output=True, timeout=30)
        if not os.path.lexists(path):
            return os.path.join(os.path.expanduser("~/.local/share/Trash/files"), os.path.basename(path.rstrip("/"))), "gio-trash"
    base = os.path.expanduser("~/.local/share/Trash")
    files_dir, info_dir = os.path.join(base, "files"), os.path.join(base, "info")
    os.makedirs(files_dir, exist_ok=True)
    os.makedirs(info_dir, exist_ok=True)
    name = os.path.basename(path.rstrip("/"))
    dest = unique_dest(files_dir, name)
    dest_name = os.path.basename(dest)
    with open(os.path.join(info_dir, dest_name + ".trashinfo"), "w", encoding="utf-8") as fh:
        fh.write("[Trash Info]\n")
        fh.write("Path=" + path.replace(" ", "%20") + "\n")
        fh.write("DeletionDate=" + dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S") + "\n")
    shutil.move(path, dest)
    return dest, "xdg-trash"


def trash_path(path):
    if sys.platform == "darwin":
        return trash_macos(path)
    if sys.platform.startswith("win"):
        return trash_windows(path)
    return trash_linux(path)


def append_trash_log(log_path, orig, dest, backend):
    try:
        log_path = os.path.abspath(os.path.expanduser(log_path))
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp}\t{orig}\t{dest}\t{backend}\n")
    except Exception:
        pass


def run(ledger_path, trash_log_path, dry_run):
    ledger_path = os.path.abspath(os.path.expanduser(ledger_path))
    handle, locked = acquire_lock(ledger_path)
    if not locked:
        return skipped_result(ledger_path, trash_log_path, dry_run)
    try:
        result = _run_locked(ledger_path, trash_log_path, dry_run)
        result.setdefault("skipped", False)
        return result
    finally:
        release_lock(handle)


def _run_locked(ledger_path, trash_log_path, dry_run):
    now = dt.datetime.now()
    kept_lines = []
    items = []
    due = cleared = 0
    columns = dict(DEFAULT_COLUMNS)
    try:
        with open(ledger_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        lines = []

    changed = False
    for line in lines:
        cells = split_row(line)
        if not cells:
            kept_lines.append(line)
            continue
        hm = header_map(cells)
        if hm:
            columns = {**DEFAULT_COLUMNS, **hm}
            kept_lines.append(line)
            continue
        if is_separator(cells) or len(cells) < 4:
            kept_lines.append(line)
            continue

        def col(key):
            idx = columns.get(key)
            return cells[idx].strip() if idx is not None and idx < len(cells) else ""

        path = col("path").strip("`").strip()
        if not path or cells[0].strip().lower() in ("路径", "path"):
            kept_lines.append(line)
            continue
        tier = col("tier")
        project = col("project")
        due_text = col("due")
        source = col("source")
        due_at = parse_time(due_text)
        if due_at is None or due_at > now:
            kept_lines.append(line)
            items.append({"path": path, "project": project, "tier": tier, "due": due_text, "status": "kept"})
            continue
        due += 1
        ok, reason = check_path_safe(path)
        if not ok:
            kept_lines.append(line)
            items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                          "status": "rejected", "reason": reason})
            continue
        exists = os.path.lexists(path)
        if exists and os.path.islink(path):
            kept_lines.append(line)
            items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                          "status": "rejected", "reason": "symlink"})
            continue
        if not exists:
            skip_reason, skip_detail = missing_skip_reason(path)
            if skip_reason:
                kept_lines.append(line)
                items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                              "status": "skipped", "reason": skip_reason, "detail": skip_detail})
                continue
            if dry_run:
                items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                              "status": "would_drop"})
                changed = True
                continue
            cleared += 1
            changed = True
            items.append({"path": path, "project": project, "tier": tier, "due": due_text, "status": "missing"})
            continue
        if dry_run:
            items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                          "status": "would_trash"})
            changed = True
            continue
        try:
            dest, backend = trash_path(path)
        except Exception as exc:  # 失败就留着，下次再试
            kept_lines.append(line)
            items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                          "status": "error", "reason": str(exc)})
            continue
        append_trash_log(trash_log_path, path, dest, backend)
        cleared += 1
        changed = True
        items.append({"path": path, "project": project, "tier": tier, "due": due_text,
                      "status": "trashed", "trash_path": dest, "backend": backend})

    if changed and not dry_run:
        tmp = ledger_path + f".sweep-{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(kept_lines)
        os.replace(tmp, ledger_path)

    kept = sum(1 for it in items if it["status"] in ("kept", "rejected", "error", "skipped"))
    would = sum(1 for it in items if it["status"] in ("would_trash", "would_drop"))
    summary = f"到期 {due} / 清 {cleared} / 留 {kept}"
    moved = [it for it in items if it["status"] == "trashed"]
    dropped = [it for it in items if it["status"] == "missing"]
    if dry_run:
        summary += f"（dry-run：将清 {would}，台账未改）"
    if dry_run and would:
        summary += " ｜ 将清：" + "；".join(
            it["path"] for it in items if it["status"] in ("would_trash", "would_drop"))
    if moved:
        where = "；".join(f'{it["path"]} → {it["trash_path"]}' for it in moved)
        label = "已移入废纸篓" if sys.platform == "darwin" else "已移入回收站/废纸篓"
        summary += f" ｜ {label}：{where}"
    if dropped:
        summary += " ｜ 文件已不存在，仅删条目：" + "；".join(it["path"] for it in dropped)
    skipped = [it for it in items if it["status"] == "skipped"]
    if skipped:
        summary += " ｜ 跳过（保留台账行）：" + "；".join(
            f'{it["path"]}（{"卷未挂载" if it["reason"] == "volume-unmounted" else "父目录不在"}：{it["detail"]}）'
            for it in skipped)
    rejected = [it for it in items if it["status"] == "rejected"]
    failed = [it for it in items if it["status"] == "error"]
    if rejected:
        summary += " ｜ 跳过异常行：" + "；".join(
            f'{it["path"] or "(空)"}（{it["reason"]}）' for it in rejected)
    if failed:
        summary += " ｜ 处理失败：" + "；".join(f'{it["path"]}（{it["reason"]}）' for it in failed)
    return {
        "due": due,
        "cleared": cleared,
        "kept": kept,
        "dry_run": dry_run,
        "would_clear": would,
        "ledger": ledger_path,
        "trash_log": os.path.abspath(os.path.expanduser(trash_log_path)),
        "items": items,
        "line": summary,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="cleanup 台账到期清扫：到期条目移入废纸篓/回收站")
    parser.add_argument("--ledger", default=DEFAULT_LEDGER, help="台账路径（默认 ~/.agents/cleanup-ledger.md）")
    parser.add_argument("--trash-log", default=DEFAULT_TRASH_LOG, help="移入废纸篓日志（默认 ~/.agents/cleanup-trash.log）")
    parser.add_argument("--dry-run", action="store_true", help="只报不做，不改台账、不移动文件")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    result = run(args.ledger, args.trash_log, args.dry_run)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["line"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
